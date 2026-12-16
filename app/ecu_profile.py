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
import struct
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
APP_VERSION = "1.1.0"                            # shown in Settings, --help / --version, and every read and write log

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
# A read is sized by the chip (or Supported Calibrations); a write needs the Processor its CSV row gives.
LOADER_ID = "SH705828N"          # 19BE2A's loader text; the write gate is the Processor cell of Supported Calibrations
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


# ECU flash size. The chip text names the microcontroller, and the microcontroller sets the flash size. Sizes
# from the Renesas parts and flash-tool listings (SH705828N = SH7058 / 1 MB). Later Nissan ECUs use SH725xx
# chips whose loader text does not map cleanly to a size, so they are left out: their size counts as unknown.
CHIP_FLASH_SIZES = (("SH7054", 0x60000), ("SH7055", 0x80000), ("SH7058", 0x100000), ("SH7059", 0x180000))
SIZE_COL = "ecusize"                 # the 'ECU Size' column of the Supported Calibrations CSV, normalized


def chip_flash_size(chip):
    """The flash size in bytes that this chip text implies, or None when the chip is unknown or missing."""
    for family, size in CHIP_FLASH_SIZES:
        if chip and chip.startswith(family):
            return size
    return None


def format_size(n):
    """1048576 -> '1 MB', 1572864 -> '1.5 MB', 393216 -> '384 KB'."""
    if n is None:
        return "unknown"
    if n >= 0x100000:
        return "%g MB" % (n / 1048576.0)
    return "%d KB" % (n // 1024)


_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(MB|M|MIB|KB|K|KIB)\s*$", re.I)


def parse_size(text):
    """An 'ECU Size' cell -> (bytes, inferred, error). Blank, 'Unknown' or '?' -> (None, False, None): no size is
    claimed. '1 MB', '1.5MB', '1024 KB' are understood; '(INF)' marks an inferred value. Anything else -> error."""
    s = str(text or "").strip()
    inferred = "(inf)" in s.lower()
    s = re.sub(r"\(inf\)", "", s, flags=re.I).strip()
    if not s or s.lower() in ("unknown", "?", "-", "n/a"):
        return None, inferred, None
    m = _SIZE_RE.match(s)
    if not m:
        return None, inferred, "ECU Size '%s' is not understood (write it like 1 MB, 1.5 MB or 1024 KB)" % text
    n = float(m.group(1)) * (1048576 if m.group(2).upper().startswith("M") else 1024)
    if n != int(n) or n <= 0 or int(n) % 1024:
        return None, inferred, "ECU Size '%s' is not a whole number of KB" % text
    return int(n), inferred, None


def catalog_size_problem(cal_id, size_text, actual, actual_what):
    """One line when the catalog's ECU Size for cal_id disagrees with `actual` bytes (or cannot be read), else ''.
    actual_what says where `actual` came from (e.g. 'this ECU's chip SH705828N')."""
    n, _inf, err = parse_size(size_text)
    if err:
        return "Supported Calibrations, %s: %s" % (cal_id, err)
    if n is not None and actual is not None and n != actual:
        return ("Supported Calibrations says %s is a %s ECU, but %s says %s; one of them is wrong"
                % (cal_id, format_size(n), actual_what, format_size(actual)))
    return ""


PROCESSOR_COL = "processor"          # the 'Processor' column: the chip text (SH705828N) or its family (SH7058)
MAX_FLASH = 0x800000                 # the largest flash size a read will accept (8 MB), whatever a file says


def parse_processor(text):
    """A 'Processor' cell -> (chip text or family, upper-case, or None; inferred). Blank / Unknown -> None."""
    s = str(text or "").strip()
    inferred = "(inf)" in s.lower()
    s = re.sub(r"\(inf\)", "", s, flags=re.I).strip().upper()
    if not s or s in ("UNKNOWN", "?", "-", "N/A"):
        return None, inferred
    return s, inferred


def catalog_processor_problem(cal_id, proc_text, chip, chip_what):
    """One line when the catalog's Processor for cal_id does not fit the chip text `chip`, else ''. A cell fits
    when it is the chip text itself or its beginning (the family 'SH7058' fits 'SH705828N')."""
    proc, _inf = parse_processor(proc_text)
    if proc and chip and not chip.upper().startswith(proc):
        return ("Supported Calibrations gives processor %s for %s, but %s is %s; one of them is wrong"
                % (proc, cal_id, chip_what, chip))
    return ""


def catalog_row_for(ecu_id, details):
    """(cal_id, details row) for the longest Cal ID in `details` that an ECU ID starts with, or (None, {})."""
    eid = norm_cal_id(ecu_id)
    for cid in sorted(details or {}, key=len, reverse=True):
        if eid and eid.startswith(cid):
            return cid, details[cid]
    return None, {}


def flash_size_plan(chip, ecu_id, details):
    """How big this ECU's flash is, and how that is known -> (size or None, source, problem, notes).

    1. The chip text, when VQ_Flasher knows its family (CHIP_FLASH_SIZES): the ECU's own word, so it decides.
       A catalog ECU Size or Processor that disagrees becomes a note naming the cell to correct.
    2. Otherwise the catalog: the ECU Size of the row for this ECU's Cal ID, or of the rows whose Processor is
       exactly this chip text (they must all agree).
    3. Otherwise unknown: `problem` says why, and nothing is read.
    The caller still confirms the size on the ECU (it must answer at the last bytes) before a long read."""
    notes = []
    cid, row = catalog_row_for(ecu_id, details)
    cat_n = None
    if cid:
        cat_n, _inf, err = parse_size(row.get("size"))
        if err:
            notes.append("Supported Calibrations, %s: %s" % (cid, err))
        why = catalog_processor_problem(cid, row.get("processor"), chip, "this ECU's chip")
        if why:
            notes.append(why + "; correct the Processor cell")
    chip_n = chip_flash_size(chip)
    if chip_n:
        if cat_n and cat_n != chip_n:
            notes.append(catalog_size_problem(cid, row.get("size"), chip_n, "this ECU's chip %s" % chip)
                         + ". The chip decides; correct the ECU Size cell")
        return chip_n, "the chip %s" % chip, "", notes
    if cat_n:
        if cat_n > MAX_FLASH:
            return None, "", "Supported Calibrations gives %s for %s, more than any ECU this reads" % (
                format_size(cat_n), cid), notes
        return cat_n, "Supported Calibrations, %s" % cid, "", notes
    if chip:
        sizes = set()
        for d in (details or {}).values():
            if parse_processor(d.get("processor"))[0] == chip.upper():
                n = parse_size(d.get("size"))[0]
                if n:
                    sizes.add(n)
        if len(sizes) == 1 and min(sizes) <= MAX_FLASH:
            return min(sizes), "Supported Calibrations, processor %s" % chip, "", notes
        if len(sizes) > 1:
            return None, "", ("Supported Calibrations gives processor %s different sizes (%s), so the flash size is "
                              "not known" % (chip, ", ".join(format_size(n) for n in sorted(sizes)))), notes
    what = ("this ECU's chip is %s, whose flash size VQ_Flasher does not know" % chip if chip else
            "no chip ID was found in the ECU's loader")
    where = (" and Supported Calibrations gives no ECU Size for %s" % cid if cid else
             " and its Cal ID could not be matched to a row of Supported Calibrations")
    return None, "", (what + where + ". Fill in ECU Size (and Processor) on its row, then read again"), notes


def chip_read_problem(chip):
    """Why an ECU with this chip text cannot be sized from the chip alone (None when it can). The read itself
    uses flash_size_plan, which can also take the size from Supported Calibrations."""
    return flash_size_plan(chip, None, {})[2] or None


def chip_note(chip, row=None):
    """A one-line note when this ECU's chip is not the Processor its writable Supported Calibrations row gives
    (so it will not be written), else ''. No row: nothing to compare, no note."""
    want = parse_processor((row or {}).get("processor", ""))[0]
    if chip and want and chip != want:
        return ("loader %s is not %s, the processor Supported Calibrations gives %s: reading works, writes are "
                "refused" % (chip, want, row["cal_id"]))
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


# The write gates live in the Supported Calibrations CSV, one row per calibration family, so they are updated
# there as more is learned about each one, never in the program:
#   VQ_Flasher Supported = Yes   the row's Cal IDs may be written (latest_rom_id + every older revision);
#   ECU Size                     the size the image and the ECU's chip must both have;
#   Processor                    the full chip text the image's loader and the ECU's loader must both carry.
# A Yes row needs both cells filled in and confirmed (not '(INF)'), or none of its Cal IDs is written. Each
# revision is still its own Cal ID, so the ECU and the image must report the same one.
# What the program itself can do is fixed in code, not a gate: its write path (calrecover) handles 1 MB SH7058
# ECUs with the checksum layout it knows. A row asking for more is refused with that reason.
WRITE_ENGINE_SIZE = ROM_SIZE
WRITE_ENGINE_FAMILY = CHIP_FAMILY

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
    details: {cal_id: {'description', 'notes', 'size', 'processor'}} for every calibration it lists ('size' and
    'processor' are the raw 'ECU Size' and 'Processor' cells, '' when the file has no such column). In the catalog layout each row
    gives its latest_rom_id and every older revision in older_or_service_pns_that_flash_to_it.
    marked: the Cal IDs of the rows marked Yes in its 'VQ_Flasher Supported' column (None when it has no such
    column: a plain list, where every row listed counts as marked). 'row' in each detail is the row's own
    latest_rom_id, so notes can name the row a Cal ID came from."""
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
        ncol, zcol, pcol = col("notes", "note"), col(SIZE_COL), col(PROCESSOR_COL)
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
                details.setdefault(cid, {"description": desc, "notes": cell(r, ncol), "size": cell(r, zcol),
                                         "processor": cell(r, pcol), "row": norm_cal_id(cell(r, icol))})
                if cell(r, scol).lower() in _YES:
                    marked.add(cid)
    else:                                                     # a plain list: Cal ID, Description, Notes
        icol = col(*_CAL_ID_HEADERS)
        body = rows[1:] if icol is not None else rows
        icol = icol or 0
        dcol, ncol = col("description", "vehicle", "name"), col("notes", "note", "comment")
        zcol, pcol = col(SIZE_COL), col(PROCESSOR_COL)
        for r in body:
            cid = norm_cal_id(cell(r, icol))
            if len(cid) >= 4:
                details.setdefault(cid, {"description": cell(r, dcol), "notes": cell(r, ncol), "size": cell(r, zcol),
                                         "processor": cell(r, pcol), "row": cid})
    if not details:
        return {}, marked, "the file lists no calibrations: %s" % path
    return details, marked, None


def catalog_layouts(path):
    """The checksum layout rows of a Supported Calibrations CSV -> [make_layout record]. A layout row has
    record_type 'checksum layout', the Cal IDs it is for in latest_rom_id (';' between several), its checks in the
    Checksum Layout column, and Yes in VQ_Flasher Supported once it is proven (a write may then use it)."""
    import csv as _csv
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            rows = list(_csv.reader([ln for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]))
    except Exception:
        return []
    if not rows:
        return []
    hdr = [_hdr_key(h) for h in rows[0]]
    col = lambda *names: next((i for i, h in enumerate(hdr) if h in names), None)
    cell = lambda r, i: (r[i].strip() if i is not None and len(r) > i else "")
    tcol, lcol = col("recordtype"), col(LAYOUT_COL)
    if tcol is None or lcol is None:
        return []
    icol, scol = col("latestromid", "romid", "calid", "calibrationid"), col(_SUPPORTED_COL)
    out = []
    for r in rows[1:]:
        if cell(r, tcol).lower() != LAYOUT_RECORD:
            continue
        ids = _layout_ids(cell(r, icol))
        out.append(make_layout(cell(r, lcol), ids, cell(r, scol).lower() in _YES, name="/".join(ids) or None,
                               source=cell(r, col("source")), notes=cell(r, col("notes", "note"))))
    return out


def load_supported_cals(path=None):
    """The calibrations VQ_Flasher may write, all from the Supported Calibrations CSV -> (rows, note).
    rows: one {'cal_id', 'description', 'notes', 'size', 'processor', 'layout'} per Cal ID of a row marked Yes whose
    ECU Size and Processor pass write_row_problem and that a proven checksum layout row lists. note is None, or one
    line: the file could not be read (then nothing is written), no row is marked Yes, or a Yes row is held back and
    why. Its checksum layouts also become the ones every checksum check uses (set_checksum_layouts)."""
    layouts = catalog_layouts(path)
    set_checksum_layouts(layouts)
    if not path:
        return [], "no Supported Calibrations file is set, so nothing can be written"
    details, marked, err = catalog_details(path)
    if err:
        return [], "%s, so nothing can be written" % err
    ids = sorted(marked) if marked is not None else sorted(details)
    if not ids:
        return [], "no row is marked Yes in the VQ_Flasher Supported column, so nothing can be written"
    rows, held = [], {}
    for cid in ids:
        d = details[cid]
        r = {"cal_id": cid, "description": d.get("description", ""), "notes": d.get("notes", ""),
             "size": d.get("size", ""), "processor": d.get("processor", "")}
        why = write_row_problem(r)
        if not why:
            mine = [l for l in layouts if cid in l["cal_ids"]]
            good = [l for l in mine if l["proven"] and not l["error"]]
            if good:
                r["layout"] = good[0]
            elif any(l["error"] for l in mine):
                why = "its checksum layout row is wrong (%s)" % next(l["error"] for l in mine if l["error"])
            elif mine:
                why = "its checksum layout row (%s) is not marked Yes" % mine[0]["name"]
            else:
                why = NO_LAYOUT_WHY
        if why:
            held.setdefault((d.get("row") or cid, why), []).append(cid)
        else:
            rows.append(r)
    notes = ["row %s (%s) is marked Yes but is not written: %s" % (row, ", ".join(cids), why)
             for (row, why), cids in sorted(held.items())]
    notes += ["checksum layout row %s is wrong: %s" % (l["name"], l["error"]) for l in layouts if l["error"]]
    return rows, ("; ".join(notes) or None)


def write_row_problem(row):
    """'' when a Supported Calibrations row may be written, else why not. Its ECU Size and Processor are the write
    gates, so both must be given and confirmed: blank, Unknown or '(INF)' is not enough. The Processor must be the
    full chip text (SH705828N), not just the family. They must also be within what the program's write path can do
    (WRITE_ENGINE_SIZE, WRITE_ENGINE_FAMILY): that limit is in code because the write path itself is."""
    n, inf, err = parse_size(row.get("size", ""))
    if err:
        return err
    if n is None:
        return "its ECU Size is not filled in"
    if inf:
        return "its ECU Size is inferred (INF); a write needs a confirmed size"
    proc, pinf = parse_processor(row.get("processor", ""))
    if not proc:
        return "its Processor is not filled in"
    if pinf:
        return "its Processor is inferred (INF); a write needs the confirmed chip text"
    if not _CHIP_RE.fullmatch(proc.encode("ascii", "replace")) or len(proc) <= len(WRITE_ENGINE_FAMILY):
        return "its Processor '%s' is not a full chip text like SH705828N" % proc
    if n != WRITE_ENGINE_SIZE or not proc.startswith(WRITE_ENGINE_FAMILY):
        return ("it says %s / %s, and VQ_Flasher's write path handles %s %s ECUs only (that needs a program "
                "change, not a CSV change)" % (format_size(n), proc, format_size(WRITE_ENGINE_SIZE),
                                               WRITE_ENGINE_FAMILY))
    return ""


def row_write_size(row):
    """The image / ECU size a valid writable row requires, in bytes."""
    return parse_size(row.get("size", ""))[0]


def row_write_chip(row):
    """The chip text a valid writable row requires (the image's loader and the ECU's)."""
    return parse_processor(row.get("processor", ""))[0]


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
# Checksum layouts - read from Supported Calibrations (2026-12-15)
# ----------------------------------------------------------------------------
# Every ECU program keeps its checksums in its own places, so WHERE they are is data, in the Supported Calibrations
# CSV: one 'checksum layout' row per program, whose Checksum Layout cell lists its checks. HOW each is computed (the
# formulas) is code, below. A layout cell is clauses separated by ';' (numbers are hex, '0x' optional):
#   match 2255C=0002040C 22560=000224B0         32-bit words this program holds (its fingerprint), optional
#   CAL Sum16: sum16 at 8200 over 8202-1FFFF    one check: an optional 'Name:', the formula, where the ECU keeps
#                                                the expected value, the range it covers, optional 'skip A B ...'
# Formulas: sum16 = sum of 16-bit big-endian words mod 2^16; sum32 / xor32 = sum (mod 2^32) / XOR of 32-bit
# big-endian words. A range 'A-B' covers the words starting at A, A+2 (or A+4), ... while the start is <= B, so B
# may be the last byte or the last word. Either end may be '[C]': the address held in the 32-bit cell C of the
# image, read the way the ECU reads it (the code self-test's range pointers). A check never covers its own stored
# word. When the checks are recomputed, a check whose stored word lies inside another check's range goes first.
#   loader entry=2614 sum16=B5A4 over 0-7FFF    optional: this program's recovery loader, for the Loader check -
#                                                its start address (the word at 0x0) and the Sum16 of the loader
#                                                block ('over' may be left out: 0-7FFF). Never written to a file.
#
# Proven layouts (also in the CSV; kept here only as history):
#   19BE2A - CAL Sum16 @0x8200, APP Sum16 @0x20000; whole-flash XOR/SUM @0x97AC/0x97B4 over 0x8200-0xFFFFF
#     (marched by 0x215B8, checked by 0x216CA: P0605 on a mismatch, verified on the stock read 2026-11-26); code
#     self-test SUM/XOR @0x20404/0x20408 over [0x2255C]-[0x22560] = 0x2040C-0x224B0 (driver 0x217E0; found on the
#     car 2026-12-03 when a stale pair set P0605).
#   19CJ3A - the same checks with the whole-flash pair at 0x96D8/0x96E0 (the march's constants at 0x21500 hold
#     0x96D8, 0x96E0, 0x8200, as 19BE2A's at 0x217A8 hold 0x97AC, 0x97B4, 0x8200) and the code self-test pointers
#     at 0x156D4/0x156D8 = 0x2040C-0x221A4. Found by search on a 19CJ3A read 2026-12-15.
CHECK_KINDS = {"sum16": 2, "sum32": 4, "xor32": 4}     # formula -> word width in bytes
LAYOUT_COL = "checksumlayout"                         # the 'Checksum Layout' column, normalized
LAYOUT_RECORD = "checksum layout"                     # record_type of a layout row
NO_LAYOUT_WHY = "no checksum layout row lists it"     # why a Yes Cal ID waits (the window shows that as information)


class LayoutError(ValueError):
    """A Checksum Layout cell that cannot be used, or a layout that does not fit an image."""


def read16(buf, addr):
    return (buf[addr] << 8) | buf[addr + 1]


def _read32(buf, addr):
    return (buf[addr] << 24) | (buf[addr + 1] << 16) | (buf[addr + 2] << 8) | buf[addr + 3]


def _write32(out, addr, v):
    out[addr] = (v >> 24) & 0xFF
    out[addr + 1] = (v >> 16) & 0xFF
    out[addr + 2] = (v >> 8) & 0xFF
    out[addr + 3] = v & 0xFF


def sum16_words(buf, start, end_inclusive):
    """Sum of big-endian 16-bit words over [start, end_inclusive], mod 2^16."""
    n = (end_inclusive - start) // 2 + 1
    return sum(struct.unpack_from(">%dH" % n, buf, start)) & 0xFFFF


def _hexnum(tok, what):
    t = tok.strip()
    if t.lower().startswith("0x"):
        t = t[2:]
    if not t or any(c not in "0123456789abcdefABCDEF" for c in t):
        raise LayoutError("%s '%s' is not a hex number" % (what, tok.strip()))
    return int(t, 16)


def _range_end(tok, what):
    t = tok.strip()
    if t.startswith("[") and t.endswith("]"):
        return ("ptr", _hexnum(t[1:-1], what + " pointer cell"))
    return _hexnum(t, what)


def _fmt_end(e):
    return "[%X]" % e[1] if isinstance(e, tuple) else "%X" % e


def parse_layout(spec):
    """A Checksum Layout cell -> {'match': [(addr, value)], 'checks': [check]}; each check is {'name', 'kind', 'at',
    'lo', 'hi', 'skip'} ('lo'/'hi' an address, or ('ptr', cell)). Raises LayoutError naming what is wrong."""
    match, checks, loader = [], [], None
    for raw in str(spec or "").split(";"):
        clause = raw.strip()
        if not clause:
            continue
        toks = clause.split()
        if toks[0].lower() == "loader":
            if loader is not None:
                raise LayoutError("it has two 'loader' clauses")
            loader = _parse_loader(toks[1:], clause)
            continue
        if toks[0].lower() == "match":
            if len(toks) < 2:
                raise LayoutError("'match' lists no words")
            for t in toks[1:]:
                if "=" not in t:
                    raise LayoutError("match word '%s' is not ADDRESS=VALUE" % t)
                a, v = t.split("=", 1)
                a, v = _hexnum(a, "match address"), _hexnum(v, "match value")
                if a % 4 or v > 0xFFFFFFFF:
                    raise LayoutError("match word '%s' must be a 32-bit value at a 4-byte aligned address" % t)
                match.append((a, v))
            continue
        name = None
        if ":" in clause:
            name, clause = [s.strip() for s in clause.split(":", 1)]
            toks = clause.split()
        if len(toks) < 5 or toks[1].lower() != "at" or toks[3].lower() != "over" or "-" not in toks[4]:
            raise LayoutError("'%s' is not 'FORMULA at ADDRESS over START-END'" % raw.strip())
        kind = toks[0].lower()
        if kind not in CHECK_KINDS:
            raise LayoutError("'%s' is not a formula VQ_Flasher has (%s)" % (toks[0], ", ".join(CHECK_KINDS)))
        w = CHECK_KINDS[kind]
        at = _hexnum(toks[2], "stored-at address")
        lo_t, hi_t = toks[4].split("-", 1)
        lo, hi = _range_end(lo_t, "range start"), _range_end(hi_t, "range end")
        rest, skip = toks[5:], []
        if rest:
            if rest[0].lower() != "skip" or len(rest) < 2:
                raise LayoutError("in '%s', only 'skip ADDRESS ...' may follow the range" % raw.strip())
            skip = [_hexnum(t, "skip address") for t in rest[1:]]
        if at % w or any(s % w for s in skip) or (not isinstance(lo, tuple) and lo % w):
            raise LayoutError("in '%s', addresses must be %d-byte aligned" % (raw.strip(), w))
        checks.append({"name": name or "%s @%X" % (kind, at), "kind": kind, "at": at, "lo": lo, "hi": hi,
                       "skip": skip})
    if not checks:
        raise LayoutError("it lists no checks")
    spans = sorted((c["at"], c["at"] + CHECK_KINDS[c["kind"]], c["name"]) for c in checks)
    for (a0, e0, n0), (a1, _e1, n1) in zip(spans, spans[1:]):
        if a1 < e0:
            raise LayoutError("'%s' and '%s' are stored in the same place" % (n0, n1))
    if len({c["name"] for c in checks}) != len(checks):
        raise LayoutError("two checks have the same name")
    for c in checks:                                    # a stored word must never move a pointer-given range
        for o in checks:
            for e in (o["lo"], o["hi"]):
                if isinstance(e, tuple) and c["at"] < e[1] + 4 and e[1] < c["at"] + CHECK_KINDS[c["kind"]]:
                    raise LayoutError("'%s' is stored in the pointer cell %X of '%s'" % (c["name"], e[1], o["name"]))
    return {"match": match, "checks": checks, "loader": loader}


LOADER_RANGE = (0x0, 0x7FFF)          # the loader block when a 'loader' clause gives no 'over'


def _parse_loader(toks, clause):
    """'entry=2614 sum16=B5A4 [over 0-7FFF]' -> {'entry', 'sum16', 'lo', 'hi'}."""
    out = {"entry": None, "sum16": None, "lo": LOADER_RANGE[0], "hi": LOADER_RANGE[1]}
    i = 0
    while i < len(toks):
        t = toks[i]
        if t.lower() == "over" and i + 1 < len(toks) and "-" in toks[i + 1]:
            lo, hi = toks[i + 1].split("-", 1)
            out["lo"], out["hi"] = _hexnum(lo, "loader range start"), _hexnum(hi, "loader range end")
            i += 2
            continue
        if "=" not in t or t.split("=", 1)[0].lower() not in ("entry", "sum16"):
            raise LayoutError("'%s' is not 'loader entry=ADDRESS sum16=VALUE [over START-END]'" % clause)
        k, v = t.split("=", 1)
        out[k.lower()] = _hexnum(v, "loader " + k.lower())
        i += 1
    if out["entry"] is None or out["sum16"] is None:
        raise LayoutError("'%s' needs both entry= and sum16=" % clause)
    if out["sum16"] > 0xFFFF or out["entry"] > 0xFFFFFFFF or out["lo"] % 2 or out["hi"] < out["lo"]:
        raise LayoutError("'%s': sum16 is a 16-bit value, entry a 32-bit address, and the range must start on an "
                          "even address" % clause)
    return out


def format_layout(layout):
    """A parsed layout back to its cell text (the form the finder prints)."""
    out = []
    if layout["match"]:
        out.append("match " + " ".join("%X=%08X" % mv for mv in layout["match"]))
    ld = layout.get("loader")
    if ld:
        out.append("loader entry=%X sum16=%04X over %X-%X" % (ld["entry"], ld["sum16"], ld["lo"], ld["hi"]))
    for c in layout["checks"]:
        out.append("%s: %s at %X over %s-%s%s" % (c["name"], c["kind"], c["at"], _fmt_end(c["lo"]), _fmt_end(c["hi"]),
                                                  (" skip " + " ".join("%X" % s for s in c["skip"])) if c["skip"] else ""))
    return "; ".join(out)


def check_span(chk, data):
    """(lo, hi) of a check on this image, its pointer ends read from the image. Raises LayoutError when they do
    not make a range inside it."""
    w = CHECK_KINDS[chk["kind"]]
    ends = []
    for e in (chk["lo"], chk["hi"]):
        if isinstance(e, tuple):
            if e[1] + 4 > len(data):
                raise LayoutError("'%s' reads its range from 0x%X, outside this %s image" %
                                  (chk["name"], e[1], format_size(len(data))))
            e = _read32(data, e[1])
        ends.append(e)
    lo, hi = ends
    if lo % w or lo > hi or hi >= len(data) or chk["at"] + w > len(data):
        raise LayoutError("'%s' covers 0x%X-0x%X and is stored at 0x%X, which does not fit this %s image" %
                          (chk["name"], lo, hi, chk["at"], format_size(len(data))))
    return lo, hi


def check_value(chk, data, span=None):
    """What a check computes over this image."""
    lo, hi = span or check_span(chk, data)
    w = CHECK_KINDS[chk["kind"]]
    n = (hi - lo) // w + 1
    vals = struct.unpack_from(">%d%s" % (n, "H" if w == 2 else "I"), data, lo)
    idx = {(a - lo) // w for a in set(chk["skip"]) | {chk["at"]} if lo <= a <= hi and (a - lo) % w == 0}
    if chk["kind"] == "xor32":
        x = 0
        for v in vals:
            x ^= v
        for i in idx:
            x ^= vals[i]
        return x
    return (sum(vals) - sum(vals[i] for i in idx)) & (0xFFFF if w == 2 else 0xFFFFFFFF)


def check_stored(chk, data):
    return read16(data, chk["at"]) if CHECK_KINDS[chk["kind"]] == 2 else _read32(data, chk["at"])


def _store(out, chk, v):
    if CHECK_KINDS[chk["kind"]] == 2:
        out[chk["at"]], out[chk["at"] + 1] = (v >> 8) & 0xFF, v & 0xFF
    else:
        _write32(out, chk["at"], v)


def _covers(chk, span, other):
    """True when the stored word of `other` lies in a word `chk` sums (so `other` must be written first)."""
    lo, hi = span
    w, ow = CHECK_KINDS[chk["kind"]], CHECK_KINDS[other["kind"]]
    end = lo + ((hi - lo) // w) * w + w                    # one past the last covered byte
    a0, a1 = max(other["at"], lo), min(other["at"] + ow, end)
    skip = set(chk["skip"]) | {chk["at"]}
    return any(a not in skip for a in range(lo + ((a0 - lo) // w) * w, a1, w)) if a0 < a1 else False


def patch_order(layout, data):
    """The checks in the order they must be recomputed for this image. Raises LayoutError on a circle."""
    checks = layout["checks"]
    spans = [check_span(c, data) for c in checks]
    before = {i: {j for j in range(len(checks)) if j != i and _covers(checks[i], spans[i], checks[j])}
              for i in range(len(checks))}                 # i covers j's stored word -> j first
    order, done = [], set()
    while len(order) < len(checks):
        ready = [i for i in range(len(checks)) if i not in done and before[i] <= done]
        if not ready:
            raise LayoutError("its checks cover each other's stored words in a circle (%s), so they cannot all be "
                              "made right" % ", ".join(checks[i]["name"] for i in range(len(checks)) if i not in done))
        order.append(ready[0]); done.add(ready[0])
    return [checks[i] for i in order]


def layout_problem(layout, data):
    """'' when a layout applies to this image: its fingerprint words are there and every range fits; else why not."""
    if layout.get("error"):
        return "its Checksum Layout cell is wrong: %s" % layout["error"]
    for a, v in layout["match"]:
        if a + 4 > len(data) or _read32(data, a) != v:
            return ("the image does not hold %08X at 0x%X (the layout's fingerprint), so it is another program"
                    % (v, a))
    try:
        patch_order(layout, data)
    except LayoutError as e:
        return str(e)
    return ""


# The checksum layouts of the Supported Calibrations file last read (load_supported_cals sets them): every check of
# an image below uses them unless a layout is given.
_LAYOUTS = []


def set_checksum_layouts(layouts):
    _LAYOUTS[:] = list(layouts or [])


def checksum_layouts():
    return list(_LAYOUTS)


def _layout_ids(cell):
    out = []
    for tok in str(cell or "").replace(",", ";").replace("/", ";").split(";"):
        t = norm_cal_id(tok)
        if t.startswith("23710-"):
            t = t[6:]
        if len(t) == 5 and t.isalnum():
            t = "1" + t
        if len(t) >= 4:
            out.append(t)
    return out


def make_layout(spec, cal_ids=(), proven=False, name=None, source="", notes=""):
    """A layout record from its cell text: {'name', 'cal_ids', 'proven', 'spec', 'match', 'checks', 'error', ...}.
    A cell that cannot be parsed gives a record whose 'error' says why (it then applies to nothing)."""
    ids = [norm_cal_id(c) for c in cal_ids if norm_cal_id(c)]
    rec = {"name": name or (ids[0] if ids else "unnamed"), "cal_ids": ids, "proven": bool(proven), "spec": spec,
           "match": [], "checks": [], "loader": None, "error": None, "source": source, "notes": notes}
    try:
        rec.update(parse_layout(spec))
    except LayoutError as e:
        rec["error"] = str(e)
    return rec


def layout_for(data, layouts=None):
    """The checksum layout that applies to an image -> (layout, how, note). how is 'Cal ID' (a layout row lists
    the image's Cal ID) or 'fingerprint' (no row lists it, but exactly one layout's match words are in it). layout
    is None when none applies, and note says why."""
    layouts = _LAYOUTS if layouts is None else layouts
    eid = norm_cal_id(image_ecu_id(data))
    listed = [l for l in layouts if eid and any(eid.startswith(c) for c in l["cal_ids"])]
    for l in listed:
        if not layout_problem(l, data):
            return l, "Cal ID", ""
    if listed:
        return None, None, "the %s checksum layout lists this Cal ID, but %s" % (
            listed[0]["name"], layout_problem(listed[0], data))
    fits = [l for l in layouts if l["match"] and not layout_problem(l, data)]
    if len(fits) > 1:                                      # prefer the one this image passes
        fits = [l for l in fits if all(r["ok"] for r in all_checksum_rows(data, l))] or fits
    if len(fits) == 1:
        return fits[0], "fingerprint", ""
    if len(fits) > 1:
        return None, None, "%d checksum layouts match this image (%s)" % (len(fits), ", ".join(l["name"] for l in fits))
    if not layouts:
        return None, None, "Supported Calibrations lists no checksum layout"
    return None, None, "no checksum layout in Supported Calibrations lists %s or matches this image" % (
        eid or "this image's Cal ID")


def loader_reference(ecu_id, read4, layouts=None):
    """The loader values for the Loader check: the layout of the ECU's own program -> (layout, how, note).
    By the ECU's Cal ID (a layout row that lists it, whose match words the ECU holds), else by fingerprint (the one
    layout with loader values whose match words the ECU holds). read4(addr) reads 4 bytes from the ECU, or None.
    layout is None when no layout gives loader values for this ECU, and note says why."""
    layouts = [l for l in (_LAYOUTS if layouts is None else layouts) if not l["error"]]
    eid = norm_cal_id(ecu_id)

    def fits(l):
        for a, v in l["match"]:
            d = read4(a)
            if not d or len(d) < 4 or int.from_bytes(bytes(d[:4]), "big") != v:
                return False
        return True
    listed = [l for l in layouts if eid and any(eid.startswith(c) for c in l["cal_ids"])]
    for l in listed:
        if l.get("loader") and fits(l):
            return l, "Cal ID", ""
    if listed and not any(l.get("loader") for l in listed):
        return None, None, "the %s checksum layout row has no loader values" % listed[0]["name"]
    if listed:
        return None, None, ("the %s checksum layout row lists this Cal ID, but the ECU does not hold its match words"
                            % listed[0]["name"])
    fit = [l for l in layouts if l.get("loader") and l["match"] and fits(l)]
    if len(fit) == 1:
        return fit[0], "fingerprint", ""
    if len(fit) > 1:
        return None, None, "%d checksum layouts fit this ECU (%s)" % (len(fit), ", ".join(l["name"] for l in fit))
    return None, None, "no checksum layout row with loader values lists %s or fits this ECU" % (eid or "this ECU")


def all_checksum_rows(buf, layout=None):
    """Every check of the image's checksum layout (layout_for, unless one is given) -> [{'name', 'addr', 'stored',
    'computed', 'bits', 'ok'}]. Empty when no layout applies: then nothing about the checksums is known.
    One source of truth for every place that displays or gates on checksums."""
    if layout is None:
        layout = layout_for(buf)[0]
        if layout is None:
            return []
    rows = []
    for c in layout["checks"]:
        try:
            span = check_span(c, buf)
            comp = check_value(c, buf, span)
        except LayoutError:
            comp = None
        st = check_stored(c, buf) if c["at"] + CHECK_KINDS[c["kind"]] <= len(buf) else None
        rows.append({"name": c["name"], "addr": c["at"], "stored": st, "computed": comp,
                     "bits": 8 * CHECK_KINDS[c["kind"]], "ok": comp is not None and st == comp})
    return rows


def checksums_ok(buf, layout=None):
    """True when a layout applies (or is given) and every one of its checks is right."""
    rows = all_checksum_rows(buf, layout)
    return bool(rows) and all(r["ok"] for r in rows)


def format_checksum_row(r, bad_mark="<<< BAD", ok_mark="OK"):
    """Render one all_checksum_rows() entry, width-correct for 16- or 32-bit."""
    w = r["bits"] // 4
    fmt = lambda v: ("0x%0*X" % (w, v)) if v is not None else "n/a".ljust(w + 2)
    return ("%-13s @0x%05X : stored %s  computed %s  %s" %
            (r["name"], r["addr"], fmt(r["stored"]), fmt(r["computed"]), ok_mark if r["ok"] else bad_mark))


def patch_checksums(buf, layout=None):
    """Return a NEW bytearray with every check of the image's checksum layout recomputed and stored, in
    patch_order (a check whose stored word another check covers goes first). The input is not modified. Raises
    WriteRefused when no layout applies: checksums are never written to places that are not known."""
    if layout is None:
        layout, _how, note = layout_for(buf)
        if layout is None:
            raise WriteRefused("its checksums cannot be made right: %s" % note)
    why = layout_problem(layout, buf)
    if why:
        raise WriteRefused("its checksums cannot be made right with the %s layout: %s" % (layout["name"], why))
    out = bytearray(buf)
    for c in patch_order(layout, out):
        _store(out, c, check_value(c, out))
    if not checksums_ok(out, layout):
        raise WriteRefused("the checksums of the %s layout did not all come out right" % layout["name"])
    return out


def find_checksum_layout(data):
    """Search an image for checks of the kinds VQ_Flasher knows -> (layout or None, lines). Every check found is
    valid on this image by construction, which only proves the formula, not that the ECU checks nothing else:
    a person must confirm each in the program (the routine that reads each stored word) before a write uses it.
    Kinds searched: a Sum16 word at the start of a block covering the rest of it; a whole-flash XOR/SUM pair; and a
    code self-test SUM/XOR pair kept just before the range it covers, the range read from two pointer cells."""
    size = len(data) - len(data) % 4
    lines, clauses = [], []
    bounds = [b for b in (0x8000, 0x8200, 0x10000, 0x20000, 0x40000, 0x80000, 0x100000, 0x140000, 0x180000)
              if b < size]
    sums = []
    for s in bounds:
        for e in sorted(set([b - 1 for b in bounds if b > s + 2] + [size - 1])):
            if sum16_words(data, s + 2, e) == read16(data, s):
                sums.append((s, e)); break
    for k, (s, e) in enumerate(sums):
        nm = ("CAL Sum16", "APP Sum16")[k] if len(sums) == 2 else "Sum16 %d" % (k + 1)
        clauses.append("%s: sum16 at %X over %X-%X" % (nm, s, s + 2, e))
        lines.append("found %s: stored at 0x%X, covers 0x%X-0x%X" % (nm, s, s + 2, e))
    if not sums:
        lines.append("no Sum16 block word found")
    # whole-flash XOR (at a) + SUM (at b) over [r0, size), skipping the Sum16 words and each other
    r0 = sums[0][0] if sums else 0x8200
    n = (size - r0) // 4
    words = struct.unpack_from(">%dI" % n, data, r0)
    sk = {(s - r0) // 4 for s, _e in sums if s >= r0 and (s - r0) % 4 == 0}
    tx, ts = 0, 0
    for i, v in enumerate(words):
        if i not in sk:
            tx ^= v; ts += v
    ts &= 0xFFFFFFFF
    where = {}
    for i, v in enumerate(words):
        if i not in sk:
            where.setdefault(v, []).append(i)
    pair = None
    for ib in where.get(tx, []):
        for ia in where.get((ts - 2 * words[ib]) & 0xFFFFFFFF, []):
            if ia != ib:
                pair = (r0 + 4 * ia, r0 + 4 * ib); break
        if pair:
            break
    if pair:
        xa, sa = pair
        sk_txt = " ".join("%X" % s for s, _e in sums if s >= r0)
        clauses.append("Integrity XOR: xor32 at %X over %X-%X skip %s%X" % (xa, r0, size - 1, sk_txt + " " if sk_txt else "", sa))
        clauses.append("Integrity SUM: sum32 at %X over %X-%X skip %s%X" % (sa, r0, size - 1, sk_txt + " " if sk_txt else "", xa))
        lines.append("found a whole-flash XOR/SUM pair: XOR at 0x%X, SUM at 0x%X, over 0x%X-0x%X" % (xa, sa, r0, size - 1))
    else:
        lines.append("no whole-flash XOR/SUM pair found")
    # code self-test: two consecutive cells holding lo < hi, with SUM/XOR of [lo, hi] stored at lo-8 / lo-4
    allw = struct.unpack_from(">%dI" % (size // 4), data, 0)
    px, ps = [0], [0]
    for v in allw:
        px.append(px[-1] ^ v); ps.append(ps[-1] + v)
    found = None
    for c in range(0, size // 4 - 1):
        lo, hi = allw[c], allw[c + 1]
        if lo % 4 or hi % 4 or not (8 <= lo < hi < size) or hi - lo > 0x40000:
            continue
        i, j = lo // 4, hi // 4 + 1
        if ((ps[j] - ps[i]) & 0xFFFFFFFF) == allw[i - 2] and (px[j] ^ px[i]) == allw[i - 1]:
            found = (4 * c, 4 * c + 4, lo, hi); break
    if found:
        c0, c1, lo, hi = found
        clauses.insert(0, "match %X=%08X %X=%08X" % (c0, lo, c1, hi))
        clauses.append("CodeTest SUM: sum32 at %X over [%X]-[%X]" % (lo - 8, c0, c1))
        clauses.append("CodeTest XOR: xor32 at %X over [%X]-[%X]" % (lo - 4, c0, c1))
        lines.append("found a code self-test pair: SUM at 0x%X, XOR at 0x%X, over 0x%X-0x%X (pointers at 0x%X/0x%X)"
                     % (lo - 8, lo - 4, lo, hi, c0, c1))
    else:
        lines.append("no code self-test pair found (and so no fingerprint: the layout can match only by Cal ID)")
    if not clauses or clauses[0].startswith("match") and len(clauses) == 1:
        return None, lines
    if sums and sums[0][0] >= 0x1000:                    # the loader block lies below the first Sum16 block
        lo, hi = 0, (sums[0][0] & ~0xFFF) - 1
        ent, ls = _read32(data, 0), sum16_words(data, lo, hi)
        clauses.insert(1 if clauses[0].startswith("match") else 0,
                       "loader entry=%X sum16=%04X over %X-%X" % (ent, ls, lo, hi))
        lines.append("this file's loader: start address 0x%X, Sum16 of 0x%X-0x%X = %04X (right only if the file "
                     "is a read of the ECU, or carries its loader)" % (ent, lo, hi, ls))
    layout = make_layout("; ".join(clauses), name="found")
    if layout["error"] or layout_problem(layout, data) or not checksums_ok(data, layout):
        lines.append("the checks found do not form a usable layout (%s)" % (layout["error"] or
                     layout_problem(layout, data) or "they do not all verify together"))
        return None, lines
    return layout, lines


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
        raise WriteRefused("Supported Calibrations marks no calibration that can be written (no row is marked Yes "
                           "with a confirmed ECU Size and Processor, or the file could not be read)")
    ecu_id = image_ecu_id(data)
    if not ecu_id:
        raise WriteRefused("the file carries no readable Cal ID at 0x%04X (blank, or its two copies differ)"
                           % ECU_ID_ADDR)
    row = match_supported(ecu_id, supported)
    if row is None:
        raise WriteRefused("the file's Cal ID '%s' is not marked writable in Supported Calibrations (writable: %s)"
                           % (ecu_id, ", ".join(r["cal_id"] for r in supported)))
    return ecu_id, row


def check_image(data, supported):
    """Every offline rule an image must pass before any write is considered, from its Supported Calibrations row:
    its Cal ID is on a row marked Yes, the file has that row's ECU Size, its loader carries that row's Processor,
    and the proven checksum layout for its Cal ID (row['layout']) fits it. Returns (ecu_id, row); raises
    WriteRefused."""
    ecu_id, row = check_supported(data, supported)
    why = write_row_problem(row)
    if why:
        raise WriteRefused("Supported Calibrations, %s: %s" % (row["cal_id"], why))
    size, want_chip = row_write_size(row), row_write_chip(row)
    if len(data) != size:
        raise WriteRefused("the file is %s bytes, but Supported Calibrations gives %s ECUs %s (%s bytes)"
                           % (format(len(data), ","), row["cal_id"], format_size(size), format(size, ",")))
    chip = image_chip_id(data)
    if chip != want_chip:
        raise WriteRefused("the image's loader is %s, but Supported Calibrations gives %s ECUs the processor %s"
                           % (chip or "unidentified (no chip ID found)", row["cal_id"], want_chip))
    layout = row.get("layout")
    if not layout:
        raise WriteRefused("no checksum layout row marked Yes in Supported Calibrations lists %s, so its checksums "
                           "cannot be made right and it cannot be written safely" % row["cal_id"])
    why = layout_problem(layout, data)
    if why:
        raise WriteRefused("the image does not fit the %s checksum layout: %s. Its checksums cannot be made right, "
                           "so it cannot be written safely" % (layout["name"], why))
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
    Always refused: wrong size, a Cal ID that is not in the Supported Calibrations list, no proven checksum layout
    for it (or one that does not fit the image), and for a FULL write a bad APP_MAGIC."""
    data = open(path, "rb").read()
    ecu_id, row = check_image(data, supported)
    layout = row["layout"]
    log("  Calibration : %s - in the Supported Calibrations list (%s)" % (ecu_id, row["cal_id"]))
    want = tune_name_from_path(path)
    log("  Checksums in the file (%s layout):" % layout["name"])
    for r in all_checksum_rows(data, layout):
        log("    " + format_checksum_row(r, bad_mark="<<< BAD"))
    log("  %s : %s" % (TUNE_IN_FILE, want))
    if is_read_only(path):
        log("  The file is READ-ONLY (flashed before): it is written exactly as it is - nothing is edited.")
        fw = Firmware(data)
        ti = tuneinfo_read(data)
        problems = []
        if not checksums_ok(data, layout):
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
        log("  Read-only file verified: all %d checksums OK and the stamp matches the file name."
            % len(layout["checks"]))
        return bytes(data)
    out = bytes(patch_checksums(stamp_tuneinfo(data, want), layout))
    fw = Firmware(out)
    ti = tuneinfo_read(out)
    if not checksums_ok(out, layout) or not ti or ti["name"] != want:
        raise WriteRefused("the stamped image failed its own re-check")
    if full and not fw.app_magic_ok():
        raise WriteRefused("APP_MAGIC @0x%05X is not valid - a full write of this image would not boot" % APP_MAGIC_ADDR)
    with open(path, "wb") as fh:
        fh.write(out)
    if open(path, "rb").read() != out:
        raise WriteRefused("saving the stamped image back to the file failed the read-back compare")
    changed = sum(1 for a, b in zip(data, out) if a != b)
    log("  Stamped the tune name into the file at 0x%05X; all %d checksums recomputed and re-checked OK; saved over %s "
        "(%d bytes changed)" % (TUNEINFO_ADDR, len(layout["checks"]), path, changed))
    return out


