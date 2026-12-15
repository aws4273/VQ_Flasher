#!/usr/bin/env python3
"""
ecu_profile.py - the reflash profile of the Nissan VQ40DE SH7058 ECU, in one place.

Every constant here was recovered from the stock loader of a Nissan VQ40DE ECU
(Renesas SH7058, big-endian; calibration 19BE2A) by static reverse engineering and,
where marked CONFIRMED, checked against the ROM dump itself.

Other calibrations of the same ECU share the loader and the diagnostic services, but
the checksum layout below has only been proven on the calibrations listed in
"Supported Calibrations.csv". A write is refused unless the image's Cal ID is in that
list AND the image carries the checksum layout this module knows (see prepare_write).

What is PINNED (byte-exact, verified):
  * CAN diagnostic IDs and baud, ISO-TP/KWP2000-on-CAN framing.
  * SID 0x27 SecurityAccess algorithm (CRC-16 based) -> see sid27_keygen.py.
    Key is computable from the 4-byte seed alone (salt 0xFFFF on this bin).
  * Sum16 checksum: two regions, stored 16-bit word at each region start,
    value = sum of the big-endian 16-bit words from (start+2) to end.
    VERIFIED against 19BE2A: CAL @0x8200 = 0xF325, APP @0x20000 = 0xF4D9.
  * App-validity magic 0x4E4855F9 @ 0xFFF84 (entry gate).

What is NOT yet byte-exact (must be confirmed on a bench before a real write):
  * The exact on-wire sub-framing of SID 0x34 RequestDownload and SID 0x36
    TransferData (address/length format; per-block data length). The loader
    stages 0x80-byte buffers and SHA-1-verifies each programmed block, but the
    precise request layout was not pinned statically. These are parameterized
    below (TRANSFER_*). The DEFAULTS follow the nisprog/Nissan convention and
    are a STARTING POINT, not a guarantee. Capture a known-good reflash or
    confirm on a bench harness first.

Nothing in this module talks to hardware or computes anything destructive.
"""

import os
import re
import sys

