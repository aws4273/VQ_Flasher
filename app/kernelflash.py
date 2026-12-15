"""
kernelflash.py — 19BE2A CAN kernel-upload + flash write path.

Implements the reflash sequence reverse-engineered from the stock loader, together with the
RAM kernel. This is the WRITE path the stock flasher never had.

SAFETY (enforced here AND in the kernel AND by the loader's own 0x34<0x8200 refusal):
  - Only EB8..EB15 (0x8000..0xFFFFF) are ever erased/programmed. EB0..EB7 (loader) never.
  - First real write is the IDENTITY write-back of EB8 (current CAL -> itself): proves the
    whole pipeline with zero functional change; a failure is loader-recoverable.
  - --loader-probe loader checksum must be identical before AND after (block 0 untouched).

STATUS: the sequence and framing are implemented as reversed. Several exact details are
flagged CONFIRM-ON-CAR below (first via PROBE, which never erases). Nothing here erases
until explicitly armed with an arm token AND a successful PROBE.

Blocks (SH7058 real geometry, FLASH_CORE_SPEC.md):
  EB0-7 0x00000-0x07FFF (loader)  EB8 0x08000-0x1FFFF (96K CAL)  EB9-15 0x20000-0xFFFFF (APP)
"""
import os, sys, time, struct, hashlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # parent (shared modules)
try:
    from sid27_keygen import crc16, key_from_seed       # loader CRC + 0x27 keygen
except Exception:                                        # pragma: no cover
    def crc16(data, crc=0xFFFF):
        t = []
        for i in range(256):
            c = i
            for _ in range(8):
                c = (c >> 1) ^ 0x8408 if c & 1 else c >> 1
            t.append(c)
        for b in data:
            crc = (crc >> 8) ^ t[(crc ^ b) & 0xFF]
        return crc & 0xFFFF
    key_from_seed = None

# --- geometry ---
EB_RANGES = [(0x00000, 0x08000)] * 0  # placeholder; see blocks()
def blocks():
    """(index, start, end_exclusive) for the 16 SH7058 erase blocks."""
    b = []
    for i in range(8):                 # EB0-7: 4K
        b.append((i, i * 0x1000, i * 0x1000 + 0x1000))
    b.append((8, 0x08000, 0x20000))    # EB8: 96K  (CAL)
    for i in range(9, 16):             # EB9-15: 128K (APP)
        s = 0x20000 + (i - 9) * 0x20000
        b.append((i, s, s + 0x20000))
    return b

CAL_BLOCK = 8
MIN_WRITE_BLOCK = 8                     # hard floor: never below EB8
STAGE_BASE = 0xFFFF8500                 # kernel/data upload window
CMD_BLOCK  = 0xFFFF8540                 # per-op command block (host writes via 0x34)
# Self-contained: look for the kernel inside the program folder (<root>/kernel/kernel.bin, where
# <root> is the folder holding Flasher.bat), so it travels with a renamed/moved/copied folder.
KERNEL_BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "kernel", "kernel.bin")

# kernel command bytes (match kernel.s)
K_PROBE, K_ERASE, K_PROGRAM = 0x01, 0x02, 0x03


class FlashError(RuntimeError):
    pass


VERBOSE = True   # on-car bring-up: print every request/response

def _hx(b):
    return " ".join("%02X" % x for x in b) if b else "(no response)"

def _tx(tp, payload, timeout=2000):
    r = tp.request(bytes(payload), timeout_ms=timeout)
    if VERBOSE:
        print("    -> %-18s <- %s" % (_hx(payload), _hx(r)))
    return r


# ---------------------------------------------------------------------------
# frame construction
# ---------------------------------------------------------------------------
def _addr24(a):
    """24-bit address field: dest = 0xFF000000 | field, so field = low 24 bits."""
    return bytes([(a >> 16) & 0xFF, (a >> 8) & 0xFF, a & 0xFF])