# ----------------------------------------------------------------------------
# Program fingerprint: does a CAL-only write match the program (APP) already in the ECU? (2026-12-05)
# ----------------------------------------------------------------------------
# A CAL-only write leaves the ECU's program in place. If the image was built for a different program (e.g. a
# VQ_Patch v15 image onto a truck running v11), the loader's own verify still passes, but the whole-flash
# integrity signature (in CAL, computed over CAL + APP) no longer matches the APP in the ECU -> P0605 + limp at
# key-on. The fingerprint is three words the ECU stores and the image recomputes: the APP Sum16 @0x20000 (every
# APP byte), and the code self-test SUM/XOR @0x20404/0x20408 (the low code, task table included) - 80 bits.
# These reads are fixed addresses because the write path is: its programs (1 MB SH7058, 19BE2A and 19CJ3A alike)
# keep the APP Sum16 at 0x20000 and the code self-test pair at 0x20404/0x20408.
CODETEST_SUM_ADDR = 0x20404
CODETEST_XOR_ADDR = 0x20408
APP_FP_READS = ((0x20000, 2), (CODETEST_SUM_ADDR, 8))


def app_fingerprint(buf):
    """(APP Sum16, code-test SUM, code-test XOR) as STORED in buf (for an ECU read) - see image_app_fingerprint."""
    return (read16(buf, 0x20000), _read32(buf, CODETEST_SUM_ADDR), _read32(buf, CODETEST_XOR_ADDR))