# Make the sibling sid27_keygen.py importable whether this package is run
# from live/ or from live/flasher/.
_HERE = os.path.dirname(os.path.abspath(__file__))
_PARENT = os.path.dirname(_HERE)
for _p in (_PARENT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import sid27_keygen  # noqa: E402  (our verified SID 0x27 key generator)


# ----------------------------------------------------------------------------
# Identity / memory map
# ----------------------------------------------------------------------------
ECU_NAME = "Nissan VQ40DE (SH7058)"
APP_NAME = "VQ_Flasher"                          # the program's name (window title, log headers)
APP_TITLE = "VQ_Flasher"                         # the name in the title bar, Settings and --help
APP_VERSION = "1.0.0"                            # shown in Settings, --help / --version, and every read and write log

# The legal notice: shown in Settings (Legal), in --help, at the start of every write, and in the README.
LEGAL_SHORT = ("Off-road and competition use only. Provided as is, without warranty; use at your own risk. "
               "Not affiliated with Nissan or Renesas.")
LEGAL_POINTS = (
    ("Off-road and competition use only.",
     "In the United States and many other countries it is illegal to remove, disable or change an emissions "
     "control on a vehicle used on public roads, or to sell or install software that does. You are responsible "
     "for following the laws where you live and drive."),
    ("Use at your own risk.",
     "A write that goes wrong can leave the ECU unable to start the engine, and a changed calibration can damage "
     "the engine, transmission or other parts. It can also affect your warranty and emissions inspections. Read "
     "your ECU and keep the backup before you write anything."),
    ("No warranty.",
     "VQ_Flasher is provided as is, without warranty of any kind. Its authors are not liable for any damage, "
     "injury, loss, fine or other claim that comes from using it."),
    ("Not affiliated with Nissan or Renesas.",
     "Nissan, Xterra and Frontier are trademarks of Nissan. Renesas and SH7058 are trademarks of Renesas "
     "Electronics. They are named only to identify the vehicles and hardware VQ_Flasher works with; neither "
     "company makes, approves or supports it."),
    ("Your images and logs are yours.",
     "VQ_Flasher contains no Nissan software: it reads the ECU you connect it to. Do not share stock or tuned "
     "images you have no right to share. Backups and logs can identify your vehicle."),
)


def legal_text(width=None):
    """The legal notice as plain text: one paragraph per point, its heading first."""
    import textwrap
    out = []
    for head, body in LEGAL_POINTS:
        para = "%s %s" % (head, body)
        out.append(textwrap.fill(para, width) if width else para)
    return "\n\n".join(out)
ROM_SIZE = 0x100000              # 1 MiB flash

# The chip ID. The loader carries an ID block at 0x50B4: "LOADER80", "DATABASE", then the chip text
# "SH705828N" @0x50D2. "SH7058" is the Renesas SH7058 microcontroller (1 MiB of flash); "28N" after it is the
# ECU maker's variant tag for this loader. The text is written in the loader, not read from the silicon.
# Reads cover exactly 1 MiB, so a read needs an SH7058; a write needs exactly the loader it was proven on.
LOADER_ID = "SH705828N"
CHIP_FAMILY = "SH7058"
LOADER_ID_ADDR = 0x50D2
LOADER_BLOCK = (0x50B4, 0x30)    # the ID block (start, length): read first, before searching the whole loader
LOADER_SPAN = (0x0000, 0x8000)   # the loader area searched when the ID is not at the usual place
_CHIP_RE = re.compile(rb"SH7\d{3}[0-9A-Z]{0,6}")


def find_chip_id(buf):
    """The chip text in a piece of loader ('SH705828N'), or None when there is none."""
    m = _CHIP_RE.search(bytes(buf or b""))
    return m.group().decode("ascii") if m else None


def image_chip_id(img):
    """The chip text an image's loader carries, or None."""
    return find_chip_id(bytes(img[LOADER_SPAN[0]:LOADER_SPAN[1]]))


def chip_read_problem(chip):
    """Why an ECU with this chip text must not be read (None when it may). A read covers exactly 1 MiB, so only
    an SH7058 is read: a bigger chip would give a backup that looks complete but is cut short."""
    if not chip:
        return ("no chip ID was found in the ECU's loader, so the size of its flash is unknown and a 1 MiB read "
                "could be incomplete")
    if not chip.startswith(CHIP_FAMILY):
        return ("this ECU's chip is %s. VQ_Flasher reads %s chips only (1 MiB of flash), so a read could be "
                "incomplete" % (chip, CHIP_FAMILY))
    return None


def chip_note(chip):
    """A one-line note for a readable chip whose loader is not the proven one, else ''."""
    if chip and chip != LOADER_ID:
        return ("loader %s is not %s, the one VQ_Flasher was proven on: reading works, writes are refused"
                % (chip, LOADER_ID))
    return ""

# ----------------------------------------------------------------------------
# Calibration identity + the Supported Calibrations list (the write gate)
# ----------------------------------------------------------------------------
# The ECU ID lives at 0x8204 in every image: 11 characters, stored TWICE back to back
# (0x8204-0x820E and 0x820F-0x8219), e.g. '19BE2A00000'. Its leading characters are the
# calibration ID ('19BE2A'). Tunes keep the ID of the stock calibration they started from.
ECU_ID_ADDR = 0x8204
ECU_ID_LEN = 11
SUPPORTED_CSV_NAME = "Supported Calibrations.csv"
_CAL_ID_HEADERS = ("calid", "calibrationid", "calibration", "ecuid", "romid")


def norm_cal_id(s):
    """Canonical form of a Cal ID / ECU ID for comparing: upper-case, no blanks."""
    return "".join(str(s or "").split()).upper()


def ecu_id_from_copies(raw):
    """The ECU ID from the 22 bytes at 0x8204 (the ID stored twice), or None when it cannot be
    trusted: too short, blank, unprintable, or the two copies differ."""
    n = ECU_ID_LEN
    if raw is None or len(raw) < 2 * n:
        return None
    c1, c2 = bytes(raw[:n]), bytes(raw[n:2 * n])
    if c1 != c2 or not all(0x20 < c < 0x7F for c in c1):
        return None
    return c1.decode("ascii")


def image_ecu_id(buf):
    """The ECU ID an image carries at 0x8204, or None when it has none that can be trusted."""
    return ecu_id_from_copies(buf[ECU_ID_ADDR:ECU_ID_ADDR + 2 * ECU_ID_LEN])


# The write allow-list. VQ_Flasher writes only these calibrations: for each one the checksum layout and the
# write path are verified. It is part of the program on purpose, so editing a file cannot widen it. Each
# revision is its own entry, so the ECU and the image must still report the same Cal ID. The Supported
# Calibrations CSV only adds the details shown beside each one (vehicle, notes).
SUPPORTED_CAL_IDS = ("19BE2A", "19BE2B", "19BE2C")

_SUPPORTED_COL = "vqflashersupported"          # the 'VQ_Flasher Supported' column, normalized
_YES = ("yes", "y", "true", "1", "x")


def _hdr_key(h):
    return norm_cal_id(h).replace("_", "").replace("-", "").lower()


def _older_cal_ids(cell):
    """The older revisions a catalog row lists ('9BE2A; 9BE2B') as Cal IDs: '1' + the 5-character suffix of the
    23710- part number ('9BE2A' -> '19BE2A'). A token that already is a 6-character '1....' ID is kept as is."""
    out = []
    for tok in str(cell or "").replace(",", ";").replace("/", ";").split(";"):
        t = norm_cal_id(tok)
        if t.startswith("23710-"):
            t = t[6:]
        if len(t) == 5 and t.isalnum():
            out.append("1" + t)
        elif len(t) == 6 and t.startswith("1") and t.isalnum():
            out.append(t)
    return out


def catalog_details(path):
    """Read the Supported Calibrations CSV for its details -> (details, marked, error).
    details: {cal_id: {'description', 'notes'}} for every calibration it lists. In the catalog layout each row
    gives its latest_rom_id and every older revision in older_or_service_pns_that_flash_to_it.
    marked: the Cal IDs of the rows marked Yes in its 'VQ_Flasher Supported' column (None when it has no such
    column). The CSV never decides what may be written: SUPPORTED_CAL_IDS does."""
    import csv as _csv
    if not path:
        return {}, None, "no Supported Calibrations file is set"
    if not os.path.exists(path):
        return {}, None, "file not found: %s" % path
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            lines = [ln for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]
        rows = list(_csv.reader(lines))
    except Exception as e:
        return {}, None, "could not read %s (%s)" % (path, e)
    if not rows:
        return {}, None, "the file lists no calibrations: %s" % path
    hdr = [_hdr_key(h) for h in rows[0]]
    col = lambda *names: next((i for i, h in enumerate(hdr) if h in names), None)
    cell = lambda r, i: (r[i].strip() if i is not None and len(r) > i else "")
    details, marked = {}, (set() if _SUPPORTED_COL in hdr else None)
    if marked is not None:                                    # the calibration catalog
        scol, tcol = col(_SUPPORTED_COL), col("recordtype")
        icol = col("latestromid", "romid", "calid", "calibrationid")
        ocol = next((i for i, h in enumerate(hdr) if h.startswith("older")), None)
        ncol = col("notes", "note")
        if icol is None:
            return {}, None, "the file has no latest_rom_id column: %s" % path
        desc_cols = [col(n) for n in ("model", "modelyear", "drive", "trans")]
        for r in rows[1:]:
            if tcol is not None and cell(r, tcol).lower() != "calibration":
                continue
            desc = " ".join(v for v in (cell(r, i) for i in desc_cols[:2]) if v)
            desc = ", ".join(v for v in [desc] + [cell(r, i) for i in desc_cols[2:]] if v)
            for cid in [norm_cal_id(cell(r, icol))] + _older_cal_ids(cell(r, ocol)):
                if len(cid) < 4:
                    continue
                details.setdefault(cid, {"description": desc, "notes": cell(r, ncol)})
                if cell(r, scol).lower() in _YES:
                    marked.add(cid)
    else:                                                     # a plain list: Cal ID, Description, Notes
        icol = col(*_CAL_ID_HEADERS)
        body = rows[1:] if icol is not None else rows
        icol = icol or 0
        dcol, ncol = col("description", "vehicle", "name"), col("notes", "note", "comment")
        for r in body:
            cid = norm_cal_id(cell(r, icol))
            if len(cid) >= 4:
                details.setdefault(cid, {"description": cell(r, dcol), "notes": cell(r, ncol)})
    if not details:
        return {}, marked, "the file lists no calibrations: %s" % path
    return details, marked, None


def load_supported_cals(path=None):
    """The calibrations VQ_Flasher may write -> (rows, note). rows always holds every SUPPORTED_CAL_IDS entry as
    {'cal_id', 'description', 'notes'}, with the details taken from the CSV at `path` when it can be read. note is
    None, or one line saying the details could not be read or that the CSV's 'VQ_Flasher Supported' column does
    not match the built-in list (the built-in list decides either way)."""
    details, marked, err = catalog_details(path) if path else ({}, None, None)
    rows = []
    for cid in SUPPORTED_CAL_IDS:
        d = details.get(cid, {})
        rows.append({"cal_id": cid, "description": d.get("description", ""), "notes": d.get("notes", "")})
    note = None
    if err:
        note = "calibration details unavailable (%s)" % err
    elif marked is not None and marked != set(SUPPORTED_CAL_IDS):
        note = ("the VQ_Flasher Supported column marks %s, but VQ_Flasher writes only %s; the built-in list decides"
                % (", ".join(sorted(marked)) or "nothing", ", ".join(SUPPORTED_CAL_IDS)))
    return rows, note


def match_supported(ecu_id, cals):
    """The Supported Calibrations row an ECU ID belongs to (its Cal ID is the ID or a leading part of
    it - '19BE2A' matches '19BE2A00000'), longest Cal ID first; None when there is none."""
    eid = norm_cal_id(ecu_id)
    if not eid:
        return None
    for row in sorted(cals or [], key=lambda r: -len(r["cal_id"])):
        if eid.startswith(row["cal_id"]):
            return row
    return None

# App-validity gate (Loader_ResetEntry 0x2614): loader stays in reprogramming
# mode unless the application image is valid.
APP_MAGIC = 0x4E4855F9           # big-endian longword @ APP_MAGIC_ADDR
APP_MAGIC_ADDR = 0xFFF84
APP_VALID_FLAG_ADDR = 0xFFF80    # bit0 must be set for a valid app

# ----------------------------------------------------------------------------
# CAN / ISO-TP
# ----------------------------------------------------------------------------
CAN_BAUD = 500000
REQ_ID_PHYS = 0x7E0              # tester -> ECU (physical)
REQ_ID_FUNC = 0x7DF             # tester -> all (functional)
RESP_ID = 0x7E8                  # ECU -> tester
ISO_TP_MAX_LEN = 0x200           # loader RX accepts up to 512 bytes/message

# ----------------------------------------------------------------------------
# KWP2000 service IDs (loader service table @ 0x4E84)
# ----------------------------------------------------------------------------
SID_START_DIAGNOSTIC = 0x10
SID_READ_MEM_BY_ADDR = 0x23      # present in the APPLICATION, NOT the loader
SID_SECURITY_ACCESS = 0x27
SID_START_ROUTINE = 0x31
SID_REQUEST_DOWNLOAD = 0x34
SID_REQUEST_UPLOAD = 0x35
SID_TRANSFER_DATA = 0x36
SID_REQUEST_TRANSFER_EXIT = 0x37
SID_TESTER_PRESENT = 0x3E
POSITIVE_RESPONSE_BIT = 0x40     # positive response SID = request SID + 0x40
NEGATIVE_RESPONSE = 0x7F
NRC_RESPONSE_PENDING = 0x78

# Diagnostic session subfunctions.
SESSION_DEFAULT = 0x81
SESSION_REPROGRAM = 0x85         # typical reprogramming session (confirm on bench)
SESSION_RAM_READ = 0xFB          # app extended session used by ramlog (read)

# SecurityAccess subfunctions.
SA_REQUEST_SEED = 0x01
SA_SEND_KEY = 0x02

# ----------------------------------------------------------------------------
# Transfer framing (PARAMETERIZED - confirm on bench; see module docstring)
# ----------------------------------------------------------------------------
# Per-block payload size. The loader stages 0x80-byte buffers; nisprog's stock
# path sends 32-byte data chunks. Kept configurable.
TRANSFER_BLOCK_SIZE = 0x80

# RequestDownload (0x34) request layout. Nissan stock loaders commonly use a
# fixed "34 <fmt>" with the length/offset implied by the session. We model it
# as: 0x34 then an optional address (addr_bytes) and size (size_bytes). The
# defaults below send no address (whole-image download) which matches a loader
# that programs sequentially from a fixed base; override per bench findings.
REQUEST_DOWNLOAD_SEND_ADDR = False
REQUEST_DOWNLOAD_ADDR_BYTES = 4
REQUEST_DOWNLOAD_SIZE_BYTES = 4

# ----------------------------------------------------------------------------
# Checksum (Sum16) - VERIFIED against the ROM dump
# ----------------------------------------------------------------------------
# (name, stored_word_addr, region_end_inclusive). The summed region starts at
# stored_word_addr + 2 and runs through region_end_inclusive.
CHECKSUM_REGIONS = [
    ("CAL", 0x8200, 0x1FFFF),
    ("APP", 0x20000, 0xFFFFF),
]


def sum16_words(buf, start, end_inclusive):
    """Sum of big-endian 16-bit words over [start, end_inclusive], mod 2^16."""
    s = 0
    for a in range(start, end_inclusive + 1, 2):
        s = (s + ((buf[a] << 8) | buf[a + 1])) & 0xFFFF
    return s


def read16(buf, addr):
    return (buf[addr] << 8) | buf[addr + 1]


def checksum_report(buf):
    """Return a list of dicts describing each region's stored vs computed word."""
    out = []
    for name, stored_addr, end in CHECKSUM_REGIONS:
        stored = read16(buf, stored_addr)
        computed = sum16_words(buf, stored_addr + 2, end)
        out.append({
            "name": name,
            "stored_addr": stored_addr,
            "region": (stored_addr + 2, end),
            "stored": stored,
            "computed": computed,
            "ok": stored == computed,
        })
    return out


# ----------------------------------------------------------------------------
# Whole-flash integrity signature (XOR + SUM, 32-bit) - CODE-PROVEN 2026-11-26.
# ----------------------------------------------------------------------------
# The ECM runs a background integrity march (DataOrStub_215B8 @0x215B8, checked by
# DataOrStub_216CA @0x216CA) that XORs and 32-bit-SUMs every u32 word over
# [0x8200, 0x100000) EXCEPT four reserved words it skips: 0x8200 (CAL Sum16 word),
# 0x20000 (APP Sum16 word), and 0x97AC / 0x97B4 (where the expected XOR / SUM are
# stored). It compares the running result to the u32 at 0x97AC (XOR) and 0x97B4
# (SUM); on mismatch it stores P0605 (internal id 0x70), which carries the VDC
# attribute -> VDC light + limp at key-on. This is SEPARATE from the Sum16 words
# and from the ECU's own 31 82 verify - neither TunerPro nor the Sum16 patch touch
# 0x97AC/0x97B4, so ANY edited CAL byte breaks this and limps the truck. We MUST
# recompute it on every write. Verified: stock READ computes XOR 0x61838BFA /
# SUM 0x0398FD80, exactly matching the stored values.
INTEGRITY_XOR_ADDR = 0x97AC
INTEGRITY_SUM_ADDR = 0x97B4
INTEGRITY_RANGE = (0x8200, 0x100000)            # [start, end)
INTEGRITY_SKIP = (0x8200, 0x20000, 0x97AC, 0x97B4)


def integrity_sig(buf):
    """Return (xor, sum) as 32-bit ints over INTEGRITY_RANGE, skipping the reserved words."""
    skip = set(INTEGRITY_SKIP)
    x = 0
    s = 0
    start, end = INTEGRITY_RANGE
    for a in range(start, end, 4):
        if a in skip:
            continue
        v = (buf[a] << 24) | (buf[a + 1] << 16) | (buf[a + 2] << 8) | buf[a + 3]
        x ^= v
        s = (s + v) & 0xFFFFFFFF
    return x & 0xFFFFFFFF, s & 0xFFFFFFFF


def _read32(buf, addr):
    return (buf[addr] << 24) | (buf[addr + 1] << 16) | (buf[addr + 2] << 8) | buf[addr + 3]


def _write32(out, addr, v):
    out[addr] = (v >> 24) & 0xFF
    out[addr + 1] = (v >> 16) & 0xFF
    out[addr + 2] = (v >> 8) & 0xFF
    out[addr + 3] = v & 0xFF


def integrity_report(buf):
    """Stored vs computed whole-flash integrity signature."""
    cx, cs = integrity_sig(buf)
    return {
        "stored_xor": _read32(buf, INTEGRITY_XOR_ADDR),
        "stored_sum": _read32(buf, INTEGRITY_SUM_ADDR),
        "computed_xor": cx,
        "computed_sum": cs,
        "ok": _read32(buf, INTEGRITY_XOR_ADDR) == cx and _read32(buf, INTEGRITY_SUM_ADDR) == cs,
    }


# ----------------------------------------------------------------------------
# Code self-test (SUM + XOR, 32-bit) over the low APP code - FOUND ON THE CAR 2026-12-03.
# ----------------------------------------------------------------------------
# A SECOND background march (driver Shared_217E0 @0x217E0, set-up 0x217BC, check
# Shared_2186E @0x2186E) SUMs and XORs every u32 word from the address in the pointer
# cell 0x2255C (= 0x2040C) through the address in 0x22560 (= 0x224B0, inclusive), in 18
# slices, and compares the result with the u32 at 0x20404 (SUM) and 0x20408 (XOR). On a
# mismatch it stores P0605 (internal id 0x70) - the same code the whole-flash march sets.
# The swept range is application CODE and includes the per-tick task table (0x21AB0..),
# so a CAL-only tune can never disturb it - but a code patch that repoints a task-table
# word DOES: VQ_Patch v10 (spark hook 0x21BDC) left the two expected words stale and the
# truck stored P0605 at key-on after the _017 flash. Both words sit inside the APP Sum16
# and the whole-flash integrity ranges, so they must be written BEFORE those.
# Verified: stock, _015 and _016 compute SUM 0x72DDC04D / XOR 0x795F35C3 = the stored words.
CODETEST_SUM_ADDR = 0x20404
CODETEST_XOR_ADDR = 0x20408
CODETEST_RANGE = (0x2040C, 0x224B4)             # [start, end)  (last word swept = 0x224B0)
CODETEST_PTRS = ((0x2255C, 0x2040C), (0x22560, 0x224B0))   # (pointer cell, value) the ECU sweeps by


def codetest_sig(buf):
    """Return (sum, xor) as 32-bit ints over CODETEST_RANGE."""
    x = 0
    s = 0
    for a in range(CODETEST_RANGE[0], CODETEST_RANGE[1], 4):
        v = (buf[a] << 24) | (buf[a + 1] << 16) | (buf[a + 2] << 8) | buf[a + 3]
        x ^= v
        s = (s + v) & 0xFFFFFFFF
    return s, x


def codetest_report(buf):
    """Stored vs computed code self-test words. `ptrs_ok` = the image's own range pointers are the
    ones this code assumes (if not, this is a different ROM and nothing here is trusted)."""
    cs, cx = codetest_sig(buf)
    return {
        "stored_sum": _read32(buf, CODETEST_SUM_ADDR), "stored_xor": _read32(buf, CODETEST_XOR_ADDR),
        "computed_sum": cs, "computed_xor": cx,
        "ptrs_ok": all(_read32(buf, a) == v for a, v in CODETEST_PTRS),
        "ok": (_read32(buf, CODETEST_SUM_ADDR) == cs and _read32(buf, CODETEST_XOR_ADDR) == cx
               and all(_read32(buf, a) == v for a, v in CODETEST_PTRS)),
    }


def all_checksum_rows(buf):
    """Unified list of ALL the checks the ECU enforces, newest reporting shape.

    Each row: name, addr, stored, computed, bits (16 or 32), ok. Covers the two
    Sum16 words (CAL @0x8200, APP @0x20000), the whole-flash integrity signature
    (XOR @0x97AC, SUM @0x97B4) and the code self-test (SUM @0x20404, XOR @0x20408).
    One source of truth for every place that displays or gates on checksums.
    """
    rows = []
    for r in checksum_report(buf):
        rows.append({"name": "%s Sum16" % r["name"], "addr": r["stored_addr"],
                     "stored": r["stored"], "computed": r["computed"],
                     "bits": 16, "ok": r["ok"]})
    ig = integrity_report(buf)
    rows.append({"name": "Integrity XOR", "addr": INTEGRITY_XOR_ADDR,
                 "stored": ig["stored_xor"], "computed": ig["computed_xor"],
                 "bits": 32, "ok": ig["stored_xor"] == ig["computed_xor"]})
    rows.append({"name": "Integrity SUM", "addr": INTEGRITY_SUM_ADDR,
                 "stored": ig["stored_sum"], "computed": ig["computed_sum"],
                 "bits": 32, "ok": ig["stored_sum"] == ig["computed_sum"]})
    ct = codetest_report(buf)
    rows.append({"name": "CodeTest SUM", "addr": CODETEST_SUM_ADDR,
                 "stored": ct["stored_sum"], "computed": ct["computed_sum"],
                 "bits": 32, "ok": ct["ptrs_ok"] and ct["stored_sum"] == ct["computed_sum"]})
    rows.append({"name": "CodeTest XOR", "addr": CODETEST_XOR_ADDR,
                 "stored": ct["stored_xor"], "computed": ct["computed_xor"],
                 "bits": 32, "ok": ct["ptrs_ok"] and ct["stored_xor"] == ct["computed_xor"]})
    return rows


def format_checksum_row(r, bad_mark="<<< BAD", ok_mark="OK"):
    """Render one all_checksum_rows() entry, width-correct for 16- or 32-bit."""
    w = r["bits"] // 4
    return ("%-13s @0x%05X : stored 0x%0*X  computed 0x%0*X  %s" %
            (r["name"], r["addr"], w, r["stored"], w, r["computed"],
             ok_mark if r["ok"] else bad_mark))


def patch_checksums(buf):
    """Return a NEW bytearray with the code self-test words, the integrity signature AND both
    Sum16 words corrected.

    The input is not modified. This is what you call after editing calibration
    or application bytes, so the loader's own verify (result code 2 = OK) passes
    AND both of the ECM's background marches (code self-test 0x20404/0x20408, whole-flash
    integrity 0x97AC/0x97B4) pass at key-on.
    ORDER MATTERS: the code self-test words lie inside the integrity and APP Sum16 ranges,
    the integrity signature skips the Sum16 words, and the CAL Sum16 covers 0x97AC/0x97B4 -
    so: code self-test FIRST, then the integrity signature, then the Sum16 words.
    """
    out = bytearray(buf)
    # 0) code self-test (0x20404 = SUM, 0x20408 = XOR) - only on a ROM whose range pointers we know
    if all(_read32(out, a) == v for a, v in CODETEST_PTRS):
        csum, cxor = codetest_sig(out)
        _write32(out, CODETEST_SUM_ADDR, csum)
        _write32(out, CODETEST_XOR_ADDR, cxor)
    # 1) whole-flash integrity signature (0x97AC = XOR, 0x97B4 = SUM) - must precede Sum16
    xor, ssum = integrity_sig(out)
    _write32(out, INTEGRITY_XOR_ADDR, xor)
    _write32(out, INTEGRITY_SUM_ADDR, ssum)
    # 2) Sum16 words (now including the freshly written 0x97AC/0x97B4)
    for name, stored_addr, end in CHECKSUM_REGIONS:
        computed = sum16_words(out, stored_addr + 2, end)
        out[stored_addr] = (computed >> 8) & 0xFF
        out[stored_addr + 1] = computed & 0xFF
    return out


# ----------------------------------------------------------------------------
# VQ_Patch metadata header (written by build_vqpatch.py / the .vqpatch) - lets the
# flasher report which VQ_Patch + tune revision is installed and which programs
# are enabled. Layout mirrors build_vqpatch.VQP_* (CAL/EB8, big-endian):
#   0x13D02  4B  MAGIC 0x56515031 'VQP1'
#   0x13D06  1B  CAL layout version (1 = v4..v9, 2 = packed, v10+)
#   0x13D07  1B  patch version
#   0x13D08  2B  tune version (user-set up to v15's first build; 0 since then - the tune NAME is
#                in the TUNE_INFO block at 0x1FE00, stamped by VQ_Flasher)
#   0x13D0A 16B  program enable flags, 1 byte each (0=off, 1=on)
# ----------------------------------------------------------------------------
VQP_MAGIC = 0x56515031                # 'VQP1'
VQP_HDR_ADDR = 0x13D02
VQP_ENABLES_ADDR = 0x13D0A
VQP_ENABLES_LEN = 16
VQP_PROGRAM_NAMES = {
    0: "High-Idle",
    1: "High-coolant CEL flash + rev limiter",
    2: "Rev-match",
    4: "Cruise shift-resume",
}
# Slots of programs a later patch version removed: listed only when an (older) image still has them switched on.
VQP_RETIRED_NAMES = {
    3: "4LO pedal-RPM governor (VQ_Patch v16 and older; removed in v17)",
}


def vq_patch_info(buf):
    """Decode the VQ_Patch metadata header. Returns {'present': False} on a stock /
    pre-header image, else patch/tune version and the per-program enable flags."""
    if VQP_HDR_ADDR + 4 > len(buf) or _read32(buf, VQP_HDR_ADDR) != VQP_MAGIC:
        return {"present": False}
    hdr_ver = buf[VQP_HDR_ADDR + 4]
    patch_ver = buf[VQP_HDR_ADDR + 5]
    tune_ver = (buf[VQP_HDR_ADDR + 6] << 8) | buf[VQP_HDR_ADDR + 7]
    enables = list(buf[VQP_ENABLES_ADDR:VQP_ENABLES_ADDR + VQP_ENABLES_LEN])
    programs = [{"slot": i, "name": VQP_PROGRAM_NAMES.get(i, VQP_RETIRED_NAMES.get(i, "slot %d (reserved)" % i)),
                 "enabled": enables[i] == 1}     # the patch runs a program only if its byte == 1
                for i in range(VQP_ENABLES_LEN)
                if i in VQP_PROGRAM_NAMES or enables[i]]
    return {"present": True, "hdr_ver": hdr_ver, "patch_ver": patch_ver,
            "tune_ver": tune_ver, "enables": enables, "programs": programs}


def format_vq_patch_info(info):
    """One-block human summary of vq_patch_info()."""
    if not info.get("present"):
        return "VQ_Patch: not installed (no 'VQP1' header - stock or pre-header tune)"
    tv = (", tune v%d" % info["tune_ver"]) if info["tune_ver"] else ""
    lines = ["VQ_Patch: installed  (patch v%d%s, header fmt %d)"
             % (info["patch_ver"], tv, info["hdr_ver"])]
    for p in info["programs"]:
        lines.append("    [%s] %s" % ("on " if p["enabled"] else "off", p["name"]))
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# TUNE_INFO block - the name of the .bin that was written, stamped by VQ_Flasher (2026-12-05)
# ----------------------------------------------------------------------------
# 256 bytes of calibration space that is erased (0xFF) in the stock ROM and in every tune (the only blank run in
# CAL is 0x13E0E-0x1FFFF, checked over the stock ROM, tunes _001-_019 and VQ_Patch v15, 2026-12-05): no stock code
# points into it (one CAL word at 0xDEEA holds the value 0x1FE00 - it is the OBD supported-PID bitmask, not a
# pointer). Inside the CAL write range, the CAL Sum16 and the integrity signature, so the checksums are recomputed
# after stamping. VQ_Patch never touches it (its checks guard that).
#   +0x00  4B  magic 'TNI1'
#   +0x04  1B  name length in bytes (1..250)
#   +0x05  1B  reserved (0)
#   +0x06      name: the file's name without '.bin', UTF-8, exactly as on disk (no time, no other text)
#   rest       0x00
# No time stamp on purpose: re-stamping a file with the same name gives the same bytes.
TUNEINFO_ADDR = 0x1FE00
TUNEINFO_LEN = 0x100
TUNEINFO_MAGIC = b"TNI1"
TUNEINFO_NAME_MAX = TUNEINFO_LEN - 6           # 250 bytes of UTF-8


class WriteRefused(ValueError):
    """VQ_Flasher must not write this file (the message says why; nothing was changed or sent)."""


def tuneinfo_read(buf):
    """Decode the TUNE_INFO block -> {'name': str}, or None when not stamped (erased / not a valid block)."""
    if TUNEINFO_ADDR + TUNEINFO_LEN > len(buf):
        return None
    blk = bytes(buf[TUNEINFO_ADDR:TUNEINFO_ADDR + TUNEINFO_LEN])
    n = blk[4]
    if blk[:4] != TUNEINFO_MAGIC or not 1 <= n <= TUNEINFO_NAME_MAX or blk[5] != 0 or any(blk[6 + n:]):
        return None
    try:
        return {"name": blk[6:6 + n].decode("utf-8")}
    except UnicodeDecodeError:
        return None


def tune_name_from_path(path):
    """The name that is stamped: the file name exactly as on disk, without a trailing '.bin' (any case)."""
    base = os.path.basename(path)
    return base[:-4] if base.lower().endswith(".bin") else base


def stamp_tuneinfo(buf, name):
    """Return a NEW bytearray with the TUNE_INFO block set to `name` (checksums NOT fixed - call
    patch_checksums afterwards). Refuses (WriteRefused) a name over TUNEINFO_NAME_MAX bytes of UTF-8 and a block
    that holds anything other than blank (0xFF) or an earlier stamp."""
    nm = name.encode("utf-8")
    if not 1 <= len(nm) <= TUNEINFO_NAME_MAX:
        raise WriteRefused("the file name '%s' is %d bytes as UTF-8; the tune-name block holds 1..%d (plain letters, "
                           "digits and punctuation are 1 byte each) - rename the file" % (name, len(nm), TUNEINFO_NAME_MAX))
    cur = bytes(buf[TUNEINFO_ADDR:TUNEINFO_ADDR + TUNEINFO_LEN])
    if cur != b"\xFF" * TUNEINFO_LEN and tuneinfo_read(buf) is None:
        raise WriteRefused("the tune-name block @0x%05X holds data that is neither blank (0xFF) nor a tune-name "
                           "stamp - refusing to overwrite it" % TUNEINFO_ADDR)
    blk = bytearray(TUNEINFO_LEN)
    blk[0:4] = TUNEINFO_MAGIC
    blk[4] = len(nm)
    blk[6:6 + len(nm)] = nm
    out = bytearray(buf)
    out[TUNEINFO_ADDR:TUNEINFO_ADDR + TUNEINFO_LEN] = blk
    return out


TUNE_ON_ECU = "Current tune"     # the stamp as read back from the ECU: what is on the car now
TUNE_IN_FILE = "Tune name"       # the stamp inside an image file


def format_tuneinfo(info, label=TUNE_IN_FILE):
    return "%s : %s" % (label, info["name"] if info else "(none)")


def is_read_only(path):
    return os.path.exists(path) and not os.access(path, os.W_OK)


def check_supported(data, supported):
    """The calibration gate for a write. Returns (ecu_id, row) when the image's ECU ID belongs to a row of the
    Supported Calibrations list; raises WriteRefused otherwise (also when the list is empty or missing)."""
    if not supported:
        raise WriteRefused("no Supported Calibrations list is loaded, so no image can be checked against it")
    ecu_id = image_ecu_id(data)
    if not ecu_id:
        raise WriteRefused("the file carries no readable Cal ID at 0x%04X (blank, or its two copies differ)"
                           % ECU_ID_ADDR)
    row = match_supported(ecu_id, supported)
    if row is None:
        raise WriteRefused("the file's Cal ID '%s' is not in the Supported Calibrations list (%s)"
                           % (ecu_id, ", ".join(r["cal_id"] for r in supported)))
    return ecu_id, row


def check_image(data, supported):
    """Every offline rule an image must pass before any write is considered: 1 MiB, a Cal ID in the Supported
    Calibrations list, the proven loader (chip ID SH705828N), and the checksum layout VQ_Flasher knows. Returns (ecu_id, row); raises WriteRefused."""
    if len(data) != ROM_SIZE:
        raise WriteRefused("the file is %d bytes, not 1 MiB" % len(data))
    ecu_id, row = check_supported(data, supported)
    chip = image_chip_id(data)
    if chip != LOADER_ID:
        raise WriteRefused("the image's loader is %s, not %s - the only one VQ_Flasher writes to"
                           % (chip or "unidentified (no chip ID found)", LOADER_ID))
    if not codetest_report(data)["ptrs_ok"]:
        raise WriteRefused("the image's checksum layout is not one VQ_Flasher knows (code self-test range "
                           "pointers 0x2255C/0x22560). Its Cal ID is listed, but its checksums cannot be made "
                           "right, so it cannot be written safely")
    return ecu_id, row


def prepare_write(path, supported, full=False, log=print):
    """Everything VQ_Flasher does to a .bin before it is written. Returns the exact bytes to send.
    Raises WriteRefused (nothing changed, nothing sent) when the file must not be written.

    `supported` is the Supported Calibrations list (load_supported_cals): the image's Cal ID must be in it.

    READ-ONLY file (a tune that was flashed before): NOTHING is edited. Every checksum must already be right AND
      the tune-name stamp must already equal this file's name; otherwise it is refused.
    WRITABLE file: the stamp is set to this file's name, every checksum is recomputed and re-checked, and the result
      is saved over the file (read back and compared) BEFORE anything is sent. The caller sets the file read-only
      after a successful write.
    Always refused: wrong size, a Cal ID that is not in the Supported Calibrations list, an unknown checksum layout
    (code self-test range pointers), and for a FULL write a bad APP_MAGIC."""
    data = open(path, "rb").read()
    ecu_id, row = check_image(data, supported)
    log("  Calibration : %s - in the Supported Calibrations list (%s)" % (ecu_id, row["cal_id"]))
    want = tune_name_from_path(path)
    log("  Checksums in the file:")
    for r in all_checksum_rows(data):
        log("    " + format_checksum_row(r, bad_mark="<<< BAD"))
    log("  %s : %s" % (TUNE_IN_FILE, want))
    if is_read_only(path):
        log("  The file is READ-ONLY (flashed before): it is written exactly as it is - nothing is edited.")
        fw = Firmware(data)
        ti = tuneinfo_read(data)
        problems = []
        if not fw.all_checksums_ok():
            problems.append("one or more checksums are wrong")
        if ti is None:
            problems.append("it carries no tune-name stamp")
        elif ti["name"] != want:
            problems.append("its tune-name stamp '%s' is not its file name '%s'" % (ti["name"], want))
        if full and not fw.app_magic_ok():
            problems.append("its APP_MAGIC is not valid (a full write would not boot)")
        if problems:
            raise WriteRefused("read-only file, and " + "; ".join(problems) + ". A read-only file is never edited. "
                               "If this file should be written, clear its read-only flag (file Properties) and write "
                               "it again: VQ_Flasher then stamps its name, recomputes the checksums and saves it.")
        log("  Read-only file verified: all six checksums OK and the stamp matches the file name.")
        return bytes(data)
    out = bytes(patch_checksums(stamp_tuneinfo(data, want)))
    fw = Firmware(out)
    ti = tuneinfo_read(out)
    if not fw.all_checksums_ok() or not ti or ti["name"] != want:
        raise WriteRefused("the stamped image failed its own re-check")
    if full and not fw.app_magic_ok():
        raise WriteRefused("APP_MAGIC @0x%05X is not valid - a full write of this image would not boot" % APP_MAGIC_ADDR)
    with open(path, "wb") as fh:
        fh.write(out)
    if open(path, "rb").read() != out:
        raise WriteRefused("saving the stamped image back to the file failed the read-back compare")
    changed = sum(1 for a, b in zip(data, out) if a != b)
    log("  Stamped the tune name into the file at 0x%05X; all six checksums recomputed and re-checked OK; saved over %s "
        "(%d bytes changed)" % (TUNEINFO_ADDR, path, changed))
    return out


# ----------------------------------------------------------------------------
# Program fingerprint: does a CAL-only write match the program (APP) already in the ECU? (2026-12-05)
# ----------------------------------------------------------------------------
# A CAL-only write leaves the ECU's program in place. If the image was built for a different program (e.g. a
# VQ_Patch v15 image onto a truck running v11), the loader's own verify still passes, but the whole-flash
# integrity signature (in CAL, computed over CAL + APP) no longer matches the APP in the ECU -> P0605 + limp at
# key-on. The fingerprint is three words the ECU stores and the image recomputes: the APP Sum16 @0x20000 (every
# APP byte), and the code self-test SUM/XOR @0x20404/0x20408 (the low code, task table included) - 80 bits.
APP_FP_READS = ((0x20000, 2), (CODETEST_SUM_ADDR, 8))


def app_fingerprint(buf):
    """(APP Sum16, code-test SUM, code-test XOR) as STORED in buf (for an ECU read) - see image_app_fingerprint."""
    return (read16(buf, 0x20000), _read32(buf, CODETEST_SUM_ADDR), _read32(buf, CODETEST_XOR_ADDR))


def image_app_fingerprint(data):
    """The fingerprint the ECU will hold after this image's checksums are made right (what a write sends)."""
    return app_fingerprint(patch_checksums(data))


def format_app_fingerprint(fp):
    return "APP Sum16 0x%04X, code-test SUM 0x%08X XOR 0x%08X" % fp


def set_read_only(path, log=print):
    """After a SUCCESSFUL write: the file that went to the ECU becomes read-only (Windows read-only attribute)."""
    try:
        import stat as _stat
        os.chmod(path, os.stat(path).st_mode & ~(_stat.S_IWRITE | _stat.S_IWGRP | _stat.S_IWOTH))
        log("  source image set to read-only: %s" % path)
    except Exception as e:
        log("  (could not set the source image read-only: %s)" % e)


# ----------------------------------------------------------------------------
# VQ_Patch header line for ECU Info: the 8-byte header at 0x13D02 only (no settings are read or decoded)
# ----------------------------------------------------------------------------
VQP_HDR_LEN = 8


def format_vq_header(buf):
    """'VQ_Patch  : signature 'VQP1', patch version N, settings layout L', or '(none)' when there is no header."""
    if VQP_HDR_ADDR + VQP_HDR_LEN > len(buf) or _read32(buf, VQP_HDR_ADDR) != VQP_MAGIC:
        return "VQ_Patch  : (none)"
    return ("VQ_Patch  : signature 'VQP1', patch version %d, settings layout %d"
            % (buf[VQP_HDR_ADDR + 5], buf[VQP_HDR_ADDR + 4]))


# ----------------------------------------------------------------------------
# Firmware image
# ----------------------------------------------------------------------------
class Firmware:
    """A 1 MiB ROM image plus the checks the loader itself performs."""

    def __init__(self, data, path=None):
        self.data = bytearray(data)
        self.path = path

    @classmethod
    def load(cls, path):
        with open(path, "rb") as f:
            data = f.read()
        return cls(data, path)

    @property
    def size(self):
        return len(self.data)

    def size_ok(self):
        return self.size == ROM_SIZE

    def app_magic(self):
        a = APP_MAGIC_ADDR
        if a + 4 > self.size:
            return None
        return (self.data[a] << 24) | (self.data[a + 1] << 16) | \
               (self.data[a + 2] << 8) | self.data[a + 3]

    def app_magic_ok(self):
        return self.app_magic() == APP_MAGIC

    def checksums(self):
        return checksum_report(self.data)

    def all_checksum_rows(self):
        """All checks (CAL/APP Sum16 + integrity XOR/SUM + code self-test SUM/XOR) in one list."""
        return all_checksum_rows(self.data)

    def codetest_ok(self):
        return codetest_report(self.data)["ok"]

    def checksums_ok(self):
        return all(r["ok"] for r in self.checksums())

    def integrity_report(self):
        return integrity_report(self.data)

    def vq_patch_info(self):
        """VQ_Patch metadata header (installed patch/tune version + enable flags)."""
        return vq_patch_info(self.data)

    def tuneinfo(self):
        """The stamped tune name block, or None."""
        return tuneinfo_read(self.data)

    def ecu_id(self):
        """The ECU ID at 0x8204 (e.g. '19BE2A00000'), or None when the image has no trustworthy one."""
        return image_ecu_id(self.data)

    def layout_known(self):
        """True when the image carries the checksum layout VQ_Flasher knows (see codetest_report)."""
        return self.size_ok() and codetest_report(self.data)["ptrs_ok"]

    def integrity_ok(self):
        r = integrity_report(self.data)
        return r["stored_xor"] == r["computed_xor"] and r["stored_sum"] == r["computed_sum"]

    def all_checksums_ok(self):
        """CAL + APP Sum16, the whole-flash integrity signature (0x97AC/0x97B4) AND the code
        self-test words (0x20404/0x20408)."""
        return self.checksums_ok() and self.integrity_ok() and self.codetest_ok()

    def with_fixed_checksums(self):
        """Return a copy with ALL checksums corrected (code self-test, integrity signature, Sum16s)."""
        return Firmware(patch_checksums(self.data), self.path)

    def summary(self):
        lines = []
        lines.append("file:   %s" % (self.path or "<in-memory>"))
        lines.append("size:   %d bytes (%s)" %
                     (self.size, "OK" if self.size_ok() else "EXPECTED 0x100000"))
        lines.append("cal id: %s" % (self.ecu_id() or "(none readable at 0x%04X)" % ECU_ID_ADDR))
        m = self.app_magic()
        lines.append("app:    magic @0x%05X = %s (%s)" %
                     (APP_MAGIC_ADDR,
                      ("0x%08X" % m) if m is not None else "n/a",
                      "valid" if self.app_magic_ok() else "INVALID"))
        for r in all_checksum_rows(self.data):
            w = r["bits"] // 4
            lines.append("cksum:  %-13s @0x%05X stored=0x%0*X computed=0x%0*X [%s]" %
                         (r["name"], r["addr"], w, r["stored"], w, r["computed"],
                          "OK" if r["ok"] else "MISMATCH"))
        ro = bool(self.path) and is_read_only(self.path)
        ti = self.tuneinfo()
        lines.append("checksums: %s" % ("all OK" if self.all_checksums_ok() else "one or more WRONG"))
        if not self.path:
            lines.append(format_tuneinfo(ti))
        else:
            want = tune_name_from_path(self.path)
            lines.append("%s : %s" % (TUNE_IN_FILE, want))
            if ro:
                ok = self.all_checksums_ok() and ti is not None and ti["name"] == want
                lines.append("write:  READ-ONLY file - written exactly as it is, only if every checksum is OK and the "
                             "stamp equals its name '%s': %s" % (want, "yes, OK to write" if ok else
                             "NO - it would be refused (clear the read-only flag to let VQ_Flasher stamp and fix it)"))
            else:
                lines.append("write:  writable file - VQ_Flasher stamps '%s', recomputes every checksum, saves it over "
                             "this file, writes it, then makes the file read-only" % want)
        lines.append(format_vq_patch_info(self.vq_patch_info()))
        return "\n".join(lines)


# ----------------------------------------------------------------------------
# SID 0x27 key - thin wrapper over the verified keygen
# ----------------------------------------------------------------------------
def key_from_seed(seed):
    """seed (int, 4 bytes) -> key (int). Uses the verified salt=0xFFFF scheme.

    Returns the single most-likely key. recover_counter usually yields exactly
    one candidate; if more than one, all are returned by key_candidates().
    """
    keys = sid27_keygen.key_from_seed(seed)
    if not keys:
        raise RuntimeError("no key candidate for seed 0x%08X" % seed)
    return keys[0]


def key_candidates(seed):
    return sid27_keygen.key_from_seed(seed)


def selftest():
    import struct  # noqa: F401
    # keygen self-test
    sid27_keygen._selftest()
    # checksum: synthesize a tiny buffer and confirm patch makes it verify
    buf = bytearray(ROM_SIZE)
    for i in range(0, ROM_SIZE):
        buf[i] = (i * 7 + 3) & 0xFF
    fixed = patch_checksums(buf)
    rep = checksum_report(fixed)
    assert all(r["ok"] for r in rep), "patch_checksums did not produce a valid image"
    # tune-name stamp round trip (on a copy whose TUNE_INFO block is blank, like every real image)
    data_buf = buf
    buf = bytearray(buf); buf[TUNEINFO_ADDR:TUNEINFO_ADDR + TUNEINFO_LEN] = bytes([0xFF]) * TUNEINFO_LEN
    st = stamp_tuneinfo(buf, tune_name_from_path(os.path.join("x", "19BE2A_019.bin")))
    assert tuneinfo_read(st) == {"name": "19BE2A_019"}
    assert st[:TUNEINFO_ADDR] == buf[:TUNEINFO_ADDR]
    assert st[TUNEINFO_ADDR + TUNEINFO_LEN:] == buf[TUNEINFO_ADDR + TUNEINFO_LEN:]
    assert stamp_tuneinfo(st, "19BE2A_019") == st                       # same name -> same bytes
    assert tuneinfo_read(bytearray([0xFF]) * ROM_SIZE) is None
    assert tuneinfo_read(stamp_tuneinfo(st, "My tune (v2) é"))["name"] == "My tune (v2) é"
    assert tuneinfo_read(stamp_tuneinfo(st, "x" * TUNEINFO_NAME_MAX))["name"] == "x" * TUNEINFO_NAME_MAX
    for bad in ("x" * (TUNEINFO_NAME_MAX + 1), ""):
        try:
            stamp_tuneinfo(st, bad); raise AssertionError("accepted name of %d bytes" % len(bad))
        except WriteRefused:
            pass
    assert tune_name_from_path(os.path.join("a", "Tune.BIN")) == "Tune"
    try:                                                    # anything else there is never overwritten
        stamp_tuneinfo(data_buf, "x"); raise AssertionError("stamped over data")
    except WriteRefused:
        pass
    _selftest_prepare_write(buf)
    # program fingerprint: blind to calibration edits (and the name stamp), sensitive to any program byte
    fp0 = image_app_fingerprint(buf)
    cal = bytearray(buf); cal[0x9000] ^= 1
    assert image_app_fingerprint(cal) == fp0 and image_app_fingerprint(stamp_tuneinfo(buf, "n")) == fp0
    for a in (0x30000, 0x21000, 0xF0000):                  # anywhere in the APP, incl. the self-tested code
        app = bytearray(buf); app[a] ^= 1
        assert image_app_fingerprint(app) != fp0, "APP change at 0x%X not seen" % a
    assert app_fingerprint(patch_checksums(buf)) == fp0
    print("ecu_profile self-test OK: keygen + Sum16 patch + tune-name stamp + write file rules + "
          "Supported Calibrations gate verified")


def _selftest_prepare_write(buf):
    """The write-file rules on a synthetic image in a temporary folder (no tune files needed)."""
    import tempfile, shutil, stat
    img = bytearray(buf)
    for a, v in CODETEST_PTRS:                          # make it look like the known ROM
        _write32(img, a, v)
    eid = b"SELFT1A0000"                                # an ECU ID, stored twice like a real image
    img[ECU_ID_ADDR:ECU_ID_ADDR + 2 * ECU_ID_LEN] = eid * 2
    img[LOADER_ID_ADDR:LOADER_ID_ADDR + 10] = LOADER_ID.encode() + b"\0"   # the loader's chip text
    img = bytes(patch_checksums(img))
    cals = [{"cal_id": "SELFT1A", "description": "", "notes": ""}]
    # the calibration list: ID read from the image, prefix match, and the refusals
    assert image_ecu_id(img) == "SELFT1A0000" and match_supported("selft1a0000", cals) is cals[0]
    assert match_supported("SELFT1B0000", cals) is None and match_supported(None, cals) is None
    assert check_supported(img, cals) == ("SELFT1A0000", cals[0])
    differ = bytearray(img); differ[ECU_ID_ADDR + ECU_ID_LEN] ^= 1          # the two copies disagree
    for bad_img, bad_cals in ((img, []), (img, None), (img, [{"cal_id": "OTHER1"}]), (bytes(differ), cals)):
        try:
            check_supported(bad_img, bad_cals); raise AssertionError("calibration gate let it through")
        except WriteRefused:
            pass
    d = tempfile.mkdtemp(prefix="vqflash_selftest_")
    quiet = lambda m: None
    def put(name, data, ro=False):
        p = os.path.join(d, name)
        with open(p, "wb") as f:
            f.write(data)
        if ro:
            os.chmod(p, stat.S_IREAD)
        return p
    def refused(p, full=False, supported=cals):
        before = open(p, "rb").read()
        try:
            prepare_write(p, supported, full=full, log=quiet)
            return False
        except WriteRefused:
            return open(p, "rb").read() == before         # refused AND untouched
    try:
        # the allow-list is built in: the CSV adds details only and can never widen or narrow it
        built = list(SUPPORTED_CAL_IDS)
        cp = os.path.join(d, SUPPORTED_CSV_NAME)
        with open(cp, "w", encoding="utf-8") as f:              # a plain list: header, comment, blank, dup, short
            f.write("# comment\nCal ID,Description,Notes\n 19be2a ,Test ECU,proven\n\n19BE2A,dup,\nX1,short,\n"
                    "SELFT1A,not built in,\n")
        rows, note = load_supported_cals(cp)
        assert [r["cal_id"] for r in rows] == built and note is None, (rows, note)
        assert rows[0]["description"] == "Test ECU" and rows[0]["notes"] == "proven"
        rows, note = load_supported_cals(os.path.join(d, "missing.csv"))
        assert [r["cal_id"] for r in rows] == built and "unavailable" in note   # no file: still the built-in list
        assert [r["cal_id"] for r in load_supported_cals(None)[0]] == built
        # the calibration-catalog layout: each row gives details for its latest ID and its older revisions
        with open(cp, "w", encoding="utf-8-sig") as f:
            f.write("VQ_Flasher Supported,record_type,model,model_year,latest_software_pn,latest_rom_id,"
                    "older_or_service_pns_that_flash_to_it,drive,trans,notes\n"
                    ",reference,,,,,,,,a note row\n"
                    "Yes,calibration,Xterra,2005,23710-EA20B,1EA20B,EA200; EA20A,2WD,AT,marked but not built in\n"
                    "Yes,calibration,Xterra+Frontier,2012,23710-9BE2C,19BE2C,9BE2A; 9BE2B,4WD,MT,family\n"
                    "Yes,reference,,,,,,,,a marked note row is still not a calibration\n")
        details, marked, err = catalog_details(cp)
        assert err is None and marked == {"1EA20B", "1EA200", "1EA20A", "19BE2C", "19BE2A", "19BE2B"}, marked
        assert details["19BE2A"]["description"] == "Xterra+Frontier 2012, 4WD, MT"
        rows, note = load_supported_cals(cp)
        assert [r["cal_id"] for r in rows] == built and "1EA20B" in note           # marking Yes widens nothing
        assert rows[0]["description"] == "Xterra+Frontier 2012, 4WD, MT" and rows[2]["notes"] == "family"
        assert match_supported("19BE2B00000", rows)["cal_id"] == "19BE2B" and match_supported("1EA20B000", rows) is None
        with open(cp, "w", encoding="utf-8") as f:
            f.write("VQ_Flasher Supported,record_type,latest_rom_id\n,calibration,1EA20B\n")
        rows, note = load_supported_cals(cp)
        assert [r["cal_id"] for r in rows] == built and "marks nothing" in note    # nothing marked: list unchanged
        # the loader's chip ID: an image without the proven loader is refused
        assert image_chip_id(img) == LOADER_ID and find_chip_id(b"..SH705928N\0") == "SH705928N"
        assert chip_read_problem("SH705828N") is None and chip_read_problem("SH705827N") is None
        assert chip_read_problem("SH705928N") and chip_read_problem(None)
        assert chip_note("SH705828N") == "" and chip_note("SH705827N")
        other = bytearray(img); other[LOADER_ID_ADDR + 5] = ord("9")             # SH705928N
        nochip = bytearray(img); nochip[LOADER_ID_ADDR:LOADER_ID_ADDR + 9] = b"\xff" * 9
        for bad in (other, nochip):
            try:
                check_image(bytes(bad), cals); raise AssertionError("loader check let it through")
            except WriteRefused:
                pass
        p = put("Tune A.bin", img)                          # writable: stamped, saved, checksums OK
        assert refused(p, supported=[{"cal_id": "OTHER1"}])  # Cal ID not in the list -> refused, untouched
        assert refused(p, supported=[])                      # no list -> refused, untouched
        out = prepare_write(p, cals, log=quiet)
        assert open(p, "rb").read() == out and tuneinfo_read(out) == {"name": "Tune A"}
        assert Firmware(out).all_checksums_ok()
        assert prepare_write(p, cals, log=quiet) == out      # same name again -> same bytes
        os.chmod(p, stat.S_IREAD)                           # read-only + right stamp + good sums -> as is
        m0 = os.stat(p).st_mtime_ns
        assert prepare_write(p, cals, log=quiet) == out and os.stat(p).st_mtime_ns == m0
        assert refused(put("Tune B.bin", out, ro=True))      # read-only, stamp is another name
        assert refused(put("Old.bin", img, ro=True))         # read-only, no stamp
        bad = bytearray(patch_checksums(stamp_tuneinfo(img, "Bad"))); bad[0x9000] ^= 1
        assert refused(put("Bad.bin", bytes(bad), ro=True))  # read-only, a checksum wrong
        occ = bytearray(img); occ[TUNEINFO_ADDR + 0x10] = 0x12
        assert refused(put("Occupied.bin", bytes(occ)))      # name block holds other data
        unk = bytearray(img); unk[CODETEST_PTRS[0][0] + 3] ^= 4
        assert refused(put("Unknown.bin", bytes(unk)))       # not the known ROM
        assert refused(put("Short.bin", img[:-2]))           # wrong size
        stale = bytearray(img); stale[0x9000] ^= 1
        p2 = put("Stale.bin", bytes(stale))                  # writable with a stale checksum: fixed
        assert Firmware(prepare_write(p2, cals, log=quiet)).all_checksums_ok()
    finally:
        for f in os.listdir(d):
            os.chmod(os.path.join(d, f), stat.S_IWRITE | stat.S_IREAD)
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    selftest()