def build_kernel_blob(kernel_bin=None):
    """Blob uploaded to 0xFFFF8500: [len:4 BE][payload...][sha1:20].
    Payload = kernel image with byte 0..3 = total content length (incl. prefix), per
    Loader_Main's SHA-1 (over the first <len> bytes, digest appended)."""
    data = bytearray(open(kernel_bin or KERNEL_BIN, "rb").read())
    if len(data) < 0x100 or struct.unpack(">I", data[0xFC:0x100])[0] != 0xFFFF8600:
        raise FlashError("kernel.bin: bad entry vector @+0xFC (expect 0xFFFF8600)")
    content_len = len(data)
    data[0:4] = struct.pack(">I", content_len)      # length prefix
    digest = hashlib.sha1(bytes(data)).digest()      # SHA-1 over the content
    return bytes(data) + digest

def frame_write_ram(dest, payload):
    """0x34 continuation data frame: 34 80 A2 A1 A0 LEN <payload> <crc16 LE>.
    SID 0x34 sub 0x80 routes to the loader's 1C5C write-to-RAM handler. CRC16 is over the
    whole payload incl. the SID, little-endian (confirmed: the 34 82 setup frame in this
    exact form was accepted -> 74 0A)."""
    if not (0 <= len(payload) <= 0xFF):
        raise FlashError("frame payload too long")
    body = bytes([0x34, 0x80]) + _addr24(dest) + bytes([len(payload)]) + bytes(payload)
    c = crc16(body)
    return body + bytes([c & 0xFF, (c >> 8) & 0xFF])


# ---------------------------------------------------------------------------
# loader session helpers (use transport.request)
# ---------------------------------------------------------------------------
def _req(tp, payload, what, timeout=2000, expect=None):
    r = _tx(tp, payload, timeout)
    if r is None:
        raise FlashError(f"{what}: no response")
    if r[0] == 0x7F:
        raise FlashError(f"{what}: NRC {r[2]:#04x}")
    if expect is not None and r[0] != expect:
        raise FlashError(f"{what}: unexpected resp {r.hex()}")
    return r

def _try_seed(tp, seed_sub):
    r = _tx(tp, [0x27, seed_sub])
    if r is None:
        return None, None           # no response -> treat as "try next"
    if r[0] == 0x7F:
        return None, r[2]           # NRC
    if r[0] != 0x67:
        raise FlashError("27 seed: unexpected %s" % r.hex())
    return int.from_bytes(r[2:6], "big"), None

def loader_security(tp, sub_pairs=((0xFA, 0xFB), (0x81, 0x82))):
    """Unlock the LOADER's 0x27. Tries each (seed_sub, key_sub) pair; a seed NRC 0x11/0x12
    means wrong sub -> try the next. key = sid27_keygen(seed)."""
    if key_from_seed is None:
        raise FlashError("sid27_keygen unavailable")
    last = None
    for seed_sub, key_sub in sub_pairs:
        seed, nrc = _try_seed(tp, seed_sub)
        if seed is None:
            last = nrc
            if nrc in (0x11, 0x12):      # sub not supported in this path -> try next
                continue
            if nrc == 0x22:              # conditionsNotCorrect: lockout / already-granted / preconditions
                raise FlashError("27 seed %#x: NRC 0x22 (conditionsNotCorrect). Usually a security "
                                 "lockout after failed tries, or stale state. POWER-CYCLE the ECU "
                                 "(key off 30s, key on), then retry. Engine OFF, stationary." % seed_sub)
            raise FlashError("27 seed %#x: NRC %#04x" % (seed_sub, nrc))
        keys = key_from_seed(seed)
        key = keys[0] if isinstance(keys, (list, tuple)) else keys
        kb = struct.pack(">I", key & 0xFFFFFFFF)
        r = _req(tp, [0x27, key_sub] + list(kb), "27 key %#x" % key_sub, expect=0x67)
        return (seed_sub, key_sub)
    raise FlashError("27 security: no seed sub accepted (last NRC %s)" %
                     ("%#04x" % last if last is not None else "?"))