def image_app_fingerprint(data, layout=None):
    """The fingerprint the ECU will hold after this image's checksums are made right (what a write sends)."""
    return app_fingerprint(patch_checksums(data, layout))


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

    def layout(self):
        """The checksum layout that applies to this image (layout_for), or None."""
        return layout_for(self.data)[0]

    def all_checksum_rows(self):
        """Every check of the image's checksum layout in one list ([] when no layout applies)."""
        return all_checksum_rows(self.data)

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
        """True when a checksum layout from Supported Calibrations applies to this image (layout_for)."""
        return self.layout() is not None

    def all_checksums_ok(self):
        """True when a checksum layout applies and every one of its checks is right."""
        return checksums_ok(self.data)

    def with_fixed_checksums(self):
        """Return a copy with every check of its checksum layout recomputed (raises WriteRefused without one)."""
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
        layout, how, note = layout_for(self.data)
        for r in all_checksum_rows(self.data, layout) if layout else []:
            lines.append("cksum:  " + format_checksum_row(r, bad_mark="[MISMATCH]", ok_mark="[OK]"))
        ro = bool(self.path) and is_read_only(self.path)
        ti = self.tuneinfo()
        lines.append("checksums: %s" % (("not checked - %s" % note) if not layout else
                                        ("all OK (%s layout, by %s)" % (layout["name"], how))
                                        if self.all_checksums_ok() else "one or more WRONG (%s layout)" % layout["name"]))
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


