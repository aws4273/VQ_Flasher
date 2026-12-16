#!/usr/bin/env python3
"""binpatch.py - apply a portable byte-patch to a ROM image, fixing checksums.

A *patch* is a single self-contained JSON file (the "VQ_BinPatch" format): some
metadata, a list of address/byte *segments*, and a flag to recompute the four
19BE2A checksums. Applying a patch to a base .bin writes "<base>_Patched.bin"
next to the base. The base file is NEVER modified.

This module is OFFLINE only - it reads a file, writes a file, and touches no
hardware. It is the engine behind the GUI "Patch BIN" tab and the CLI
--apply-patch, and it is deliberately generic: it applies whatever segments the
patch carries, so revising a patch (new wrapper, more hooks, more/changed CAL
params) needs no code change here - only a new .vqpatch file.

Patch file schema (JSON):
{
  "format": "VQ_BinPatch/1",
  "id":      "vq_patch_high_idle",      # stable identity across versions (optional)
  "name":    "VQ_Patch High-Idle v1",
  "version": "1",                        # bump when the patch changes (optional)
  "description": "...",
  "created": "2026-12-02",
  "target":  { "size": 1048576, "require_app_magic": true, "cal_ids": ["19BE2A"] },
  "fix_checksums": true,
  "segments": [
    { "addr": 974576, "name": "wrapper (EB15)", "data_b64": "...", "owned": true },
    { "addr": 279360, "name": "hook word",      "data_b64": "...",
      "expect_b64": "...", "accept_range": [917504, 1048575] },
    ...
  ]
}

target.cal_ids (optional): the calibrations the patch was built for. Its addresses are
that calibration's, so the base image's ECU ID (0x8204, stored twice) must start with one
of these, else the whole apply is REFUSED - also with force=True, and also when the base
carries no trustworthy ECU ID. A patch without cal_ids is not checked (older files).

Per-segment guard (checked against the base bytes `cur` where the segment lands,
only when `cur` != the new data; if `cur` == data the segment is "already-present"
and skipped, so re-applying the same version is a harmless no-op):

  owned=true        the address range is RESERVED for this patch -> overwrite it
                    regardless of current content (still bounds- and overlap-
                    checked). Use for the patch's own CODE arena, which carries no
                    user-tunable values. An in-place UPGRADE just rewrites it.
  preserve=true     the region holds a USER-TUNABLE value (a CAL param). On apply:
                    if the region is blank (all 0xFF) it is written with `data`
                    (the default); otherwise the tune's existing value is KEPT. So
                    updating the patch never scrubs tuned CAL values, yet a newly
                    added param (blank until now) still gets its default. Cannot be
                    combined with the other guard fields.
  preserve_if {"addr": A, "data_b64": D}   (only with preserve=true)
                    keep the tune's value ONLY IF the BASE image holds bytes D at
                    address A (e.g. the patch's own CAL-layout version byte).
                    Otherwise the bytes found here belong to an older, differently
                    packed revision and mean something else: the segment is written
                    with its default and reported as "reset". This is what lets a
                    patch re-pack its CAL block without leaving - or misreading -
                    an older revision's values.
  expect_b64        one acceptable pre-image (exact match).
  expect_any_b64    a LIST of acceptable pre-images (any match accepts) - e.g. the
                    stock value plus known prior-version values.
  accept_range [lo,hi]
                    accept if the region, read as a big-endian unsigned int, is in
                    [lo,hi]. Use for a hook/pointer word so a base that already
                    points into this patch's arena (an older version) is accepted
                    on upgrade, while a wrong-ROM value is still refused.
  (none of the above)   applied unconditionally (back-compat).

A base that satisfies none of a guarded segment's conditions is REFUSED for the
whole image (nothing written) - wrong ROM, incompatible base, or a region that is
not free on this tune. Pass force=True to override a refusal deliberately (e.g. a
known in-place re-apply); forced segments are flagged in the report.

After all segments, if `fix_checksums` is set (default true) every ECU checksum
(CAL + APP Sum16, integrity XOR/SUM, code self-test SUM/XOR) is recomputed over the whole image, so the output is directly
flashable without a trip through TunerPro.
"""

import base64
import json
import os

import ecu_profile

FORMAT_PREFIX = "VQ_BinPatch/"