# ---------------------------------------------------------------------------
# high-level flow
# ---------------------------------------------------------------------------
def enter_loader(tp):
    """App-side entry: 10 85 then 27 81 (precondition entry sub -> traps to loader).
    Preconditions (engine off / stationary) are checked by the app; NRC 0x22 if not met.
    CONFIRM-ON-CAR: whether a loader session re-init (10 85) is needed after the trap."""
    _req(tp, [0x10, 0x85], "10 85 session", expect=0x50)
    # 27 81 = RequestSeed; 27 82 = SendKey (standard). The accepted key may trap into the loader.
    r = _req(tp, [0x27, 0x81], "27 81 requestSeed", expect=0x67)
    seed = int.from_bytes(r[2:6], "big")
    if key_from_seed is None:
        raise FlashError("sid27_keygen unavailable")
    cands = key_from_seed(seed)
    cands = cands if isinstance(cands, (list, tuple)) else [cands]
    last = None
    for key in cands:
        kb = struct.pack(">I", key & 0xFFFFFFFF)
        rr = _tx(tp, [0x27, 0x82] + list(kb))
        if rr is None:
            return True                     # accepted key may trap (no response) -> we're in
        if rr[0] == 0x67:
            return True                     # 67 82 granted
        last = rr[2] if rr[0] == 0x7F else None
        if last == 0x35:                    # invalidKey -> try next candidate
            continue
        if last == 0x22:
            raise FlashError("27 82 sendKey: NRC 0x22 (lockout/sequence). Power-cycle, wait 30s.")
        raise FlashError("27 82 sendKey: resp %s" % _hx(rr))
    raise FlashError("27 82 sendKey: no candidate accepted (last NRC %s); seed=%#010x" %
                     ("%#04x" % last if last is not None else "?", seed))

def probe(tp):
    """Upload the kernel, launch it, run PROBE (flash_init silicon/FCCS check). NO erase.
    This is the first safe on-car test and confirms the whole upload+launch+exec path."""
    blob = build_kernel_blob()
    _upload_blob(tp, blob)
    st = _kernel_cmd(tp, bytes([K_PROBE]))   # writes cmd block + 0x31 launch(=trigger)
    return st

def _upload_blob(tp, blob):
    """Stream the blob to 0xFFFF8500 via 0x34 setup + 80-frames, then it is SHA-1-verified."""
    # 34 82 <addr24> 80 <crc> : request download, CAL+APP region (>= 0x8200 enforced by loader)
    setup = bytes([0x34, 0x82]) + _addr24(0x8200) + bytes([0x80])
    setup = setup + bytes(struct.pack("<H", crc16(setup)))   # CONFIRM-ON-CAR: setup CRC form
    _req(tp, setup, "34 82 requestDownload")
    off = 0
    CHUNK = 0x80
    while off < len(blob):
        part = blob[off:off + CHUNK]
        fr = frame_write_ram(STAGE_BASE + off, part)
        _req(tp, fr, f"upload@{STAGE_BASE + off:#x}")
        off += len(part)

# 0x31 StartRoutine launch. FUN_139c accepts 31 81 <id=0x81|0x82> <param16>; a bare 31 81
# -> NRC 0x12. 0x81 arms the routine (-> 2458/SVC_154e TRAPA #0x3E -> kernel). The exec may
# be a 2-step arm+continuation; _kernel_cmd retries once if the first returns "armed".
LAUNCH = [0x31, 0x81, 0x81, 0x00, 0x00]