# The 19BE2A layout as its Supported Calibrations row gives it, and 19CJ3A's: used only by the self-tests (the
# program itself takes every layout from the CSV).
SELFTEST_LAYOUT_SPEC = (
    "match 2255C=0002040C 22560=000224B0; loader entry=2614 sum16=B5A4 over 0-7FFF; CAL Sum16: sum16 at 8200 over 8202-1FFFF; "
    "APP Sum16: sum16 at 20000 over 20002-FFFFF; Integrity XOR: xor32 at 97AC over 8200-FFFFF skip 8200 20000 97B4; "
    "Integrity SUM: sum32 at 97B4 over 8200-FFFFF skip 8200 20000 97AC; CodeTest SUM: sum32 at 20404 over "
    "[2255C]-[22560]; CodeTest XOR: xor32 at 20408 over [2255C]-[22560]")
SELFTEST_LAYOUT_SPEC_CJ3A = SELFTEST_LAYOUT_SPEC.replace("2255C", "156D4").replace("22560", "156D8").replace(
    "000224B0", "000221A4").replace("97AC", "96D8").replace("97B4", "96E0").replace(
    "entry=2614 sum16=B5A4", "entry=2470 sum16=60A0")


def selftest_layout(cal_ids=("SELFT1A",), spec=SELFTEST_LAYOUT_SPEC):
    return make_layout(spec, cal_ids, proven=True, name="test")