class PatchError(Exception):
    """A patch could not be loaded or safely applied."""


def _b64(x):
    return base64.b64decode(x, validate=True)


def _decode_segments(patch):
    """Decode + structurally validate every segment in a patch dict (in place).

    Fills _data, _expect, _expect_any (list|None), _range ((lo,hi)|None), _owned.
    Raises PatchError on a malformed segment. Does NOT need the base image.
    """
    segs = patch.get("segments")
    if not isinstance(segs, list) or not segs:
        raise PatchError("patch has no segments")
    for i, s in enumerate(segs):
        if not isinstance(s, dict) or "addr" not in s or "data_b64" not in s:
            raise PatchError("segment %d missing 'addr' or 'data_b64'" % i)
        try:
            s["_data"] = _b64(s["data_b64"])
        except Exception as e:
            raise PatchError("segment %d bad data_b64: %s" % (i, e))
        if not s["_data"]:
            raise PatchError("segment %d has empty data" % i)
        n = len(s["_data"])
        # single expect
        if s.get("expect_b64"):
            try:
                s["_expect"] = _b64(s["expect_b64"])
            except Exception as e:
                raise PatchError("segment %d bad expect_b64: %s" % (i, e))
            if len(s["_expect"]) != n:
                raise PatchError("segment %d expect/data length mismatch" % i)
        else:
            s["_expect"] = None
        # list of acceptable pre-images
        s["_expect_any"] = None
        if s.get("expect_any_b64"):
            if not isinstance(s["expect_any_b64"], list):
                raise PatchError("segment %d expect_any_b64 must be a list" % i)
            vals = []
            for j, e64 in enumerate(s["expect_any_b64"]):
                try:
                    v = _b64(e64)
                except Exception as e:
                    raise PatchError("segment %d expect_any_b64[%d] bad: %s" % (i, j, e))
                if len(v) != n:
                    raise PatchError("segment %d expect_any_b64[%d] length mismatch" % (i, j))
                vals.append(v)
            s["_expect_any"] = vals
        # numeric accept range (big-endian uint)
        s["_range"] = None
        if s.get("accept_range") is not None:
            r = s["accept_range"]
            if not (isinstance(r, (list, tuple)) and len(r) == 2):
                raise PatchError("segment %d accept_range must be [lo, hi]" % i)
            lo, hi = int(r[0]), int(r[1])
            if lo > hi:
                raise PatchError("segment %d accept_range lo > hi" % i)
            s["_range"] = (lo, hi)
        s["_owned"] = bool(s.get("owned", False))
        s["_preserve"] = bool(s.get("preserve", False))
        s["_keep_if"] = None
        if s.get("preserve_if") is not None:
            c = s["preserve_if"]
            if not s["_preserve"]:
                raise PatchError("segment %d: 'preserve_if' needs preserve=true" % i)
            try:
                s["_keep_if"] = (int(c["addr"]), _b64(c["data_b64"]))
            except Exception as e:
                raise PatchError("segment %d bad preserve_if: %s" % (i, e))
        if s["_preserve"] and (s["_owned"] or s["_expect"] is not None
                               or s["_expect_any"] is not None or s["_range"] is not None):
            raise PatchError("segment %d: 'preserve' cannot be combined with other guards" % i)
    return patch


def _check_overlaps(patch):
    """A patch must not define two segments that overlap (generator bug)."""
    spans = sorted((int(s["addr"]), int(s["addr"]) + len(s["_data"]), s.get("name", "segment %d" % i))
                   for i, s in enumerate(patch["segments"]))
    for (a0, e0, n0), (a1, e1, n1) in zip(spans, spans[1:]):
        if a1 < e0:
            raise PatchError("segments overlap: '%s' (0x%05X..0x%05X) and '%s' (0x%05X..0x%05X)"
                             % (n0, a0, e0 - 1, n1, a1, e1 - 1))


def load_patch(path):
    """Load, decode and validate a .vqpatch (JSON) file."""
    with open(path, "r", encoding="utf-8") as f:
        p = json.load(f)
    fmt = str(p.get("format", ""))
    if not fmt.startswith(FORMAT_PREFIX):
        raise PatchError("not a VQ_BinPatch file (format=%r)" % fmt)
    _decode_segments(p)
    _check_overlaps(p)
    return p