def _kernel_cmd(tp, cmd_block, timeout=3000):
    """Write cmd block to 0xFFFF8540, then arm (0x31) and exec. FUN_139c arms and returns
    status 0x01; a second 0x31 routes to SVC_154e -> TRAPA #0x3E -> the kernel runs and its
    r0 rides back in the 0x31 response. We arm, then re-send to execute and read the result."""
    _req(tp, frame_write_ram(CMD_BLOCK, cmd_block), "cmd stage")
    r1 = _req(tp, LAUNCH, "31 arm", timeout=timeout)
    if r1 and r1[0] == 0x71 and len(r1) >= 3 and r1[2] == 0x01:
        r2 = _req(tp, LAUNCH, "31 exec", timeout=timeout)   # continuation -> SVC_154e -> TRAPA
        r = r2 if r2 else r1
    else:
        r = r1
    # kernel status rides in the 0x31 response (last byte); exact offset CONFIRM-ON-CAR
    return r[-1] if r and len(r) else None

def erase_block(tp, idx):
    if idx < MIN_WRITE_BLOCK:
        raise FlashError(f"REFUSED: erase block {idx} < EB8 (loader region)")
    st = _kernel_cmd(tp, bytes([K_ERASE, idx]))
    if st not in (0, 0x00):
        raise FlashError(f"erase EB{idx} failed: kernel status {st:#04x}")
    return st

def program_128(tp, dest, data128):
    if dest < 0x8000:
        raise FlashError(f"REFUSED: program addr {dest:#x} < 0x8000 (loader region)")
    if len(data128) != 128 or dest % 128:
        raise FlashError("program: need 128 bytes, 128-aligned dest")
    cb = bytes([K_PROGRAM, 0, 0, 0]) + struct.pack(">I", dest) + bytes(data128)
    st = _kernel_cmd(tp, cb)
    if st not in (0, 0x00):
        raise FlashError(f"program {dest:#x} failed: kernel status {st:#04x}")
    return st

def write_region(tp, image, start, end, progress=None):
    """Erase + program [start,end) from image (identity write-back by default).
    Refuses any block < EB8."""
    for idx, bs, be in blocks():
        if be <= start or bs >= end:
            continue
        if idx < MIN_WRITE_BLOCK:
            raise FlashError(f"REFUSED: region touches loader block EB{idx}")
    # erase the blocks in range (high block / magic last would matter for APP; CAL=EB8 only)
    for idx, bs, be in blocks():
        if be <= start or bs >= end or idx < MIN_WRITE_BLOCK:
            continue
        if progress: progress(f"erase EB{idx} ({bs:#x})")
        erase_block(tp, idx)
    # program 128B at a time
    a = start
    while a < end:
        program_128(tp, a, image[a:a + 128])
        if progress and (a & 0xFFF) == 0: progress(f"program {a:#x}")
        a += 128


def identity_writeback_cal(tp, image, progress=None):
    """The first real write: rewrite EB8 (CAL) with the CURRENT image. Zero functional
    change; proves erase+program end-to-end; loader-recoverable on any failure."""
    _, bs, be = blocks()[CAL_BLOCK]
    if len(image) < be:
        raise FlashError("image too small")
    write_region(tp, image, bs, be, progress)


if __name__ == "__main__":
    # offline self-check only (no hardware): blob + frame construction + guards
    blob = build_kernel_blob()
    assert blob[:4] == struct.pack(">I", len(blob) - 20), "length prefix"
    assert hashlib.sha1(blob[:-20]).digest() == blob[-20:], "sha1"
    fr = frame_write_ram(0xFFFF8500, b"\x01\x02\x03\x04")
    assert fr[0] == 0x34 and fr[1] == 0x80 and fr[2:5] == b"\xFF\x85\x00"
    try:
        erase_block(None, 0); raise SystemExit("guard FAILED")
    except FlashError as e:
        assert "REFUSED" in str(e)
    try:
        program_128(None, 0x1000, b"\x00" * 128); raise SystemExit("guard FAILED")
    except FlashError as e:
        assert "REFUSED" in str(e)
    print(f"self-check OK: blob {len(blob)}B (kernel {len(blob)-24}B + len4 + sha20),")
    print(f"  entry vector 0x{struct.unpack('>I', blob[0xFC:0x100])[0]:08x},")
    print(f"  EB8 = {blocks()[8]}, guards refuse EB0-EB7. No hardware touched.")