def selftest_image(spec=SELFTEST_LAYOUT_SPEC):
    """A synthetic 1 MB image that fits a layout (its match words set) - not yet checksummed."""
    buf = bytearray(ROM_SIZE)
    for i in range(0, ROM_SIZE):
        buf[i] = (i * 7 + 3) & 0xFF
    for a, v in parse_layout(spec)["match"]:
        _write32(buf, a, v)
    return buf


def _selftest_layouts():
    """The checksum layout engine: parsing, patch order, both proven layouts, the finder, refusals."""
    lay = selftest_layout()
    assert [c["name"] for c in lay["checks"]][:2] == ["CAL Sum16", "APP Sum16"] and lay["error"] is None
    assert parse_layout(format_layout(lay)) == {"match": lay["match"], "checks": lay["checks"], "loader": lay["loader"]}
    assert lay["loader"] == {"entry": 0x2614, "sum16": 0xB5A4, "lo": 0, "hi": 0x7FFF}
    assert parse_layout("loader sum16=1234 entry=10; sum16 at 0 over 2-F")["loader"]["hi"] == 0x7FFF   # 'over' optional
    cj = selftest_layout(("19CJ3A",), SELFTEST_LAYOUT_SPEC_CJ3A)
    words = {0x156D4: 0x2040C, 0x156D8: 0x221A4, 0x2255C: 0x12345678}
    rd4 = lambda a: words[a].to_bytes(4, "big") if a in words else None
    assert loader_reference("19CJ3A00000", rd4, [lay, cj])[:2] == (cj, "Cal ID")
    assert loader_reference("19ZZ9Z00000", rd4, [lay, cj])[:2] == (cj, "fingerprint")        # by match words
    assert "does not hold" in loader_reference("SELFT1A0000", rd4, [lay, cj])[2]
    assert "no loader values" in loader_reference("SELFT1A", rd4, [make_layout("sum16 at 0 over 2-F", ["SELFT1A"])])[2]
    assert loader_reference(None, lambda a: None, [lay, cj])[0] is None
    for spec in (SELFTEST_LAYOUT_SPEC, SELFTEST_LAYOUT_SPEC_CJ3A):
        l2, img = selftest_layout(spec=spec), selftest_image(spec)
        order = [c["name"] for c in patch_order(l2, img)]
        assert order.index("CodeTest SUM") < order.index("Integrity XOR") < order.index("CAL Sum16"), order
        assert order.index("CodeTest SUM") < order.index("APP Sum16"), order
        assert not checksums_ok(img, l2)
        out = patch_checksums(img, l2)
        assert checksums_ok(out, l2) and len(all_checksum_rows(out, l2)) == 6 and img != out
        found, _lines = find_checksum_layout(out)                 # the finder recovers the same layout
        assert found and found["match"] == l2["match"], _lines
        assert sorted((c["kind"], c["at"]) for c in found["checks"]) == sorted((c["kind"], c["at"]) for c in l2["checks"])
    a, b = selftest_layout(spec=SELFTEST_LAYOUT_SPEC), selftest_layout(("19CJ3A",), SELFTEST_LAYOUT_SPEC_CJ3A)
    img = patch_checksums(selftest_image(SELFTEST_LAYOUT_SPEC_CJ3A), b)
    assert layout_for(img, [a, b])[:2] == (b, "fingerprint") and checksums_ok(img, b) and not checksums_ok(img, a)
    assert layout_problem(a, img) and layout_for(img, [a])[0] is None and "lists no" in layout_for(img, [])[2]
    try:
        patch_checksums(img, a); raise AssertionError("patched with a layout that does not fit")
    except WriteRefused:
        pass
    keep = checksum_layouts()
    try:
        set_checksum_layouts([])
        try:
            patch_checksums(img); raise AssertionError("patched with no layout")
        except WriteRefused:
            pass
        assert all_checksum_rows(img) == [] and not Firmware(img).all_checksums_ok() and not Firmware(img).layout_known()
    finally:
        set_checksum_layouts(keep)
    for bad, want in (("", "no checks"), ("sum8 at 10 over 0-FF", "not a formula"), ("sum16 at 11 over 0-FF", "aligned"),
                      ("sum16 at 10 0-FF", "FORMULA at"), ("match 10", "ADDRESS=VALUE"), ("sum32 at 10 over 0-FF skip", "skip"),
                      ("sum16 at 10 over 0-FF; sum32 at 10 over 0-FF", "same place"), ("sum32 at zz over 0-FF", "hex"),
                      ("sum32 at 10 over [20]-[24]; xor32 at 20 over 0-FF", "pointer cell"),
                      ("A: sum32 at 10 over 0-1F; B: sum32 at 14 over 0-1F", "circle"),
                      ("loader entry=10; sum16 at 0 over 2-F", "needs both"), ("loader x=1; sum16 at 0 over 2-F", "loader entry="),
                      ("loader entry=1 sum16=1; loader entry=1 sum16=1; sum16 at 0 over 2-F", "two 'loader'"),
                      ("loader entry=1 sum16=12345; sum16 at 0 over 2-F", "16-bit")):
        try:
            l3 = parse_layout(bad)
            if want == "circle":
                patch_order(l3, bytes(0x40))
            raise AssertionError("bad layout '%s' accepted" % bad)
        except LayoutError as e:
            assert want in str(e), (bad, str(e))
    assert make_layout("sum8 at 0 over 0-1", ["19ZZ9Z"])["error"]