def load_patch_dict(p):
    """Decode + validate an in-memory patch dict (same as load_patch, no file)."""
    _decode_segments(p)
    _check_overlaps(p)
    return p


def _accept(cur, s, force):
    """Decide how a non-matching segment is handled. Returns (apply?, status) or
    raises PatchError if refused and not forced."""
    if s["_owned"]:
        return True, ("applied" if all(b == 0xFF for b in cur) else "updated")
    if s["_expect"] is not None and cur == s["_expect"]:
        return True, "applied"
    if s["_expect_any"] is not None and cur in s["_expect_any"]:
        return True, "applied"
    if s["_range"] is not None:
        lo, hi = s["_range"]
        if lo <= int.from_bytes(cur, "big") <= hi:
            return True, "updated"
    # no guard fields at all -> unconditional (back-compat)
    if (s["_expect"] is None and s["_expect_any"] is None
            and s["_range"] is None and not s["_owned"]):
        return True, "applied"
    if force:
        return True, "forced"
    name = s.get("name", "segment")
    raise PatchError(
        "%s @0x%05X: the base does not match any pre-image this patch accepts, and is "
        "not already patched here. Likely a wrong ROM, an incompatible base, or that region "
        "is not free on this tune. Refusing (no file written). If you KNOW this base already "
        "carries an older version of this patch and mean to re-apply, use Force / --force."
        % (name, int(s["addr"])))


def apply_patch(base, patch, force=False):
    """Apply `patch` (dict from load_patch/load_patch_dict) to `base`.

    Returns (out_bytes, report). Raises PatchError on a guard failure (unless
    force). `base` is not modified.
    """
    base = bytes(base)
    tgt = patch.get("target", {}) or {}
    size = tgt.get("size")
    if size is not None and len(base) != size:
        raise PatchError("base is %d bytes; this patch targets %d bytes" % (len(base), size))
    if tgt.get("require_app_magic") and not ecu_profile.Firmware(base).app_magic_ok():
        raise PatchError("base APP_MAGIC invalid - not a bootable image; refusing to patch")
    base_id = ecu_profile.image_ecu_id(base)
    cal_ids = [ecu_profile.norm_cal_id(c) for c in (tgt.get("cal_ids") or []) if str(c).strip()]
    if cal_ids:                                  # never overridden by force: the addresses belong to these only
        if not base_id:
            raise PatchError("this patch is for %s only, and the image carries no readable Cal ID "
                             "(0x8204); refusing to patch" % " / ".join(cal_ids))
        if not any(ecu_profile.norm_cal_id(base_id).startswith(c) for c in cal_ids):
            raise PatchError("this patch is for %s only; the image is %s. Use the patch made for %s "
                             "(nothing written)" % (" / ".join(cal_ids), base_id, base_id[:6]))

    # bounds + overlap before writing anything
    for i, s in enumerate(patch["segments"]):
        a, n = int(s["addr"]), len(s["_data"])
        if a < 0 or a + n > len(base):
            raise PatchError("%s: range 0x%05X..0x%05X is outside the image"
                             % (s.get("name", "segment %d" % i), a, a + n - 1))
    _check_overlaps(patch)

    out = bytearray(base)
    seg_report = []
    for i, s in enumerate(patch["segments"]):
        a = int(s["addr"])
        data = s["_data"]
        n = len(data)
        name = s.get("name", "segment %d" % i)
        cur = bytes(out[a:a + n])
        if cur == data:
            status = "already-present"                       # value already matches the patch
        elif s["_preserve"]:
            # Keep a value the tune already carries; only fill a blank (0xFF) region with
            # the default. This is what stops a patch UPDATE from scrubbing tuned CAL values,
            # while still initialising a newly-added param (its region is blank until now).
            keep = True
            if s["_keep_if"] is not None:                    # judged on the BASE, before any segment landed
                ka, kd = s["_keep_if"]
                keep = bytes(base[ka:ka + len(kd)]) == kd
            if all(b == 0xFF for b in cur):
                out[a:a + n] = data
                status = "initialized"
            elif keep:
                status = "preserved"                         # left the tune's own value in place
            else:
                out[a:a + n] = data                          # older revision's bytes: not this setting
                status = "reset"
        else:
            _apply, status = _accept(cur, s, force)
            out[a:a + n] = data
        seg_report.append({"name": name, "addr": a, "len": n, "status": status})

    data_changed = sum(1 for i in range(len(out)) if out[i] != base[i])
    if patch.get("fix_checksums", True):
        out = ecu_profile.patch_checksums(out)
    of = ecu_profile.Firmware(out)
    statuses = {s["status"] for s in seg_report}
    report = {
        "patch_id": patch.get("id"),
        "patch_name": patch.get("name", "(unnamed patch)"),
        "patch_version": patch.get("version"),
        "patch_cal_ids": cal_ids,
        "base_cal_id": base_id,
        "segments": seg_report,
        "data_changed_bytes": data_changed,
        "total_changed_bytes": sum(1 for i in range(len(out)) if out[i] != base[i]),
        "checksum_rows": of.all_checksum_rows(),
        "checksums_ok": of.all_checksums_ok(),
        "app_magic_ok": of.app_magic_ok(),
        "fixed_checksums": bool(patch.get("fix_checksums", True)),
        "forced": sorted(s["name"] for s in seg_report if s["status"] == "forced"),
        "preserved": sorted(s["name"] for s in seg_report if s["status"] == "preserved"),
        "reset": sorted(s["name"] for s in seg_report if s["status"] == "reset"),
        # updated/forced/preserved/reset all mean the base already carried a prior version here
        "base_was_clean": not (statuses & {"updated", "forced", "preserved", "reset"}),
    }
    return bytes(out), report