def selftest():
    # keygen self-test
    sid27_keygen._selftest()
    keep = checksum_layouts()
    set_checksum_layouts([selftest_layout()])
    try:
        _selftest_checks()
    finally:
        set_checksum_layouts(keep)
    print("ecu_profile self-test OK: keygen + checksum layouts + tune-name stamp + write file rules + "
          "Supported Calibrations gate verified")


def _selftest_checks():
    _selftest_layouts()
    # checksum: synthesize a buffer and confirm patch makes it verify
    buf = selftest_image()
    fixed = patch_checksums(buf)
    assert checksums_ok(fixed, selftest_layout()), "patch_checksums did not produce a valid image"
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
    set_checksum_layouts([selftest_layout()])               # its CSV tests loaded other layouts
    # program fingerprint: blind to calibration edits (and the name stamp), sensitive to any program byte
    fp0 = image_app_fingerprint(buf)
    cal = bytearray(buf); cal[0x9000] ^= 1
    assert image_app_fingerprint(cal) == fp0 and image_app_fingerprint(stamp_tuneinfo(buf, "n")) == fp0
    for a in (0x30000, 0x21000, 0xF0000):                  # anywhere in the APP, incl. the self-tested code
        app = bytearray(buf); app[a] ^= 1
        assert image_app_fingerprint(app) != fp0, "APP change at 0x%X not seen" % a
    assert app_fingerprint(patch_checksums(buf)) == fp0