def patched_path(base_path):
    """<dir>/<stem>_Patched<ext> next to the base file."""
    base_path = os.path.abspath(base_path)
    stem, ext = os.path.splitext(os.path.basename(base_path))
    return os.path.join(os.path.dirname(base_path), stem + "_Patched" + (ext or ".bin"))


def apply_patch_file(base_path, patch_path, out_path=None, overwrite=False, force=False):
    """Read base + patch, apply, and write <base>_Patched.bin alongside the base.

    Returns the report dict with 'out_path' added. Refuses to clobber an existing
    output unless overwrite=True. force=True overrides a guard refusal.
    """
    with open(base_path, "rb") as f:
        base = f.read()
    patch = load_patch(patch_path)
    out, report = apply_patch(base, patch, force=force)
    if out_path is None:
        out_path = patched_path(base_path)
    if os.path.abspath(out_path) == os.path.abspath(base_path):
        raise PatchError("refusing to overwrite the base image; output would be the same file")
    if os.path.exists(out_path) and not overwrite:
        raise PatchError("output already exists: %s (use overwrite to replace)" % out_path)
    with open(out_path, "wb") as f:
        f.write(out)
    report["out_path"] = out_path
    return report


def format_report(report):
    """Human-readable multi-line summary of an apply_patch report."""
    lines = []
    name = report["patch_name"]
    if report.get("patch_version"):
        name += "  (v%s)" % report["patch_version"]
    lines.append("patch:  %s" % name)
    if report.get("patch_cal_ids"):
        lines.append("for:    %s   (image: %s)" % (" / ".join(report["patch_cal_ids"]), report.get("base_cal_id")))
    for s in report["segments"]:
        lines.append("  %-13s %-30s @0x%05X  %d bytes"
                     % (s["status"], s["name"][:30], s["addr"], s["len"]))
    lines.append("changed: %d data bytes (+ checksum words = %d total)"
                 % (report["data_changed_bytes"], report["total_changed_bytes"]))
    if not report["base_was_clean"]:
        lines.append("note: base already carried a prior version here (in-place re-apply/upgrade)")
    if report["preserved"]:
        lines.append("kept the tune's existing value(s) (NOT reset to default): %s"
                     % ", ".join(report["preserved"]))
    if report.get("reset"):
        lines.append("RESET to this version's default (a different CAL layout there, or a gain from a new patch version): %s"
                     % ", ".join(report["reset"]))
    if report["forced"]:
        lines.append("FORCED segments (guard overridden): %s" % ", ".join(report["forced"]))
    for r in report["checksum_rows"]:
        w = r["bits"] // 4
        lines.append("  cksum  %-13s @0x%05X computed 0x%0*X [%s]"
                     % (r["name"], r["addr"], w, r["computed"], "OK" if r["ok"] else "BAD"))
    lines.append("APP_MAGIC: %s   flashable: %s"
                 % ("OK" if report["app_magic_ok"] else "INVALID",
                    "YES" if (report["checksums_ok"] and report["app_magic_ok"]) else "NO"))
    if "out_path" in report:
        lines.append("written: %s" % report["out_path"])
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# Offline self-test: exercise apply, re-apply, upgrade (changed + added + grown
# segments), and every guard.
# ----------------------------------------------------------------------------
def _mk_base():
    base = bytearray(ecu_profile.ROM_SIZE)
    for i in range(len(base)):
        base[i] = (i * 7 + 3) & 0xFF
    ecu_profile._write32(base, ecu_profile.APP_MAGIC_ADDR, ecu_profile.APP_MAGIC)
    base[ecu_profile.APP_VALID_FLAG_ADDR] |= 1
    # make the two arenas blank (0xFF) like a real free EB15/CAL arena
    for a in range(0xE96F0, 0xE96F0 + 0x400):
        base[a] = 0xFF
    for a in range(0x13CF8, 0x13CF8 + 0x10):
        base[a] = 0xFF
    for cell, val in ecu_profile.selftest_layout()["match"]:   # the code self-test's range pointers, as in the ROM
        ecu_profile._write32(base, cell, val)
    return ecu_profile.patch_checksums(base)