def _selftest_prepare_write(buf):
    """The write-file rules on a synthetic image in a temporary folder (no tune files needed)."""
    import tempfile, shutil, stat
    img = bytearray(buf)
    lay = selftest_layout()
    eid = b"SELFT1A0000"                                # an ECU ID, stored twice like a real image
    img[ECU_ID_ADDR:ECU_ID_ADDR + 2 * ECU_ID_LEN] = eid * 2
    img[LOADER_ID_ADDR:LOADER_ID_ADDR + 10] = LOADER_ID.encode() + b"\0"   # the loader's chip text
    img = bytes(patch_checksums(img))
    cals = [{"cal_id": "SELFT1A", "description": "", "notes": "", "size": "1 MB", "processor": LOADER_ID,
             "layout": lay}]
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
        # the write gate is the CSV: rows marked Yes, each with a confirmed ECU Size and full Processor text
        cp = os.path.join(d, SUPPORTED_CSV_NAME)
        hdr = ("VQ_Flasher Supported,record_type,model,model_year,ECU Size,Processor,latest_software_pn,latest_rom_id,"
               "older_or_service_pns_that_flash_to_it,drive,trans,notes,Checksum Layout\n")
        lrow = "Yes,checksum layout,,,,,,%s,,,,proven,%s\n"
        lays = lrow % ("19BE2A; 9BE2B; 19BE2C; 1EA200; 1EA20A; 1EA20B", SELFTEST_LAYOUT_SPEC)
        with open(cp, "w", encoding="utf-8-sig") as f:
            f.write(hdr + ",reference,,,,,,,,,,a note row\n" + lays +
                    "Yes,calibration,Xterra,2005,1 MB,SH705822N,23710-EA20B,1EA20B,EA200; EA20A,2WD,AT,proven elsewhere\n"
                    "Yes,calibration,Xterra+Frontier,2012,1 MB,SH705828N,23710-9BE2C,19BE2C,9BE2A; 9BE2B,4WD,MT,family\n"
                    ",calibration,Frontier,2010,1 MB,SH705828N,23710-ZL30B,1ZL30B,ZL00A,4WD,AT,not marked\n"
                    "Yes,reference,,,,,,,,,,a marked note row is still not a calibration\n")
        details, marked, err = catalog_details(cp)
        assert err is None and marked == {"1EA20B", "1EA200", "1EA20A", "19BE2C", "19BE2A", "19BE2B"}, marked
        assert details["19BE2A"]["description"] == "Xterra+Frontier 2012, 4WD, MT" and details["19BE2A"]["row"] == "19BE2C"
        rows, note = load_supported_cals(cp)
        ids = [r["cal_id"] for r in rows]
        assert ids == ["19BE2A", "19BE2B", "19BE2C", "1EA200", "1EA20A", "1EA20B"] and note is None, (ids, note)
        assert all(r["layout"]["name"].startswith("19BE2A/19BE2B") for r in rows) and len(checksum_layouts()) == 1
        assert "1ZL30B" in details and details.get("19BE2A")["row"] == "19BE2C"
        # each Yes Cal ID needs a proven layout row listing it: unmarked, missing or wrong rows hold it back
        for lays2, want in ((lrow.replace("Yes,", ",", 1) % ("19BE2A", SELFTEST_LAYOUT_SPEC), "is not marked Yes"),
                            ("", "no checksum layout row lists it"),
                            (lrow % ("19BE2A", "sum8 at 0 over 0-1"), "checksum layout row is wrong")):
            with open(cp, "w", encoding="utf-8-sig") as f:
                f.write(hdr + lays2 + "Yes,calibration,X,2012,1 MB,SH705828N,23710-9BE2C,19BE2C,9BE2A,4WD,MT,,\n")
            rows2, note2 = load_supported_cals(cp)
            assert rows2 == [] and want in note2, (want, note2)
        with open(cp, "w", encoding="utf-8-sig") as f:              # one proven ID of a row: only that one
            f.write(hdr + lrow % ("19BE2A", SELFTEST_LAYOUT_SPEC) +
                    "Yes,calibration,X,2012,1 MB,SH705828N,23710-9BE2C,19BE2C,9BE2A,4WD,MT,,\n")
        rows2, note2 = load_supported_cals(cp)
        assert [r["cal_id"] for r in rows2] == ["19BE2A"] and "(19BE2C)" in note2 and "no checksum layout" in note2
        with open(cp, "w", encoding="utf-8-sig") as f:
            f.write(hdr + "Yes,calibration,Xterra,2005,1 MB,SH705822N,23710-EA20B,1EA20B,EA200; EA20A,2WD,AT,x\n" + lays +
                    "Yes,calibration,Xterra+Frontier,2012,1 MB,SH705828N,23710-9BE2C,19BE2C,9BE2A; 9BE2B,4WD,MT,family\n")
        rows, note = load_supported_cals(cp)
        assert match_supported("19BE2B00000", rows)["cal_id"] == "19BE2B" and match_supported("1ZL30B000", rows) is None
        assert row_write_size(rows[0]) == ROM_SIZE and row_write_chip(rows[0]) == "SH705828N"
        assert row_write_chip(match_supported("1EA20B000", rows)) == "SH705822N"
        # a Yes row is held back (with the reason) unless both cells are filled in, confirmed and within the write path
        for size, proc, want in (("", "SH705828N", "ECU Size is not filled in"),
                                 ("1 MB (INF)", "SH705828N", "ECU Size is inferred"),
                                 ("lots", "SH705828N", "not understood"),
                                 ("1 MB", "Unknown", "Processor is not filled in"),
                                 ("1 MB", "SH705828N (INF)", "Processor is inferred"),
                                 ("1 MB", "SH7058", "not a full chip text"),
                                 ("1 MB", "pick one", "not a full chip text"),
                                 ("2 MB", "SH705828N", "write path handles 1 MB SH7058"),
                                 ("1.5 MB", "SH705928N", "write path handles 1 MB SH7058"),
                                 ("1 MB", "SH725331N", "write path handles 1 MB SH7058")):
            with open(cp, "w", encoding="utf-8-sig") as f:
                f.write(hdr + "Yes,calibration,X,2012,%s,%s,23710-9BE2C,19BE2C,9BE2A; 9BE2B,4WD,MT,\n" % (size, proc))
            rows, note = load_supported_cals(cp)
            assert rows == [] and want in note and "row 19BE2C (19BE2A, 19BE2B, 19BE2C) is marked Yes" in note, (size, proc, note)
            assert want in write_row_problem({"cal_id": "X", "size": size, "processor": proc})
        with open(cp, "w", encoding="utf-8") as f:
            f.write(hdr + ",calibration,X,2012,1 MB,SH705828N,23710-9BE2C,19BE2C,,4WD,MT,\n")
        assert load_supported_cals(cp) == ([], "no row is marked Yes in the VQ_Flasher Supported column, so nothing can be written")
        rows, note = load_supported_cals(os.path.join(d, "missing.csv"))
        assert rows == [] and "nothing can be written" in note                  # no file: nothing is writable
        assert load_supported_cals(None)[0] == []
        with open(cp, "w", encoding="utf-8") as f:              # a plain list: every row listed counts as marked
            f.write("# comment\nCal ID,Description,ECU Size,Processor,Notes\n 19be2a ,Test ECU,1 MB,SH705828N,proven\n\n"
                    "19BE2A,dup,2 MB,,\nX1,short,,,\n1ZZ99A,no cells,,,\n")
        rows, note = load_supported_cals(cp)
        assert rows == [] and "no checksum layout row lists it" in note, rows     # a plain list holds no layouts
        assert "1ZZ99A" in note and "not filled in" in note
        # the loader's chip ID: an image without the proven loader is refused
        assert image_chip_id(img) == LOADER_ID and find_chip_id(b"..SH705928N\0") == "SH705928N"
        assert chip_read_problem("SH705828N") is None and chip_read_problem("SH705827N") is None
        assert chip_read_problem("SH705928N") is None and chip_read_problem(None)   # 1.5 MB is sized; none is not
        assert chip_note("SH705827N") == "" and chip_note("SH705828N", cals[0]) == ""     # no row: no note
        assert "SH705828N, the processor Supported Calibrations gives SELFT1A" in chip_note("SH705827N", cals[0])
        # ECU size: the chip sets it; the catalog's ECU Size is checked against it and never decides a write alone
        assert chip_flash_size("SH705828N") == ROM_SIZE and chip_flash_size("SH705928N") == 0x180000
        assert chip_flash_size("SH705513N") == 0x80000 and chip_flash_size("SH725331N") is None
        assert chip_flash_size(None) is None and chip_read_problem("SH705513N") is None
        assert "does not know" in chip_read_problem("SH725331N")
        # the read's size plan: the chip decides when known; else the catalog, by Cal ID or exact processor text
        det = {"19BE2A": {"size": "1 MB", "processor": "SH705828N"}, "19CF7B": {"size": "1.25 MB", "processor": ""},
               "19BS4A": {"size": "2 MB", "processor": "SH725332N"}, "19BS5A": {"size": "2 MB", "processor": "SH725332N"},
               "19BX1A": {"size": "1 MB", "processor": "SH725999N"}, "19BX2A": {"size": "2 MB", "processor": "SH725999N"},
               "19BW1A": {"size": "16 MB", "processor": ""}, "19BE9A": {"size": "2 MB", "processor": "SH7059"}}
        n, src, why, notes = flash_size_plan("SH705828N", "19BE2A00000", det)
        assert (n, why, notes) == (ROM_SIZE, "", []) and "chip" in src
        n, src, why, notes = flash_size_plan("SH705928N", None, det)
        assert n == 0x180000 and not why
        n, src, why, notes = flash_size_plan("SH705828N", "19BE9A00000", det)    # catalog wrong twice: chip decides
        assert n == ROM_SIZE and len(notes) == 2 and "2 MB ECU" in notes[1] and "processor SH7059" in notes[0], notes
        n, src, why, notes = flash_size_plan("SH725331N", "19CF7B00000", det)    # unknown chip: ECU Size by Cal ID
        assert n == 0x140000 and "19CF7B" in src and not why
        n, src, why, notes = flash_size_plan(None, "19CF7B00000", det)           # no chip at all: same
        assert n == 0x140000 and not why
        n, src, why, notes = flash_size_plan("SH725332N", "19ZZZZ00000", det)    # by exact processor text
        assert n == 0x200000 and "processor SH725332N" in src
        assert "different sizes" in flash_size_plan("SH725999N", None, det)[2]
        assert "more than any ECU" in flash_size_plan(None, "19BW1A00000", det)[2]
        why = flash_size_plan("SH725331N", "19ZZZZ00000", det)[2]
        assert "does not know" in why and "could not be matched" in why, why
        assert "gives no ECU Size for 19BE2A" in flash_size_plan(None, "19BE2A00000", {"19BE2A": {"size": ""}})[2]
        assert parse_processor(" sh7058 (INF) ") == ("SH7058", True) and parse_processor("Unknown") == (None, False)
        assert catalog_processor_problem("X", "SH7058 (INF)", "SH705828N", "c") == ""
        assert catalog_processor_problem("X", "SH705828N", "SH705828N", "c") == ""
        assert "SH7059" in catalog_processor_problem("X", "SH7059", "SH705828N", "c")
        assert [format_size(n) for n in (ROM_SIZE, 0x180000, 0x60000)] == ["1 MB", "1.5 MB", "384 KB"]
        for txt, want in (("1 MB", (ROM_SIZE, False)), ("1MB (INF)", (ROM_SIZE, True)), ("1024 kb", (ROM_SIZE, False)),
                          ("1.5 MB", (0x180000, False)), ("", (None, False)), ("Unknown", (None, False)),
                          ("? (INF)", (None, True))):
            n, inf, err = parse_size(txt)
            assert (n, inf) == want and err is None, (txt, n, inf, err)
        assert parse_size("big")[2] and parse_size("1.1 KB")[2] and parse_size("0 MB")[2]
        assert catalog_size_problem("19BE2A", "1 MB (INF)", ROM_SIZE, "x") == ""
        assert catalog_size_problem("19BE2A", "Unknown", ROM_SIZE, "x") == ""
        assert "2 MB ECU" in catalog_size_problem("19BE2A", "2 MB", ROM_SIZE, "x")
        assert "not understood" in catalog_size_problem("19BE2A", "lots", ROM_SIZE, "x")
        # the image check goes by its row: the file must have the row's ECU Size and its loader the row's Processor
        p = put("Size.bin", img)
        check_image(bytes(img), cals)
        for bad_rows, want in (([dict(r, size="2 MB") for r in cals], "write path handles"),
                               ([dict(r, size="") for r in cals], "ECU Size is not filled in"),
                               ([dict(r, size="1 MB (INF)") for r in cals], "inferred"),
                               ([dict(r, processor="SH705827N") for r in cals], "processor SH705827N"),
                               ([dict(r, processor="SH7058") for r in cals], "not a full chip text"),
                               ([dict(r, processor="") for r in cals], "Processor is not filled in")):
            try:
                check_image(bytes(img), bad_rows); raise AssertionError("let through: %s" % want)
            except WriteRefused as e:
                assert want in str(e), (want, e)
            assert refused(p, supported=bad_rows), want      # refused, and the file is untouched
        try:
            check_image(bytes(img) + b"\xff" * 0x80000, cals); raise AssertionError("a 1.5 MB image got through")
        except WriteRefused as e:
            assert "gives SELFT1A ECUs 1 MB" in str(e), e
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
        assert checksums_ok(out, lay)
        assert prepare_write(p, cals, log=quiet) == out      # same name again -> same bytes
        os.chmod(p, stat.S_IREAD)                           # read-only + right stamp + good sums -> as is
        m0 = os.stat(p).st_mtime_ns
        assert prepare_write(p, cals, log=quiet) == out and os.stat(p).st_mtime_ns == m0
        assert refused(put("Tune B.bin", out, ro=True))      # read-only, stamp is another name
        assert refused(put("Old.bin", img, ro=True))         # read-only, no stamp
        bad = bytearray(patch_checksums(stamp_tuneinfo(img, "Bad"), lay)); bad[0x9000] ^= 1
        assert refused(put("Bad.bin", bytes(bad), ro=True))  # read-only, a checksum wrong
        occ = bytearray(img); occ[TUNEINFO_ADDR + 0x10] = 0x12
        assert refused(put("Occupied.bin", bytes(occ)))      # name block holds other data
        unk = bytearray(img); unk[lay["match"][0][0] + 3] ^= 4
        assert refused(put("Unknown.bin", bytes(unk)))       # not the known ROM
        assert refused(put("Short.bin", img[:-2]))           # wrong size
        stale = bytearray(img); stale[0x9000] ^= 1
        p2 = put("Stale.bin", bytes(stale))                  # writable with a stale checksum: fixed
        assert checksums_ok(prepare_write(p2, cals, log=quiet), lay)
    finally:
        for f in os.listdir(d):
            os.chmod(os.path.join(d, f), stat.S_IWRITE | stat.S_IREAD)
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    selftest()