def selftest():
    keep = ecu_profile.checksum_layouts()
    ecu_profile.set_checksum_layouts([ecu_profile.selftest_layout()])   # the 19BE2A layout, matched by fingerprint
    try:
        _selftest()
    finally:
        ecu_profile.set_checksum_layouts(keep)


def _selftest():
    import base64 as b64
    enc = lambda b: b64.b64encode(b).decode()
    base = _mk_base()
    assert ecu_profile.Firmware(base).all_checksums_ok()

    HOOK = 0x44540
    stock_hook = bytes(base[HOOK:HOOK + 4])
    ptr_v1 = (0x0E96F0).to_bytes(4, "big")

    def patch_v(wrapper_len, params, extra_hook_ptr):
        segs = [
            {"addr": 0xE96F0, "name": "wrapper",
             "data_b64": enc(bytes([0xA5] * wrapper_len)), "owned": True},
            {"addr": 0x13CF8, "name": "params", "data_b64": enc(params), "owned": True},
            {"addr": HOOK, "name": "hook", "data_b64": enc(extra_hook_ptr),
             "expect_b64": enc(stock_hook), "accept_range": [0xE0000, 0xFFFFF]},
        ]
        return {"format": "VQ_BinPatch/1", "id": "selftest", "version": "x",
                "target": {"size": ecu_profile.ROM_SIZE, "require_app_magic": True},
                "fix_checksums": True, "segments": segs}

    # v1 onto a clean base
    p1 = load_patch_dict(patch_v(288, bytes([1, 2, 3, 4, 5, 6, 7, 8, 9, 10]), ptr_v1))
    out1, r1 = apply_patch(base, p1)
    assert out1[HOOK:HOOK + 4] == ptr_v1 and ecu_profile.Firmware(out1).all_checksums_ok()
    assert r1["base_was_clean"] and not r1["forced"]

    # re-apply v1 -> idempotent
    out1b, r1b = apply_patch(out1, p1)
    assert out1b == out1 and r1b["data_changed_bytes"] == 0

    # v2 UPGRADE in place: GROWN wrapper (320B), CHANGED params, ADDED 4th segment,
    # new wrapper pointer -> must apply onto the v1 image with NO force.
    def patch_v2():
        p = patch_v(320, bytes([9, 8, 7, 6, 5, 4, 3, 2, 1, 0]), (0x0E9700).to_bytes(4, "big"))
        p["segments"].append({"addr": 0x13D20, "name": "new param block",
                              "data_b64": enc(bytes([0x11, 0x22])), "owned": True})
        return load_patch_dict(p)
    out2, r2 = apply_patch(out1, patch_v2())
    assert out2[0xE96F0:0xE96F0 + 320] == bytes([0xA5] * 320), "grown wrapper not applied"
    assert out2[0x13D20:0x13D22] == bytes([0x11, 0x22]), "added segment not applied"
    assert out2[HOOK:HOOK + 4] == (0x0E9700).to_bytes(4, "big"), "hook not repointed"
    assert ecu_profile.Firmware(out2).all_checksums_ok()
    assert not r2["base_was_clean"], "v2 over v1 should report non-clean base"
    assert not r2["forced"], "v2 upgrade should NOT need force"

    # preserve: a patch UPDATE must not scrub tuned CAL values -------------------
    def preserve_patch(paramA_default, extra=None):
        segs = [
            {"addr": 0xE96F0, "name": "wrapper", "data_b64": enc(bytes([0xA5] * 16)), "owned": True},
            {"addr": 0x13CF8, "name": "paramA", "data_b64": enc(paramA_default), "preserve": True},
            {"addr": HOOK, "name": "hook", "data_b64": enc(ptr_v1),
             "expect_b64": enc(stock_hook), "accept_range": [0xE0000, 0xFFFFF]},
        ]
        if extra:
            segs.append(extra)
        return load_patch_dict({"format": "VQ_BinPatch/1", "id": "selftest", "version": "p",
                                "target": {"size": ecu_profile.ROM_SIZE, "require_app_magic": True},
                                "fix_checksums": True, "segments": segs})

    # clean base: paramA (blank 0xFF) is initialised to its default
    outp, rp = apply_patch(base, preserve_patch(bytes([0x00, 0x32])))   # default 0x0032
    assert outp[0x13CF8:0x13CFA] == bytes([0x00, 0x32]), "blank param not initialised"
    assert any(s["name"] == "paramA" and s["status"] == "initialized" for s in rp["segments"])

    # user tunes paramA, then an UPDATE (different default + an ADDED param) is applied:
    tuned = bytearray(outp)
    tuned[0x13CF8:0x13CFA] = bytes([0x00, 0x64])                        # user value 0x0064
    tuned = ecu_profile.patch_checksums(tuned)
    outp2, rp2 = apply_patch(tuned, preserve_patch(
        bytes([0x00, 0x10]),                                           # NEW default 0x0010
        {"addr": 0x13CFA, "name": "paramB (added)", "data_b64": enc(bytes([0x07])),
         "preserve": True}))
    assert outp2[0x13CF8:0x13CFA] == bytes([0x00, 0x64]), "tuned value was scrubbed!"
    assert outp2[0x13CFA] == 0x07, "newly added param not initialised"
    assert "paramA" in rp2["preserved"] and not rp2["base_was_clean"]
    assert ecu_profile.Firmware(outp2).all_checksums_ok()

    # preserve_if: a re-packed CAL block. The value is kept only when the base carries the same
    # layout byte; bytes left there by an older layout are reset to the default, never misread.
    LAY = 0x13CFE                                   # (inside the self-test image's blank CAL arena)
    def repack_patch(layout, default):
        return load_patch_dict({"format": "VQ_BinPatch/1", "id": "t", "name": "t", "version": "3", "segments": [
            {"addr": LAY, "name": "layout", "data_b64": enc(bytes([layout])), "owned": True},
            {"addr": 0x13D00, "name": "paramB", "data_b64": enc(default), "preserve": True,
             "preserve_if": {"addr": LAY, "data_b64": enc(bytes([layout]))}},
            {"addr": HOOK, "name": "hook", "data_b64": enc(bytes([0x00, 0x0E, 0x96, 0xF0])),
             "expect_b64": enc(stock_hook), "accept_range": [0xE0000, 0xFFFFF]}], "fix_checksums": True})
    old = bytearray(base); old[LAY] = 1; old[0x13D00:0x13D02] = bytes([0x12, 0x34])   # layout 1 left 0x1234 here
    o3, r3 = apply_patch(bytes(old), repack_patch(2, bytes([0x00, 0x50])))
    assert o3[0x13D00:0x13D02] == bytes([0x00, 0x50]) and r3["reset"] == ["paramB"] and not r3["base_was_clean"]
    tuned2 = bytearray(o3); tuned2[0x13D00:0x13D02] = bytes([0x00, 0x77])            # user tunes it under layout 2
    o4, r4 = apply_patch(bytes(tuned2), repack_patch(2, bytes([0x00, 0x50])))
    assert o4[0x13D00:0x13D02] == bytes([0x00, 0x77]) and r4["preserved"] == ["paramB"] and not r4["reset"]
    o5, r5 = apply_patch(base, repack_patch(2, bytes([0x00, 0x50])))                 # clean base: default
    assert o5[0x13D00:0x13D02] == bytes([0x00, 0x50]) and r5["base_was_clean"]

    # wrong ROM: hook word is neither stock nor an arena pointer -> refuse, then force
    bad = bytearray(base)
    bad[HOOK:HOOK + 4] = (0x00012345).to_bytes(4, "big")
    bad = ecu_profile.patch_checksums(bad)
    try:
        apply_patch(bad, p1)
    except PatchError:
        pass
    else:
        raise AssertionError("expected refusal on wrong-ROM hook")
    out_f, r_f = apply_patch(bad, p1, force=True)
    assert r_f["forced"] == ["hook"], "force should flag the hook segment"

    # Cal ID guard: the image's ECU ID must start with one of target.cal_ids, force or not
    idb = bytearray(base)
    idb[ecu_profile.ECU_ID_ADDR:ecu_profile.ECU_ID_ADDR + 2 * ecu_profile.ECU_ID_LEN] = b"19BE2A00000" * 2
    idbase = ecu_profile.patch_checksums(idb)
    good_id = ecu_profile.image_ecu_id(idbase)
    assert good_id == "19BE2A00000", good_id
    def idpatch(ids):
        return load_patch_dict({"format": "VQ_BinPatch/1", "id": "t", "version": "c",
                                "target": {"size": ecu_profile.ROM_SIZE, "cal_ids": ids},
                                "segments": [{"addr": 0x13CF8, "name": "p", "data_b64": enc(b"\x01\x02"),
                                              "owned": True}]})
    out_c, r_c = apply_patch(idbase, idpatch(["19be2a"]))       # matched on the leading characters, any case
    assert r_c["base_cal_id"] == good_id and out_c[0x13CF8:0x13CFA] == b"\x01\x02"
    apply_patch(idbase, idpatch(["1CM31C", "19BE2A"]))           # any listed calibration accepts
    for f in (False, True):
        try:
            apply_patch(idbase, idpatch(["1CM31C"]), force=f)
        except PatchError:
            pass
        else:
            raise AssertionError("expected Cal ID refusal (force=%s)" % f)
    blank = bytearray(idbase); blank[ecu_profile.ECU_ID_ADDR:ecu_profile.ECU_ID_ADDR + 2 * ecu_profile.ECU_ID_LEN] = \
        b"\xFF" * (2 * ecu_profile.ECU_ID_LEN)
    try:
        apply_patch(bytes(blank), idpatch(["19BE2A"]))
    except PatchError:
        pass
    else:
        raise AssertionError("expected refusal: no readable Cal ID")
    apply_patch(bytes(blank), idpatch([]))      # no cal_ids in the patch: not checked (older files)

    # overlap guard (generator bug)
    try:
        load_patch_dict({"format": "VQ_BinPatch/1", "target": {"size": ecu_profile.ROM_SIZE},
                         "segments": [
                             {"addr": 0x13CF8, "name": "a", "data_b64": enc(bytes(4))},
                             {"addr": 0x13CFA, "name": "b", "data_b64": enc(bytes(4))}]})
    except PatchError:
        pass
    else:
        raise AssertionError("expected overlap refusal")

    # size + bounds guards
    for bad_call in (lambda: apply_patch(base[:-1], p1),
                     lambda: apply_patch(base, load_patch_dict(
                         {"format": "VQ_BinPatch/1", "target": {"size": ecu_profile.ROM_SIZE},
                          "segments": [{"addr": 0xFFFFE, "name": "oob",
                                        "data_b64": enc(bytes(8))}]}))):
        try:
            bad_call()
        except PatchError:
            pass
        else:
            raise AssertionError("expected size/bounds refusal")

    print("binpatch self-test OK: clean apply + idempotent re-apply + in-place upgrade "
          "(grown/changed/added segments) + preserve-tuned-CAL + preserve_if (re-packed CAL) "
          "+ owned/expect/range/force "
          "+ Cal ID guard (wrong / unreadable ID refused, even forced) + overlap/size/bounds guards")


if __name__ == "__main__":
    selftest()
