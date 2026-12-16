#!/usr/bin/env python3
"""
gui.py - VQ_Flasher (Nissan VQ40DE, SH7058 ECU): the program's entry point, its actions and
its command line. The window itself lives in window.py; every button there runs
one of the do_*(dll) actions below, so the window and the command line always do
exactly the same thing and print the same log.

WHAT IT DOES
  ECU       read the VIN and ECU identity (name / Cal ID / CVN / ECU ID / tune
            file / VQ_Patch), read and clear trouble codes, link test, loader
            readiness check.
  Logger    live data from ECU RAM (0x23, read-only) with an optional CSV log.
  Read      read the 1 MiB flash to a .bin (or only the calibration block) and
            compare it with a reference image.
  Write     write the calibration block, or calibration + program, through the
            ECU loader's own encrypted program path. Before a write VQ_Flasher
            stamps the file's name into the image (0x1FE00), recomputes every
            checksum of its proven layout, re-checks them and saves the result
            back into the .bin.
            The loader refuses any target below 0x8200, so it cannot be touched.
  Patch     apply a VQ_Patch .vqpatch to a .bin on disk (no hardware).
  Settings  find where a .bin keeps its checksums, for a checksum layout row
            in Supported Calibrations (no hardware).

WHICH ECUs
  Reading, logging and diagnostics work on any ECU that answers them and change
  nothing. WRITING is gated: the image AND the ECU must both report a Cal ID
  listed in 'Supported Calibrations.csv' (next to the launcher, or the file set
  in Settings / --supported-cals). An ECU waiting in its loader after an
  interrupted write cannot report its Cal ID; a FULL write is still allowed
  there so it can always be recovered.

RUN
  python gui.py                                  # launch the window
  python gui.py --vin | --ecu-info | --dtc | --clear-dtc
  python gui.py --backup [--fast] [--backup-out FILE] [--verify-backup REF]
  python gui.py --recover-cal  --firmware IMAGE.bin --arm FLASH
  python gui.py --recover-full --firmware IMAGE.bin --arm FLASH
  python gui.py --monitor rpm,coolant_C --hz 10
  python gui.py --list                           # J2534 adapters + bitness
  python gui.py --selftest                       # offline logic check (no hardware)

NOTE ON BITNESS: most J2534 adapter DLLs are 32-bit, so hardware actions need
32-bit Python (e.g. `py -3-32 gui.py`). The offline self-test runs on any Python.
"""

import argparse
import csv
import ctypes
import json
import os
import re
import sys
import textwrap
import time

from ecu_profile import Firmware, ECU_NAME, APP_NAME, APP_TITLE, APP_VERSION
import ecu_profile
from transport import J2534Transport, discover_adapters, dll_bits

FLASH_CONFIRM_PHRASE = "FLASH"    # typed (window) or passed as --arm (command line) before any write


# ============================================================================
# Headless helpers (CLI + selftest)
# ============================================================================
PREFER_DLL_KEYWORDS = []          # no brand preference; the user selects from the detected list


def _app_dir():
    """Directory to anchor default output paths to: next to the .exe when frozen,
    else next to this script. Keeps the tool self-contained and path-independent."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _root_dir():
    """The program's top folder - where VQ_Flasher.bat (or the .exe) lives. User-visible outputs
    (logs, backups) anchor here so they sit next to the launcher and travel with the folder when
    it is renamed, moved, or copied to another PC. Frozen: the exe's folder. Source: the parent
    of app/ (which holds gui.py), i.e. the folder containing VQ_Flasher.bat."""
    if getattr(sys, "frozen", False):
        return _app_dir()
    return os.path.dirname(_app_dir())


def _default_logs_dir():
    return os.path.join(_root_dir(), "logs")


_CFG_DIR = "VQ_Flasher"
_CFG_DIR_OLD = ("VQ40DE_Flasher", "19BE2A_Flasher")   # earlier names; their settings are picked up once


def _cfg_path(folder=_CFG_DIR):
    """Per-user settings file (adapter, file locations, the 'Common' live set). Kept in
    LOCALAPPDATA so it works even when the program folder is read-only."""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, folder, "settings.json")


def _load_cfg():
    for folder in (_CFG_DIR,) + _CFG_DIR_OLD:        # fall back to an old name until the first save
        try:
            with open(_cfg_path(folder), "r", encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _save_cfg(cfg):
    try:
        p = _cfg_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
    except Exception:
        pass


# ---- Supported Calibrations: the built-in write list, with details from the CSV ---------
_SUPPORTED_OVERRIDE = [None]      # --supported-cals PATH (command line) wins over the saved setting


def supported_csv_path():
    """Where the Supported Calibrations list is read from: the --supported-cals override, else the
    path saved in Settings, else 'Supported Calibrations.csv' next to the launcher."""
    if _SUPPORTED_OVERRIDE[0]:
        return _SUPPORTED_OVERRIDE[0]
    saved = str(_load_cfg().get("supported_csv") or "").strip()
    return saved or os.path.join(_root_dir(), ecu_profile.SUPPORTED_CSV_NAME)


def load_supported():
    """-> (rows, note, path). rows are the calibrations the Supported Calibrations CSV at path marks writable (Yes,
    with a confirmed ECU Size and Processor); note is None or one line about the CSV (unreadable, nothing marked,
    or a Yes row held back and why)."""
    path = supported_csv_path()
    rows, err = ecu_profile.load_supported_cals(path)
    return rows, err, path


def supported_status(ecu_id, supported=None):
    """One line saying whether an ECU ID may be written: used by ECU info, Read and the Logger."""
    if supported is None:
        supported = load_supported()[0]
    row = ecu_profile.match_supported(ecu_id, supported)
    if row:
        return "supported (%s%s)" % (row["cal_id"], (" - " + row["description"]) if row["description"] else "")
    if not supported:
        return "no - Supported Calibrations marks nothing writable (writes are refused)"
    return "no - not marked writable in Supported Calibrations (reading works; writes are refused)"


def size_plan(chip, ecu_id):
    """ecu_profile.flash_size_plan with the Supported Calibrations file in use: how big this ECU's flash is and
    how that is known -> (size or None, source, problem, notes)."""
    return ecu_profile.flash_size_plan(chip, ecu_id, ecu_profile.catalog_details(supported_csv_path())[0])


# ---- the taskbar shortcut ----------------------------------------------------------------
# Windows will not pin a .bat to the taskbar, so VQ_Flasher.lnk starts the window directly (pyw -3-32 gui.py)
# and carries the window's taskbar identity (ui_theme.APP_USER_MODEL_ID): the pinned button and the open window
# are then one button. A shortcut holds full paths, so it is made for the folder VQ_Flasher runs from.
SHORTCUT_NAME = "VQ_Flasher.lnk"

_SHORTCUT_PS = r'''
$ErrorActionPreference = "Stop"
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
[StructLayout(LayoutKind.Sequential, Pack = 4)] public struct VqKey { public Guid fmtid; public uint pid; }
[StructLayout(LayoutKind.Explicit, Size = 24)] public struct VqVar { [FieldOffset(0)] public ushort vt; [FieldOffset(8)] public IntPtr p; }
[ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IVqStore {
    [PreserveSig] int GetCount(out uint c);
    [PreserveSig] int GetAt(uint i, out VqKey k);
    [PreserveSig] int GetValue(ref VqKey k, out VqVar v);
    [PreserveSig] int SetValue(ref VqKey k, ref VqVar v);
    [PreserveSig] int Commit();
}
[ComImport, Guid("00021401-0000-0000-C000-000000000046")] class VqShellLink { }
public static class VqAumid {
    static VqKey Key() { VqKey k = new VqKey(); k.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"); k.pid = 5; return k; }
    public static void Set(string path, string id) {
        object link = new VqShellLink(); ((IPersistFile)link).Load(path, 2);
        VqKey k = Key(); VqVar v = new VqVar(); v.vt = 31; v.p = Marshal.StringToCoTaskMemUni(id);
        try {
            Marshal.ThrowExceptionForHR(((IVqStore)link).SetValue(ref k, ref v));
            Marshal.ThrowExceptionForHR(((IVqStore)link).Commit());
            ((IPersistFile)link).Save(path, true);
        } finally { Marshal.FreeCoTaskMem(v.p); }
    }
    public static string Get(string path) {
        object link = new VqShellLink(); ((IPersistFile)link).Load(path, 0);
        VqKey k = Key(); VqVar v;
        Marshal.ThrowExceptionForHR(((IVqStore)link).GetValue(ref k, out v));
        return v.vt == 31 ? Marshal.PtrToStringUni(v.p) : "";
    }
}
"@
$ws = New-Object -ComObject WScript.Shell
$l = $ws.CreateShortcut($env:VQF_LNK)
$l.TargetPath = $env:VQF_TARGET
$l.Arguments = $env:VQF_ARGS
$l.WorkingDirectory = $env:VQF_DIR
if ($env:VQF_ICON) { $l.IconLocation = $env:VQF_ICON + ",0" }
$l.WindowStyle = 1
$l.Description = $env:VQF_DESC
$l.Save()
[VqAumid]::Set($env:VQF_LNK, $env:VQF_ID)
$r = $ws.CreateShortcut($env:VQF_LNK)
"target=" + $r.TargetPath + " " + $r.Arguments
"id=" + [VqAumid]::Get($env:VQF_LNK)
'''


def _shortcut_target():
    """(program, arguments) that open the window with no console: the Python launcher's pyw -3-32 (it survives Python
    updates), else the pythonw.exe beside the running Python. (None, None) when neither is found."""
    import shutil
    script = os.path.join(_app_dir(), "gui.py")
    pyw = shutil.which("pyw")
    if pyw:
        return pyw, '-3-32 "%s"' % script
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if os.path.exists(exe):
        return exe, '"%s"' % script
    return None, None


def do_shortcut(log=print):
    """Make VQ_Flasher.lnk beside the launcher: it opens the window, shows the VQ_Flasher icon and carries the window's
    taskbar identity, so it can be pinned (right-click it -> Pin to taskbar). Uses Windows' own PowerShell; nothing
    is downloaded. Run it again after moving or renaming the folder. Touches no ECU. `log` takes each line
    of output (the window passes its own, so it can run this on a thread)."""
    import subprocess, base64
    import ui_theme
    root = _root_dir()
    lnk = os.path.join(root, SHORTCUT_NAME)
    target, args = _shortcut_target()
    if not target:
        log("  Could not make the shortcut: neither the Python launcher (pyw) nor pythonw.exe was found.")
        return 1
    icon = os.path.join(_app_dir(), "assets", "VQ_Flasher.ico")
    env = dict(os.environ, VQF_LNK=lnk, VQF_TARGET=target, VQF_ARGS=args, VQF_DIR=root,
               VQF_ICON=(icon if os.path.exists(icon) else ""), VQF_ID=ui_theme.APP_USER_MODEL_ID,
               VQF_DESC="%s - Nissan VQ40DE ECU flasher" % APP_TITLE)
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
           base64.b64encode(_SHORTCUT_PS.encode("utf-16-le")).decode("ascii")]
    try:
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        log("  Could not make the shortcut (%s)." % e)
        return 1
    out = dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)
    if r.returncode != 0 or out.get("id") != ui_theme.APP_USER_MODEL_ID:
        err = (r.stderr or r.stdout or "").strip().splitlines()
        log("  Could not make the shortcut%s." % ((" (%s)" % err[-1].strip()) if err else ""))
        return 1
    log("  Shortcut made: %s" % lnk)
    log("  It opens the window with the %s icon. Right-click it -> Pin to taskbar." % APP_TITLE)
    if not os.path.exists(icon):
        log("  NOTE: app\\assets\\VQ_Flasher.ico is missing, so the shortcut shows the Python icon.")
    return 0


# ---- structured results for the window ------------------------------------------
# The window sets _RESULT_HOOK[0] while a job runs; actions call _emit(kind, ...) with the values
# they just printed, so the window can show them in place. Headless runs leave the hook None.
_RESULT_HOOK = [None]


def _emit(kind, **data):
    hook = _RESULT_HOOK[0]
    if hook is not None:
        try:
            hook(kind, data)
        except Exception:
            pass


def resolve_dll(explicit):
    """Pick the J2534 DLL. An explicit path wins. Otherwise use the sole compatible
    adapter; if ambiguous, list them and return None. Always prints the chosen
    adapter so the wrong one can't be used silently."""
    if explicit:
        print("using DLL: %s" % explicit)
        return explicit
    pybits = ctypes.sizeof(ctypes.c_void_p) * 8
    ads = discover_adapters()
    comp = [(n, d) for (n, d) in ads if dll_bits(d) == pybits]
    if not comp:
        print("No %d-bit J2534 DLL found. Installed adapters:" % pybits)
        for n, d in ads:
            print("   %-24s %s [%s-bit]" % (n, d, dll_bits(d)))
        print("Pass --dll <path> (and match Python bitness).")
        return None
    for n, d in comp:
        if any(k in (n + " " + d).lower() for k in PREFER_DLL_KEYWORDS):
            print("using adapter: %s  (%s)" % (n, d))
            return d
    if len(comp) == 1:
        print("using adapter: %s  (%s)" % comp[0])
        return comp[0][1]
    print("Multiple %d-bit adapters found - pick one with --dll:" % pybits)
    for n, d in comp:
        print("   %-24s %s" % (n, d))
    return None


def do_list():
    ads = discover_adapters()
    if not ads:
        print("No J2534 adapters found in the registry.")
    for name, dll in ads:
        b = dll_bits(dll)
        print("  %-24s %s  [%s]" % (name, dll, ("%d-bit" % b) if b else "missing"))
    print("\nThis Python is %d-bit; a hardware DLL must match." %
          (ctypes.sizeof(ctypes.c_void_p) * 8))


def _step(status, what, detail):
    """One line of a step-by-step check: 'OK' / 'FAIL' / 'WARN' / 'MISMATCH' / 'SKIPPED', the step, what was found."""
    print("  %-9s%-17s%s" % (status, what, detail), flush=True)


def _hexs(b):
    return " ".join("%02X" % x for x in b) if b else "no reply"


def do_probe(dll):
    """Step-by-step link test, read-only: load the adapter driver, open the adapter, open the CAN channel,
    ask the ECU one standard OBD question (01 00). Each step prints OK or FAIL and what was found; the last
    line says what it means. (The ECU refuses TesterPresent 3E 01 in its default session with 7F 3E 80, so
    that is no longer used as the ping.)"""
    import ctypes as C
    pybits = C.sizeof(C.c_void_p) * 8
    bits = dll_bits(dll)
    name = os.path.basename(dll or "") or "(none)"
    print("Link test - reads only, nothing is sent that changes the ECU.\n")
    if bits is None:
        _step("FAIL", "Adapter driver", "%s - the file could not be found or read." % dll)
        print("\nResult: choose the adapter again in Settings (Detect lists the installed ones).")
        return 1
    if bits != pybits:
        _step("FAIL", "Adapter driver", "%s is %d-bit; this program needs a %d-bit driver." % (name, bits, pybits))
        print("\nResult: choose the adapter's %d-bit driver in Settings." % pybits)
        return 1
    _step("OK", "Adapter driver", "%s, %d-bit - matches this program" % (name, bits))
    t = J2534Transport(dll)
    try:
        t.open()
        _step("OK", "Open adapter", "the adapter answered")
    except Exception as e:
        _step("FAIL", "Open adapter", str(e).split(" - ")[0])
        err = t.last_error()
        if err:
            print("  %-26s adapter says: %s" % ("", err))
        print("\nResult: the program cannot reach the adapter. Check the USB cable, or for a Wi-Fi adapter join its")
        print("network first (its own app should connect), then run the test again.")
        return 1
    try:
        t.connect()
        _step("OK", "CAN channel", "open at 500 kbit/s")
    except Exception as e:
        _step("FAIL", "CAN channel", str(e))
        err = t.last_error()
        if err:
            print("  %-26s adapter says: %s" % ("", err))
        t.close()
        print("\nResult: the adapter works but could not open the CAN channel. Unplug it, plug it back in, and retry.")
        return 1
    rc = 0
    try:
        import diag
        diag.end_session(t)                                   # OBD answers only in the default session
        r = t.request([0x01, 0x00], timeout_ms=1500)          # supported PIDs: answered by the running program
        if r and r[0] == 0x41:
            _step("OK", "ECU", "answered a standard OBD request - the engine program is running")
            print("\nResult: the adapter and the ECU are talking. Everything is ready.")
        else:
            r2 = t.request([0x3E, 0x01], timeout_ms=1500)     # any reply at all proves the ECU is on the bus
            if r2:
                _step("WARN", "ECU", "answered (%s) but not the standard OBD request" % _hexs(r2))
                print("\nResult: the ECU is on the bus but busy - another job may have just used it. Wait a few")
                print("seconds and run the test again. If it stays like this, the ECU may be waiting in its loader")
                print("after an interrupted write; Write full recovers it.")
            else:
                _step("FAIL", "ECU", "no answer")
                print("\nResult: the adapter works, but the ECU did not answer. Switch the key on (the engine can be")
                print("off) and make sure the adapter is pushed fully into the OBD port.")
                rc = 1
    except Exception as e:
        _step("FAIL", "ECU", str(e)); rc = 1
    finally:
        t.disconnect(); t.close()
    return rc


def do_loader_probe(dll, full=True):
    """NON-DESTRUCTIVE recovery-readiness check. Verifies, on the live ECU and by
    reads only, that the LOADER recovery path is intact and armed - i.e. that a
    botched APP/CAL flash would be recoverable over CAN with no donor ECU.

    RE basis (image 19BE2A):
      * Reset entry Loader_ResetEntry @0x2614. It boots the APP only if
        gate = CAL_FLAG_8000 & (CAL_FLAG_8080 | 0xF0) is in 0xF0..0xFE  AND
        the app-valid magic @0xFFF84 == 0x4E4855F9 (or 0xFFF80 bit0 == 0).
        Else it runs the loader's CAN block-transfer reflash loop (Loader_Main).
      * CAL_FLAG_8000/8080 live at 0x8000/0x8080 = INSIDE the loader region
        (0x0..0x81FF), which an app/CAL flash never erases. The app-valid magic
        @0xFFF84 is at the TOP of the APP region.
      => Erasing APP wipes 0xFFF84 -> magic gone -> reset boots the LOADER.
         So recovery is automatic IF the loader block stays intact.
    This probe does NOT enter loader mode. It confirms the preconditions and, with
    full=True, checksums the loader block (0x0..0x7FFF) against the reference loader (the
    flags at 0x8000..0x81FF are rewritten by every write, so they are judged by the boot
    gate, not by the sum). Reads only (0x23); a dropped reply is re-read.

    The reference is the ECU's own program's: the 'loader' clause of the checksum layout row in Supported
    Calibrations that lists the ECU's Cal ID, or whose match words the ECU holds (ecu_profile.loader_reference).
    Without one, the start address and the loader are read and shown, but not compared."""
    from transport import J2534Transport

    import diag
    t = J2534Transport(dll)
    retries = [0]

    def rd1(addr, n):
        r = t.request([0x23, (addr >> 24) & 0xFF, (addr >> 16) & 0xFF,
                       (addr >> 8) & 0xFF, addr & 0xFF, (n >> 8) & 0xFF, n & 0xFF],
                      timeout_ms=2000)
        if r and r[0] == 0x63 and len(r) >= 1 + n:
            return bytes(r[1:1 + n])
        return None

    def rd(addr, n):
        """A read that survives a dropped reply (over Wi-Fi a reply is lost now and then): try again, and
        after three misses reopen session 0xFB in case it lapsed. None only when it really cannot be read."""
        for attempt in range(6):
            d = rd1(addr, n)
            if d is not None:
                retries[0] += bool(attempt)
                return d
            if attempt == 2:
                t.request([0x10, 0xFB], timeout_ms=1500)
        return None

    print("Loader check - reads only. Nothing is written, and the loader is not started.\n")
    try:
        t.open(); t.connect()
    except Exception as e:
        print("  link failed: %s  (run the Link test to see which step fails)" % e); return 1
    try:
        r = t.request([0x10, 0xFB], timeout_ms=2000)
        if not (r and r[0] == 0x50):
            print("  The ECU did not open its read session (%s), so nothing could be checked. Key on, engine off,"
                  % _hexs(r))
            print("  and run it again. An ECU waiting in its loader after an interrupted write cannot be checked.")
            return 1
        unread, differ, uncompared = [], [], []

        # 0) the reference: the loader values Supported Calibrations gives for this ECU's program
        load_supported()
        eid = ecu_profile.ecu_id_from_copies(rd(ecu_profile.ECU_ID_ADDR, 2 * ecu_profile.ECU_ID_LEN))
        ref, how, why = ecu_profile.loader_reference(eid, lambda a: rd(a, 4))
        ld = ref["loader"] if ref else {"lo": ecu_profile.LOADER_RANGE[0], "hi": ecu_profile.LOADER_RANGE[1]}
        if ref:
            _step("OK", "Reference", "%s - the %s checksum layout row (by %s): start 0x%X, Sum16 %04X" % (
                eid or "no ECU ID", ref["name"], how, ld["entry"], ld["sum16"]))
        else:
            _step("WARN", "Reference", "%s - %s, so the loader is shown but not compared" % (eid or "no ECU ID", why))

        # 1) the loader's entry point
        d = rd(0x00000000, 4)
        rv = int.from_bytes(d, "big") if d else None
        if rv is None:
            unread.append("start address"); _step("FAIL", "Start address", "could not be read")
        elif not ref:
            uncompared.append("start address")
            _step("SKIPPED", "Start address", "0x%08X - no reference to compare with" % rv)
        elif rv == ld["entry"]:
            _step("OK", "Start address", "0x%08X - the reference loader's entry point" % rv)
        else:
            differ.append("start address")
            _step("MISMATCH", "Start address", "0x%08X - the reference loader starts at 0x%08X" % (rv, ld["entry"]))

        # 2) the boot flags the loader checks at power-up
        f8000, f8080 = rd(0x00008000, 1), rd(0x00008080, 1)
        boots_app = None
        if f8000 is None or f8080 is None:
            unread.append("boot flags"); _step("FAIL", "Boot flags", "could not be read")
        else:
            boots_app, what = _boot_flags(f8000[0], f8080[0])
            _step("OK" if boots_app else "WARN", "Boot flags", "0x8000 = %02X, 0x8080 = %02X - %s" %
                  (f8000[0], f8080[0], what))

        # 3) the program-valid mark at the top of the program
        dm = rd(0x000FFF84, 4)
        magic = int.from_bytes(dm, "big") if dm else None
        if magic is None:
            unread.append("program mark"); _step("FAIL", "Program mark", "could not be read")
        elif magic == LOADER_EXP_MAGIC:
            _step("OK", "Program mark", "0x%08X - the program is marked valid" % magic)
        else:
            boots_app = False
            _step("WARN", "Program mark", "0x%08X - the program is NOT marked valid; at power-up the ECU would "
                  "start its loader" % magic)

        # 4) the loader itself: sum16 of 0x0000-0x7FFF (the flags at 0x8000-0x81FF change with every write,
        #    so they are checked above, not in the sum)
        if full:
            LO, HI = ld["lo"], ld["hi"]
            span = HI - LO + 1
            buf, addr, CH, t0 = bytearray(), LO, 0x3E, time.time()
            sys.stdout.write("  %-9s%-17s0x%05X-0x%05X ...\r" % ("", "Loader checksum", LO, HI))
            while addr <= HI:
                n = min(CH, HI - addr + 1)
                d = rd(addr, n)
                if d is None:
                    break
                buf += d; addr += n
                _report_progress(addr - LO, span, "Checking the loader", "bytes", t0)
                if (addr & 0x7FF) < CH:
                    t.request([0x3E, 0x01], timeout_ms=300)     # keep the read session open
            if addr <= HI:
                unread.append("loader")
                _step("FAIL", "Loader checksum", "the ECU stopped answering at 0x%05X (%d%% read)" %
                      (addr, 100 * (addr - LO) // span))
            else:
                s = _sum16(buf)
                if not ref:
                    uncompared.append("loader")
                    _step("SKIPPED", "Loader checksum", "0x%04X over 0x%X-0x%X - no reference to compare with" %
                          (s, LO, HI))
                elif s == ld["sum16"]:
                    _step("OK", "Loader checksum", "0x%04X - the loader is intact" % s)
                else:
                    differ.append("loader")
                    _step("MISMATCH", "Loader checksum", "0x%04X - the reference loader is 0x%04X" % (s, ld["sum16"]))
        if retries[0]:
            _step("", "Dropped replies", "%d read%s needed a second try - normal over Wi-Fi" %
                  (retries[0], "" if retries[0] == 1 else "s"))

        print("")
        if unread:
            print("Result: INCOMPLETE - the %s could not be read, so recovery is not confirmed." % " and ".join(unread))
            print("  Nothing is wrong with the ECU because of this. Run the check again.")
            rc = 1
        elif differ:
            print("Result: NOT CONFIRMED - the %s differs from the reference loader (the %s checksum layout row)."
                  % (" and ".join(differ), ref["name"]))
            print("  Either the loader has changed or that row's loader values are wrong; check them against a stock")
            print("  read of this ECU. Until then this check cannot vouch that an interrupted write would be")
            print("  recoverable.")
            rc = 2
        elif uncompared:
            print("Result: NOT CONFIRMED - Supported Calibrations gives no loader values for this ECU, so its loader")
            print("  was not compared (%s). The values found are shown above; once a stock read of this ECU" % why)
            print("  confirms them, add them to its checksum layout row (loader entry=... sum16=...).")
            if boots_app is False:
                print("  Also: at power-up the ECU would start its loader, not the program.")
            rc = 2
        elif boots_app:
            print("Result: RECOVERY READY.")
            print("  The loader is intact and the ECU starts the program normally. If a write is ever")
            print("  interrupted, the ECU starts its loader instead, and Write full recovers it.")
            rc = 0
        else:
            print("Result: LOADER INTACT, but at power-up the ECU would start its loader, not the program.")
            print("  That is expected only right after an interrupted write. Run Write full to finish it.")
            rc = 0
        print("\n(Reads only - nothing on the ECU was changed.)")
        return rc
    finally:
        try:
            diag.end_session(t)                 # back to the default session, so OBD requests answer again
        except Exception:
            pass
        try:
            t.disconnect(); t.close()
        except Exception:
            pass


# The program-valid mark the loader looks for at 0xFFF84 (the same on every program the write path handles). The
# loader's own start address and Sum16 are per program: the 'loader' clause of its checksum layout row.
LOADER_EXP_MAGIC = 0x4E4855F9


def _sum16(b):
    s = 0
    for i in range(0, (len(b) // 2) * 2, 2):
        s = (s + (b[i] << 8) + b[i + 1]) & 0xFFFF
    return s


def _boot_flags(b8000, b8080):
    """(starts the program?, plain words) for the two boot flags. The loader starts the program when
    0x8000 & (0x8080 | 0xF0) lies in 0xF0..0xFE (and the program mark is valid)."""
    gate = b8000 & (b8080 | 0xF0)
    ok = 0xF0 <= gate <= 0xFE
    origin = {0x00: "set by VQ_Flasher's last write", 0xEE: "as from the factory"}.get(b8080)
    if ok:
        return True, "%sthe ECU starts the program" % ((origin + "; ") if origin else "")
    return False, "at power-up the ECU would start its loader, not the program"


def _selftest_read_diff():
    assert read_diff_report([]) == ["IDENTICAL"]
    r = read_diff_report([(0x8080, 0x8100)])
    assert r[0].startswith("MATCH") and "boot-flag" in r[1]
    assert read_diff_report([(0x8080, 0x8081)])[0].startswith("MATCH")
    r = read_diff_report([(0x8080, 0x8100), (0x9000, 0x9002)])
    assert r[0] == "differs 0x09000-0x09001 (2 bytes)" and r[-1].startswith("Also:")
    assert read_diff_report([(0x8000, 0x8100)])[0].startswith("differs")    # spills outside the record: real
    print("  ok: a read that differs only in the boot-flag record counts as a match")


def _selftest_chip_size_note():
    """size_plan reads Supported Calibrations: ECU Size and Processor by Cal ID; the chip decides when known."""
    import tempfile
    d = tempfile.mkdtemp(prefix="vqf_size_")
    cp = os.path.join(d, ecu_profile.SUPPORTED_CSV_NAME)
    with open(cp, "w", encoding="utf-8-sig") as f:
        f.write("VQ_Flasher Supported,record_type,model_year,ECU Size,Processor,latest_rom_id,"
                "older_or_service_pns_that_flash_to_it,Checksum Layout\n"
                "Yes,checksum layout,,,,19BE2A; 9BE2B; 19BE2C,,%s\n" % ecu_profile.SELFTEST_LAYOUT_SPEC +
                "Yes,calibration,2012,1 MB,SH705828N,19BE2C,9BE2A; 9BE2B\n,calibration,2014,2 MB,,19CF7B,\n"
                ",calibration,2015,Unknown,Unknown,19CF8B,\n,calibration,2017,1.25 MB,SH725331N,19BN1A,\n")
    keep = _SUPPORTED_OVERRIDE[0]
    _SUPPORTED_OVERRIDE[0] = cp
    try:
        assert size_plan("SH705828N", "19BE2A00000")[:3] == (ecu_profile.ROM_SIZE, "the chip SH705828N", "")
        n, src, why, notes = size_plan("SH705828N", "19CF7B00000")
        assert n == ecu_profile.ROM_SIZE and "2 MB ECU" in notes[0] and "chip decides" in notes[0], notes
        assert size_plan("SH705828N", "19CF8B00000")[3] == []                 # Unknown: nothing claimed
        assert size_plan(None, "19CF7B00000")[:2] == (0x200000, "Supported Calibrations, 19CF7B")
        assert size_plan("SH725331N", None)[0] == 0x140000                    # by the exact processor text
        assert size_plan("SH725331N", "19CF8B00000")[0] == 0x140000
        assert "Fill in ECU Size" in size_plan("SH725777N", "19CF8B00000")[2]
        rows, note = ecu_profile.load_supported_cals(cp)
        assert note is None and rows[0]["processor"] == "SH705828N" and rows[0]["layout"]["proven"]
        import diag                                                           # the OBD Cal ID fallback's request
        class _Tp:
            def __init__(self, resp): self.resp = resp
            def request(self, p, timeout_ms=0): return self.resp
        assert diag.read_obd_calid(_Tp(bytes([0x49, 0x04, 0x01]) + b"19bs4a\0\0\0\0\0\0\0\0\0\0")) == "19BS4A"
        assert diag.read_obd_calid(_Tp(None)) is None and diag.read_obd_calid(_Tp(bytes([0x7F, 0x09, 0x12]))) is None
        assert size_plan(None, diag.read_obd_calid(_Tp(bytes([0x49, 0x04, 0x01]) + b"19BN1A")))[0] == 0x140000
    finally:
        _SUPPORTED_OVERRIDE[0] = keep
        import shutil
        shutil.rmtree(d, ignore_errors=True)
    assert _tagged_path(r"C:\b\19BE2A_backup_1.bin", ["INCOMPLETE"]) == r"C:\b\19BE2A_backup_1_INCOMPLETE.bin"
    assert _tagged_path("x.bin", ["CHECKSUMS_BAD", "INCOMPLETE"]) == "x_CHECKSUMS_BAD_INCOMPLETE.bin"
    assert _tagged_path("x.bin", []) == "x.bin"
    print("  ok: a read's size comes from the chip, else from ECU Size / Processor in Supported Calibrations")


def _selftest_loader_check():
    """The loader check's judgement of the boot flags and its checksum range."""
    assert _boot_flags(0xFF, 0x00) == (True, "set by VQ_Flasher's last write; the ECU starts the program")
    assert _boot_flags(0xFF, 0xEE)[0] is True and "factory" in _boot_flags(0xFF, 0xEE)[1]
    assert _boot_flags(0xFF, 0xFF)[0] is False                    # erased flags: the loader runs
    assert _boot_flags(0xFF, 0x0F)[0] is False                    # gate 0xFF: the loader runs
    assert ecu_profile.LOADER_RANGE == (0x0, 0x7FFF) and _sum16(b"\x12\x34\x00\x01") == 0x1235
    print("  ok: boot flag 00 (VQ_Flasher) and EE (factory) both start the program; loader values come from the "
          "checksum layout row")


def _selftest_live():
    """Offline checks of the live-parameter decoding: one bit out of a shared byte, the custom
    ADDR&MASK syntax, and the fine rpm word."""
    def val(key, raw_bytes):
        return _live_value(_spec_from_key(key), bytes(raw_bytes))[0]
    # 0xFFFF24A4 = 0x06 in neutral (bit 2 + its filtered copy bit 1), 0x80 = brake only, 0x86 = both
    assert val("neutral_sw", [0x06]) == 1 and val("brake_sw", [0x06]) == 0
    assert val("neutral_sw", [0x80]) == 0 and val("brake_sw", [0x80]) == 1
    assert val("neutral_sw", [0x86]) == 1 and val("brake_sw", [0x86]) == 1
    assert val("neutral_sw", [0x02]) == 0             # the filtered copy alone is not "neutral"
    assert val("pedal_released", [0x10]) == 1 and val("pedal_released", [0xEF]) == 0
    assert val("octane_flag", [0x40]) == 1 and val("octane_flag", [0xBF]) == 0
    assert val("rpm", [0x00, 0xD0]) == 650 and val("rpm", [0x02, 0x80]) == 2000
    sp = _parse_watch_specs("0xFFFF24A4&0x04, 0xFFFF24A4:1&80, 0xFFFF2838:1")
    assert [s["mask"] for s in sp] == [0x04, 0x80, None] and sp[1]["size"] == 1
    assert _live_value(sp[0], b"\x06") == (1, "0xFFFF24A4&0x4=1")
    assert _live_value(sp[1], b"\x06")[0] == 0
    assert _live_value(sp[2], b"\x03")[0] == 3
    assert _apply_mask(0x0C, 0x0C) == 3 and _apply_mask(0xAB, None) == 0xAB   # multi-bit field, no mask
    try:
        _parse_watch_specs("0xFFFF24A4&0"); raise AssertionError("mask 0 accepted")
    except ValueError:
        pass
    print("  ok: switches split out of 0xFFFF24A4, custom &mask, rpm 0xFFFF11F8")


def do_selftest():
    print("== ecu_profile ==")
    ecu_profile.selftest()
    print("== binpatch ==")
    import binpatch
    binpatch.selftest()
    print("== live parameters (bit masks, rpm) ==")
    _selftest_live()
    print("== CSV address-list catalog ==")
    _selftest_ram_csv()
    print("== live-read coalescing ==")
    _selftest_coalesce()
    print("== write gate: Supported Calibrations (ECU and file must match) ==")
    _selftest_write_gate()
    print("== after a write: cooling-fan wait ==")
    _selftest_fan_wait()
    print("== battery voltage (ECU info + write minimum) ==")
    _selftest_battery()
    print("== loader check ==")
    _selftest_loader_check()
    print("== read compared with a reference ==")
    _selftest_read_diff()
    print("== ECU size: chip and Supported Calibrations ==")
    _selftest_chip_size_note()
    print("== version + shortcut ==")
    assert re.fullmatch(r"\d+\.\d+\.\d+", APP_VERSION), APP_VERSION
    assert not os.path.exists(os.path.join(_app_dir(), "sid27_keygen_app.py"))      # removed: never validated
    for v in ("VQF_LNK", "VQF_TARGET", "VQF_ARGS", "VQF_DIR", "VQF_ICON", "VQF_ID"):
        assert ("$env:" + v) in _SHORTCUT_PS, v
    print("  ok: version %s; the shortcut script takes every path from the environment" % APP_VERSION)
    print("\nALL SELF-TESTS PASSED")
    return 0


def launch_gui():
    """Open the window (window.py). It is handed THIS module, so its buttons run the same do_*
    actions the command line does - whatever name this file was started under."""
    try:
        import tkinter  # noqa: F401
    except Exception as e:
        print("Tkinter is not available: %s" % e)
        print("Use the command-line flags instead (--help), or install a Python with Tk.")
        return 1
    import window
    return window.run(sys.modules[__name__])


# ---- progress feed for the window's progress bars ---------------------------
# The GUI sets _PROGRESS_HOOK[0] while a job runs; the read/write loops call _report_progress,
# which throttles to ~5 updates/s. Headless/CLI runs leave the hook None (their text log is
# unchanged either way).
_PROGRESS_HOOK = [None]
_PROGRESS_LAST = [0.0]


def _fmt_left(sec):
    sec = int(round(max(0, sec)))
    return ("%d min %02d s" % (sec // 60, sec % 60)) if sec >= 60 else ("%d s" % sec)


def _report_progress(done, total, what, unit, t0, scale=1):
    hook = _PROGRESS_HOOK[0]
    if hook is None or not total:
        return
    now = time.time()
    if done < total and now - _PROGRESS_LAST[0] < 0.2:
        return
    _PROGRESS_LAST[0] = now
    frac = min(1.0, float(done) / total)
    el = now - t0
    if done >= total:
        tail = "done in %s" % _fmt_left(el)
    elif done and el > 1:
        tail = "about %s left" % _fmt_left(el * (total - done) / done)
    else:
        tail = "starting"
    text = "%s: %s / %s %s  -  %.1f%%  -  %s" % (what, format(done // scale, ","),
                                               format(total // scale, ","), unit, 100.0 * frac, tail)
    try:
        hook(frac, text)
    except Exception:
        pass


# ---- after a write: the cooling fan ---------------------------------------------
# The ECU switches the radiator cooling fan on while it is being written and keeps it running
# for about 5 s after the write completes. The "key off" prompt is held back for that long.
FAN_WAIT_S = 5
FAN_NOTE = "WAIT FOR COOLING FAN OFF"


def _fan_wait(seconds=FAN_WAIT_S, sleep=time.sleep):
    """Count the fan run-on down (console line and the window's status bar) before the caller
    tells the user to switch the key off. Call it with the link already closed, so nothing more
    is sent to the ECU. Never raises: a finished write must not be reported as a failure."""
    try:
        seconds = max(0, int(seconds))
        print("  %s - leave the key ON. The fan runs during a write and for about %d s after it."
              % (FAN_NOTE, seconds))
        hook = _PROGRESS_HOOK[0]
        for left in range(seconds, 0, -1):
            text = "%s - %d s" % (FAN_NOTE, left)
            if hook is not None:
                try:
                    hook(1.0, text)
                except Exception:
                    pass
            sys.stdout.write("  %s \r" % text)           # one line, rewritten every second
            sys.stdout.flush()
            sleep(1.0)
        sys.stdout.write("\r")
        sys.stdout.flush()
    except Exception:
        pass


def _selftest_fan_wait():
    """The post-write wait really waits FAN_WAIT_S seconds and prints the note first."""
    import io
    naps, buf, old = [], io.StringIO(), sys.stdout
    sys.stdout = buf
    try:
        _fan_wait(sleep=naps.append)
    finally:
        sys.stdout = old
    out = buf.getvalue()
    assert FAN_WAIT_S == 5 and naps == [1.0] * FAN_WAIT_S, naps
    assert out.lstrip().startswith(FAN_NOTE) and out.index(FAN_NOTE) < out.index("- 5 s")
    assert all(("- %d s" % n) in out for n in range(1, FAN_WAIT_S + 1))
    print("  ok: %d s wait, '%s' shown before and during it" % (FAN_WAIT_S, FAN_NOTE))


# ---- battery voltage --------------------------------------------------------------
# The ECU's own reading only (owner, 2026-12-06: "We must use ECU voltage, not adapter voltage"):
# OBD Mode 01 PID 42, the supply voltage the running application measures. It is read once, in the
# read-only check before a write, and the write is refused when it is under the minimum (Settings;
# default 12.2 V). No reading only warns (owner, 2026-12-06): a running ECU that does not answer
# PID 42, or an ECU waiting in its loader after an interrupted write, which cannot report anything.
BATT_MIN_DEFAULT = 12.2
BATT_MIN_RANGE = (10.0, 15.0)
_BATT_MIN_OVERRIDE = [None]      # --min-volts V (command line) wins over the saved setting


def parse_batt_min(value):
    """A minimum-voltage entry -> volts (rounded to 0.01), or None when it is not a number in range."""
    try:
        v = round(float(str(value).strip().replace(",", ".").rstrip("Vv ").strip()), 2)
    except Exception:
        return None
    return v if BATT_MIN_RANGE[0] <= v <= BATT_MIN_RANGE[1] else None


def battery_min():
    """The write minimum in volts: the --min-volts override, else the saved setting, else 12.2 V."""
    for v in (_BATT_MIN_OVERRIDE[0], _load_cfg().get("battery_min_v")):
        if v is not None:
            p = parse_batt_min(v)
            if p is not None:
                return p
    return BATT_MIN_DEFAULT


def read_battery(t):
    """The ECU's battery voltage (OBD Mode 01 PID 42) on an open link, in volts, or None. Read-only."""
    import diag
    return diag.read_module_voltage(t)


def _battery_decision(volts, minimum):
    """None = the write may go ahead (at or above the minimum, or no reading - the caller warns);
    else the reason to refuse it."""
    if volts is not None and volts < minimum:
        return ("the ECU reads the battery at %.2f V, below the %.2f V minimum for a write. Connect a battery "
                "charger (or let it charge longer) and try again. The minimum is set in Settings." %
                (volts, minimum))
    return None


def _report_battery(volts, minimum, when=""):
    """Print the ECU's reading against the minimum (one line)."""
    if volts is None:
        print("    battery%s: not reported by the ECU  (%.2f V minimum)" % (when, minimum))
    else:
        print("    battery%s: %.2f V (ECU)  -  %s %.2f V minimum" %
              (when, volts, "BELOW the" if volts < minimum else "ok, at or above the", minimum))


def _selftest_battery():
    """Offline checks of the ECU battery reading, the setting and the write decision."""
    class FakeTp:
        def __init__(self, resp):
            self.resp, self.sent = resp, []

        def request(self, payload, timeout_ms=0):
            self.sent.append(list(payload))
            return self.resp
    import diag
    tp = FakeTp(bytes([0x41, 0x42, 0x31, 0x4C]))                                   # 0x314C = 12620 mV
    assert read_battery(tp) == 12.62 and tp.sent == [[0x01, 0x42]], tp.sent
    assert diag.read_module_voltage(FakeTp(bytes([0x7F, 0x01, 0x12]))) is None     # not supported
    assert diag.read_module_voltage(FakeTp(None)) is None                          # no answer (loader)
    assert diag.read_module_voltage(FakeTp(bytes([0x41, 0x42, 0x00, 0x05]))) is None   # implausible
    assert diag.read_module_voltage(FakeTp(bytes([0x41, 0x0C, 0x31, 0x4C]))) is None   # another PID's answer
    # the decision
    assert _battery_decision(12.62, 12.2) is None and _battery_decision(12.2, 12.2) is None
    assert _battery_decision(12.19, 12.2) is not None
    assert _battery_decision(None, 12.2) is None                       # no reading: warned, not refused
    # the setting
    assert BATT_MIN_DEFAULT == 12.2
    assert parse_batt_min("12.4") == 12.4 and parse_batt_min(" 12,5 V") == 12.5 and parse_batt_min(13) == 13.0
    assert parse_batt_min("9.5") is None and parse_batt_min("16") is None and parse_batt_min("abc") is None
    old = _BATT_MIN_OVERRIDE[0]
    try:
        _BATT_MIN_OVERRIDE[0] = "12.6"
        assert battery_min() == 12.6
    finally:
        _BATT_MIN_OVERRIDE[0] = old
    print("  ok: ECU voltage (PID 42), %.1f V default minimum, below it refused, no reading only warns"
          % BATT_MIN_DEFAULT)


def _gate_decision(file_id, row, supported, ecu_id, alive, full):
    """The ECU half of the Supported Calibrations gate, as a pure decision (self-tested offline).

    file_id / row : the image's ECU ID and its row in the list (the file half already passed).
    ecu_id        : the ID the ECU reported, or None.
    alive         : the ECU answered as a running application.
    full          : a FULL (calibration + program) write.
    Returns None to allow the write, else the reason to refuse it."""
    if ecu_id:
        erow = ecu_profile.match_supported(ecu_id, supported)
        if erow is None:
            return ("the ECU reports calibration %s, which is not marked writable in Supported Calibrations. "
                    "This flasher only writes ECUs whose calibration is." % ecu_id)
        if erow["cal_id"] != row["cal_id"]:
            return ("the ECU is calibration %s but this image is for %s. The image must be for the calibration "
                    "the ECU reports." % (ecu_id, file_id))
        return None
    if alive:
        return ("the ECU is running but its Cal ID could not be read, so it cannot be checked against the "
                "Supported Calibrations list.")
    if full:
        return None            # a silent ECU + a FULL write = recovery after an interrupted write
    return ("the ECU did not answer (an ECU waiting in its loader after an interrupted write cannot be read), "
            "so a calibration-only write cannot be checked against it. Use Write FULL, which writes the "
            "program too.")


def _selftest_write_gate():
    """Offline checks of the ECU half of the write gate (the file half is tested in ecu_profile)."""
    cals = [{"cal_id": "19BE2A", "description": "", "notes": ""},
            {"cal_id": "1CA60B", "description": "", "notes": ""}]
    row = cals[0]
    ok = lambda *a: _gate_decision("19BE2A00000", row, cals, *a) is None
    assert ok("19BE2A00000", True, False) and ok("19BE2A00000", True, True)      # same calibration
    assert ok("19be2a", True, False)                                           # short / lower-case ID (OBD)
    assert not ok("1CA60B00000", True, True)                                   # listed, but not the file's
    assert not ok("ZZZZZZ00000", True, True)                                   # ECU not in the list
    assert not ok(None, True, True) and not ok(None, True, False)              # running, ID unreadable
    assert ok(None, False, True)                                               # silent ECU + FULL = recovery
    assert not ok(None, False, False)                                          # silent ECU + CAL-only
    assert "supported" in supported_status("19BE2A00000", cals)
    assert "not marked writable" in supported_status("ZZZZZZ00000", cals)
    assert "marks nothing writable" in supported_status("19BE2A00000", [])
    print("  ok: ECU/file Cal ID match, unlisted ECU refused, unreadable ID refused, loader recovery (FULL only)")


def _ecu_target_check(dll, data, file_id, row, supported, full):
    """Before any write, on a short READ-ONLY link: the ECU must report the same supported calibration as
    the image, and for a calibration-only write it must also run the program the image was built for (its
    fingerprint: APP Sum16 @0x20000 + code self-test SUM/XOR @0x20404/8). Returns None when the write may go
    ahead, else the reason to refuse. Nothing is written and the loader is not entered."""
    from transport import J2534Transport
    import diag
    print("  Checking the ECU against this image (read-only) ...")
    t = J2534Transport(dll)
    try:
        t.open(); t.connect()
    except Exception as e:
        return "the link failed while checking the ECU (%s)." % e
    ecu_id, src, alive, have, hdr, volts, chip = None, "", False, None, None, None, None
    raw = None
    try:
        diag.end_session(t)                             # OBD answers only in the default session
        volts = read_battery(t)                         # the ECU's own reading (OBD Mode 01 PID 42)
        alive = volts is not None
        raw = diag.read_flash(t, ecu_profile.ECU_ID_ADDR, 2 * ecu_profile.ECU_ID_LEN)   # 0x23 in session 0xFB
        alive = alive or raw is not None
        ecu_id = ecu_profile.ecu_id_from_copies(raw)
        src = "flash 0x%04X" % ecu_profile.ECU_ID_ADDR
        if ecu_id is None:                              # OBD Mode 09 answers only from the running application
            info = diag.read_ecu_info(t)
            alive = alive or bool(info)
            obd = ecu_profile.norm_cal_id(info.get("cal_id"))
            if obd:
                ecu_id, src = obd, "OBD Mode 09"
            elif not alive:
                r = t.request([0x01, 0x00], timeout_ms=1500)
                alive = bool(r and r[0] == 0x41)
        if raw is not None:                             # session 0xFB answers: the loader's chip ID too
            chip, _ok = diag.read_chip_id(t, session=False, search=False)
        if ecu_id and not full:
            have, hdr = diag.read_program_fingerprint(t)
    except Exception as e:
        return "the link failed while checking the ECU (%s)." % e
    finally:
        try:
            t.disconnect(); t.close()
        except Exception:
            pass
    print("    ECU  : %s" % (("%s  (%s)" % (ecu_id, src)) if ecu_id else "no Cal ID read (%s)" %
                             ("the application is running" if alive else "the ECU did not answer")))
    print("    file : %s  (Supported Calibrations entry %s)" % (file_id, row["cal_id"]))
    if raw is not None:
        print("    chip : %s" % (chip or "no chip ID at 0x%05X" % ecu_profile.LOADER_ID_ADDR))
        want_chip = ecu_profile.row_write_chip(row)
        if chip != want_chip:
            return ("the ECU's loader is %s, but Supported Calibrations gives %s ECUs the processor %s."
                    % (chip or "unidentified (no chip ID at 0x%05X)" % ecu_profile.LOADER_ID_ADDR,
                       row["cal_id"], want_chip))
        size = ecu_profile.chip_flash_size(chip)
        print("    flash: %s (from the chip)" % ecu_profile.format_size(size))
        if size != len(data):
            return ("the ECU's chip holds %s, but the image is %s." %
                    (ecu_profile.format_size(size), ecu_profile.format_size(len(data))))
    bmin = battery_min()
    _report_battery(volts, bmin)
    why = _battery_decision(volts, bmin) or _gate_decision(file_id, row, supported, ecu_id, alive, full)
    if why:
        return why
    if volts is None:
        print("    WARNING: the ECU did not report its battery voltage (%s), so the %.2f V minimum could not be"
              % ("it is waiting in its loader" if not alive else "it does not answer the voltage request", bmin))
        print("    checked. Make sure the battery charger is connected.")
    if not ecu_id:
        print("    NOTE: the ECU did not answer as a running application (waiting in its loader after an")
        print("    interrupted write, or the key is off), so its calibration cannot be read. Treating this as a")
        print("    RECOVERY write: the image is calibration %s, which is in the Supported Calibrations list." % file_id)
        return None
    print("    match - the ECU and the image are both calibration %s." % row["cal_id"])
    if full:
        return None
    # A calibration-only write keeps the program already in the ECU: the image must be built for exactly it.
    if have is None:
        return ("could not read the program fingerprint from the ECU, so a calibration-only write cannot be "
                "checked against the program in it. Use Write FULL, which writes the program too.")
    want = ecu_profile.image_app_fingerprint(data, row.get("layout"))
    file_hdr = ecu_profile.format_vq_header(data)
    print("    ECU program  : %s;  %s" % (ecu_profile.format_app_fingerprint(have), hdr.replace("VQ_Patch  : ", "VQ_Patch ")))
    print("    file program : %s;  %s" % (ecu_profile.format_app_fingerprint(want), file_hdr.replace("VQ_Patch  : ", "VQ_Patch ")))
    if have != want:
        return ("the program in the ECU is not the one this image was built for (fingerprints above). Written "
                "calibration-only, its integrity signature would not match the ECU's program -> P0605 and limp "
                "mode at key-on. Use Write FULL to put this image's program on too.")
    print("    match - the ECU runs the program this image was built for.")
    return None


def do_recover(dll, firmware, log_path=None, mode="cal"):
    """Write flash via the loader's native encrypted program path (calrecover.py).

    mode="cal"  : calibration only (0x8200..0x1FFFF) via sub 0x81. The loader refuses any target
                  below 0x8200, so the loader and the program cannot be touched.
    mode="full" : calibration + program (0x8200..0xFFFFF) via sub 0x82 - needed for VQ_Patch code.
                  The loader's 0x82 erases the whole region at arm, so all of it is reprogrammed.
                  The loader (EB0-7) is still unreachable; a failed write leaves the boot flag
                  unset, so the ECU stays in its loader and can be written again.

    THE GATES, in order - each refuses before anything is changed or sent:
      1. Supported Calibrations, file half: 1 MiB, a Cal ID in the list, a proven checksum layout for it.
      2. Battery and Supported Calibrations, ECU half (read-only link): the ECU's own battery reading
         (OBD PID 42) must be at least the minimum (Settings, default 12.2 V); no reading only warns.
         Then the ECU must report the same calibration. An
         ECU that does not answer at all (in its loader) may only be given a FULL write (recovery).
         For a calibration-only write the ECU must also run the program the image was built for.
      3. The file rules (ecu_profile.prepare_write): a READ-ONLY file is written exactly as it is and
         only if every checksum and its tune-name stamp are already right; a WRITABLE file gets its
         name stamped (0x1FE00), every checksum recomputed and re-checked, and is saved over
         itself first - then written, then made read-only.

    Then: encrypted with the ROM-proven cipher, the loader's own checksum verify, the 0x8080 boot flag;
    POWER-CYCLE to boot. Preconditions: engine OFF, key ON, battery on charger, stationary."""
    from transport import J2534Transport
    import calrecover as cr
    mode = cr.MODE_FULL if str(mode).lower() in ("full", cr.MODE_FULL) else cr.MODE_CAL
    full = (mode == cr.MODE_FULL)
    _name = "FULL" if full else "CALIBRATION-ONLY"
    _nothing = "Nothing was changed and nothing was sent."
    print("  %s %s. %s" % (APP_TITLE, APP_VERSION, ecu_profile.LEGAL_SHORT))
    supported, snote, spath = load_supported()
    print("  Supported Calibrations: writable %s  (from %s)"
          % (", ".join(r["cal_id"] for r in supported) or "none", spath))
    if snote:
        print("  NOTE: %s." % snote)
    try:
        data = open(firmware, "rb").read()
        file_id, row = ecu_profile.check_image(data, supported)
    except ecu_profile.WriteRefused as e:
        print("  REFUSING TO WRITE - %s. %s" % (str(e).rstrip("."), _nothing)); return 1
    except Exception as e:
        print("  REFUSING TO WRITE - could not read the file (%s). %s" % (e, _nothing)); return 1
    why = _ecu_target_check(dll, data, file_id, row, supported, full)
    if why:
        print("  REFUSING THE %s WRITE - %s %s" % (_name, why, _nothing)); return 1
    _was_ro = ecu_profile.is_read_only(firmware)
    try:
        img = ecu_profile.prepare_write(firmware, supported, full=full, log=print)
    except ecu_profile.WriteRefused as e:
        print("  REFUSING TO WRITE - %s. %s" % (str(e).rstrip("."), _nothing)); return 1
    # offline sanity: the frames for THIS image must all validate before we open the link
    try:
        from sid27_keygen import crc16 as _crc
        assert _crc(cr.frame_prog(0x8200, img[0x8200:0x8280], mode)) == 0xF0B8
        if full:                                       # also validate an APP-range frame
            _ab = 0x44540 & ~0x7F
            assert _crc(cr.frame_prog(_ab, img[_ab:_ab + 0x80], mode)) == 0xF0B8
    except Exception as e:
        print("  offline frame validation FAILED (%s); aborting, nothing sent." % e); return 1
    _what = cr.MODES[mode]["what"]
    if full:
        print("WRITE FULL - calibration + program (EB8-15)")
        print("  source image : %s" % firmware)
        print("  Preconditions: engine OFF, key ON, battery on charger, vehicle stationary.")
        print("  The whole region is erased at arm; a failed write leaves the ECU in its loader")
        print("  (EB0-7 untouched -> it can be written again). Reprograms ~992 KB; be patient.\n")
    else:
        print("WRITE CALIBRATION - calibration-only write")
        print("  source image : %s" % firmware)
        print("  Preconditions: engine OFF, key ON, battery on charger, vehicle stationary.")
        print("  Only the calibration block (0x8200..0x1FFFF) is written; loader + program are unreachable.\n")
    t = J2534Transport(dll)
    try:
        t.open(); t.connect()
    except Exception as e:
        print("  link failed: %s  (run --probe to diagnose). %s" % (e, _nothing)); return 1
    log = []
    armed = [False]                                    # True once the loader has armed (= the erase began)

    def _progress(m):
        if str(m).startswith("armed"):
            armed[0] = True
        print("  " + m)
    written = False
    try:
        _t0w = time.time()
        cr.recover(t, img, progress=_progress, log=log, mode=mode,
                   on_block=lambda i, n: _report_progress(i, n, "Writing " + _what, "blocks", _t0w))
        written = True
        rc = 0
    except Exception as e:
        print("\n  flash error: %s" % e)
        if armed[0]:
            print("  %s was erased but the boot flag was NOT set -> the ECU stays in its loader "
                  "(reprogramming mode); EB0-7 is untouched. Power-cycle and run Write FULL "
                  "(--recover-full) with this image." % _what)
        else:
            print("  The loader never armed, so nothing was erased or written. Check: key ON, engine OFF, "
                  "battery charged - then try again.")
        rc = 1
    finally:
        try:
            t.disconnect(); t.close()
        except Exception:
            pass
    _write_log(log, log_path, "%s %s %s write source=%s" % (APP_NAME, APP_VERSION, mode.upper(), firmware))
    if written:                                        # link closed, frame log saved: now the user's part
        print("\n  %s written + checksum OK + boot flag set." % _what)
        if not _was_ro:
            ecu_profile.set_read_only(firmware)
        else:
            print("  source image was already read-only and was not edited: %s" % firmware)
        _fan_wait()                                    # the fan runs on for ~5 s: hold the key-off prompt
        print("  >>> %s, THEN POWER-CYCLE THE ECU (key off ~15s, key on). The app should boot." % FAN_NOTE)
    return rc


def _write_log(log, path, header=""):
    """Persist a captured request/response frame log to a text file."""
    if not path:
        return
    try:
        with open(path, "w") as f:
            if header:
                f.write(header.rstrip() + "\n\n")
            for req, resp in log:
                rq = " ".join("%02X" % b for b in req)
                rp = " ".join("%02X" % b for b in resp) if resp else "(no response)"
                f.write("-> %-40s <- %s\n" % (rq[:120], rp))
        print("  frame log written: %s (%d frames)" % (path, len(log)))
    except Exception as e:
        print("  (could not write log %s: %s)" % (path, e))


BOOT_RECORD = (0x8080, 0x8100)      # the loader's 128-byte boot-flag record: factory EE, 00 after a write


def read_diff_report(diffs):
    """Lines describing the differences between a read and the reference ([start, end) ranges). The boot-flag
    record at 0x08080-0x080FF is expected to differ: the loader sets it to 00 when a write finishes, while an
    image file keeps the factory EE there. No checksum covers it, so it is not counted as a real difference."""
    lo, hi = BOOT_RECORD
    boot = [(a, b) for a, b in diffs if lo <= a and b <= hi]
    real = [(a, b) for a, b in diffs if not (lo <= a and b <= hi)]
    note = ("the boot-flag record 0x%05X-0x%05X is expected to differ: files keep the factory EE, the loader sets "
            "00 after each verified write, both start the program, and a write never sends this area." % (lo, hi - 1))
    if not diffs:
        return ["IDENTICAL"]
    if not real:
        return ["MATCH - identical except the boot-flag record.", "Note: " + note]
    out = ["differs 0x%05X-0x%05X (%d bytes)" % (a, b - 1, b - a) for a, b in real[:12]]
    if len(real) > 12:
        out.append("... and %d more ranges" % (len(real) - 12))
    if boot:
        out.append("Also: " + note)
    return out


def _tagged_path(path, tags):
    """'x.bin' + ['INCOMPLETE'] -> 'x_INCOMPLETE.bin': marks a read file that must not pass for a good backup."""
    if not tags:
        return path
    base, ext = os.path.splitext(path)
    return base + "".join("_" + t for t in tags) + ext


def do_backup(dll, out_path=None, verify_path=None, log_path=None, fast=False, abort=None,
              do_diff=True):
    """NON-DESTRUCTIVE read-back (backup) via 0x23 ReadMemoryByAddress in session 0xFB (no
    security, no write, engine can stay running).

    full (default): reads the whole flash, whatever its size (see SIZING below).
    fast: reads ONLY the calibration block EB8 (0x8000-0x1FFFF) and assembles the complete image
    using a reference for the loader (0x0-0x7FFF) and the program (0x20000-0xFFFFF). ~11x fewer
    reads. The reference must hold THIS ECU's loader and program: sample reads of both are compared
    with it first, and the read is refused when they differ (do a full read instead).

    out_path: a file, a folder (the file is auto-named inside it), or None (the 'backups' folder next
    to the launcher). Auto names are '<ECU ID>_backup_<date>_<time>.bin', from the ID that was read.

    Works on any calibration that answers 0x23 in session 0xFB; one that does not is reported and
    nothing is saved. Nothing here can change the ECU.

    SIZING. The flash size comes from the chip ID in the ECU's loader when VQ_Flasher knows that chip, else
    from Supported Calibrations (the ECU Size of the ECU's Cal ID row, or of rows whose Processor is the chip
    text); with neither, nothing is read. Two read-only checks guard a wrong size: before the read, the ECU
    must answer at the last 16 bytes of that size (a size that is too big stops here, before a long read);
    after the file is saved, one read just past the end must be refused or mirror address 0 (if real data
    comes back, the flash may be bigger, and Output says the file may be incomplete)."""
    import time as _time, datetime as _dt
    from transport import J2534Transport
    SIZE = ecu_profile.ROM_SIZE                       # set from the ECU below; a calibration-only read is 1 MB only
    READ_LO, READ_HI = (0x8000, 0x20000) if fast else (0, SIZE)
    ref = None
    if verify_path and os.path.exists(verify_path):
        ref = open(verify_path, "rb").read()
    if fast and (ref is None or len(ref) != SIZE):
        print("  A calibration-only read needs a 1 MiB reference image (--verify-backup); not found. Aborting.")
        return 1
    auto_dir = None                                   # set -> the file is named after the read
    if out_path is None:
        auto_dir = os.path.join(_root_dir(), "backups")
        try:
            os.makedirs(auto_dir, exist_ok=True)
        except Exception:
            auto_dir = _root_dir()
    elif os.path.isdir(out_path):
        auto_dir = out_path
    print("%s %s - %s READ (read-only via 0x23 in session 0xFB; does not write or enter the loader)." %
          (APP_TITLE, APP_VERSION, "CALIBRATION-ONLY" if fast else "FULL-FLASH"))
    if fast:
        print("  reads EB8 0x8000-0x1FFFF from the ECU; loader + program come from %s" % verify_path)
    print("  output: %s\n" % (os.path.join(auto_dir, "<ECU ID>_backup_<date>_<time>.bin") if auto_dir else out_path))
    t = J2534Transport(dll)
    log = []
    # A healthy 0x23 read answers in tens of ms over this (USB) link; the old live
    # reader used a 400 ms timeout and never stalled. The former 2500 ms only turned
    # each transient dropped reply into a multi-second freeze, so reads use a short
    # timeout and recover by simply re-reading (see the loop below). The write/recovery
    # path keeps the long transport default for slow erase/checksum ops - not touched here.
    READ_TO = 600
    def rd(addr, n, timeout_ms=READ_TO):
        req = [0x23, (addr >> 24) & 0xFF, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF,
               (n >> 8) & 0xFF, n & 0xFF]
        r = t.request(req, timeout_ms=timeout_ms)
        log.append((bytes(req), bytes(r) if r else b""))
        if r and r[0] == 0x63:
            return bytes(r[1:1 + n])
        return None
    try:
        t.open(); t.connect()
    except Exception as e:
        print("  link failed: %s  (run --probe to diagnose)" % e); return 1
    try:
        r = t.request([0x10, 0xFB], timeout_ms=2000)
        log.append((bytes([0x10, 0xFB]), bytes(r) if r else b""))
        if not (r and r[0] == 0x50):
            print("  could not open session 0xFB (%s). Aborting." %
                  (" ".join("%02X" % b for b in r) if r else "no resp")); return 1
        # Discover the ECU's true max 0x23 read size: largest probe that comes back FULL-length.
        # (Requiring len(d)==probe is the real fix; the earlier crawl was from accepting a short
        # reply and then shrinking on every block. Do NOT assume 63 — flash reads may be larger.)
        CHUNK = None
        for probe in (0xFF0, 0x800, 0x400, 0x200, 0x100, 0x80, 0x40, 0x3F, 0x20, 0x10):
            d = rd(0, probe)
            if d is not None and len(d) == probe:
                CHUNK = probe
                break
        if CHUNK is None:
            print("  The ECU did not answer a 0x23 flash read in session 0xFB, so this calibration cannot be read "
                  "this way. Nothing was saved; nothing on the ECU was changed."); return 1
        # The chip, before anything is read: it sets the flash size. The ID block is read first; the whole loader
        # is searched only when the ID is not at its usual place.
        chip = ecu_profile.find_chip_id(rd(*ecu_profile.LOADER_BLOCK) or b"")
        if chip is None:
            got, a = bytearray(), ecu_profile.LOADER_SPAN[0]
            while a < ecu_profile.LOADER_SPAN[1]:
                d = rd(a, min(CHUNK, ecu_profile.LOADER_SPAN[1] - a))
                if not d:
                    break
                got += d
                a += len(d)
            chip = ecu_profile.find_chip_id(got)
        eid0 = ecu_profile.ecu_id_from_copies(rd(ecu_profile.ECU_ID_ADDR, 2 * ecu_profile.ECU_ID_LEN))
        SIZE, size_src, why, size_notes = size_plan(chip, eid0)
        if why:
            # Neither the chip nor the ECU ID at 0x8204 settled the size (a newer ECU may keep its ID elsewhere).
            # Ask the standard OBD Cal ID, which every ECU reports, but only in the default session: leave 0xFB,
            # ask once, then reopen 0xFB. Only on this path, so a read sized by its chip is unchanged.
            import diag
            diag.end_session(t)
            obd_id = diag.read_obd_calid(t)
            log.append((bytes([0x09, 0x04]), obd_id.encode() if obd_id else b""))
            r = t.request([0x10, 0xFB], timeout_ms=2000)
            log.append((bytes([0x10, 0xFB]), bytes(r) if r else b""))
            if not (r and r[0] == 0x50):
                print("  could not reopen session 0xFB after asking the OBD Cal ID. Nothing was saved; nothing on "
                      "the ECU was changed."); return 1
            print("  ECU ID at 0x%04X: %s; OBD Cal ID: %s" % (ecu_profile.ECU_ID_ADDR, eid0 or "not readable",
                                                              obd_id or "not reported"))
            if obd_id and obd_id != ecu_profile.norm_cal_id(eid0):
                SIZE, size_src, why, size_notes = size_plan(chip, obd_id)
                eid0 = eid0 or obd_id
        note = ecu_profile.chip_note(chip, ecu_profile.match_supported(eid0, load_supported()[0]))
        print("  chip: %s%s" % (chip or "(none found in the loader)", ("  - NOTE: " + note) if note else ""))
        if why:
            print("  REFUSING TO READ - %s. Nothing was saved; nothing on the ECU was changed." % why); return 1
        print("  flash: %s (from %s)" % (ecu_profile.format_size(SIZE), size_src))
        for n in size_notes:
            print("  NOTE: %s." % n)
        if fast and SIZE != ecu_profile.ROM_SIZE:
            print("  A calibration-only read is for 1 MB ECUs only; this one holds %s. Do a full read. Nothing was "
                  "saved." % ecu_profile.format_size(SIZE)); return 1
        # Confirm the size on the ECU before a long read: it must answer at the last 16 bytes of it.
        tail = rd(SIZE - 16, 16)
        if tail is None or len(tail) != 16:
            print("  REFUSING TO READ - the ECU does not answer at 0x%05X, the last bytes of the %s it should hold "
                  "(size from %s), so that size is wrong. Correct ECU Size / Processor in Supported Calibrations. "
                  "Nothing was saved; nothing on the ECU was changed." %
                  (SIZE - 16, ecu_profile.format_size(SIZE), size_src)); return 1
        if not fast:
            READ_HI = SIZE
        if fast:
            # The assembled image takes its loader and program from the reference, so the reference must
            # hold THIS ECU's: compare the reset vectors, the loader ID and the program fingerprint.
            for a, n, what in ((0x0000, 0x40, "loader (reset vectors)"), (0x50B4, 0x10, "loader ID"),
                               (0x20000, 2, "program checksum"),
                               (ecu_profile.CODETEST_SUM_ADDR, 8, "program self-test words")):
                d = rd(a, n)
                if d is None or len(d) != n:
                    print("  could not read the %s @0x%05X to check the reference; aborting (do a full read)."
                          % (what, a)); return 1
                if d != ref[a:a + n]:
                    print("  REFERENCE MISMATCH - the %s @0x%05X in the ECU differs from the reference image, so the "
                          "reference is not this ECU's loader + program and a calibration-only read would assemble "
                          "a wrong image. Nothing was saved. Do a full read instead." % (what, a)); return 1
            print("  reference check OK: the ECU's loader and program match the reference image.")
        span = READ_HI - READ_LO
        nreads = (span + CHUNK - 1) // CHUNK
        print("  0x23 max read = %d bytes -> %d reads for %d KiB" % (CHUNK, nreads, span // 1024))
        buf = bytearray()
        addr = READ_LO
        t0 = _time.time()
        nstall = 0            # reads that needed a same-size re-read (transient dropped reply)
        nshrink = 0           # reads that had to fall back to a smaller chunk (genuine refusal)
        blocks = []           # (address, length, needed a retry): retried blocks are verified after the read
        while addr < READ_HI:
            if abort and abort():
                print("\n  aborted by user at 0x%05X (no file written)." % addr)
                return 2
            n = min(CHUNK, READ_HI - addr)
            d = None
            retried = False
            for attempt in range(5):             # transient misses recover on a same-size re-read
                r = rd(addr, n)
                if r is not None and len(r) == n:
                    d = r
                    if attempt:
                        nstall += 1
                        retried = True
                    break
            if d is None:                        # last resort: a genuine size refusal -> shrink
                cn = n // 2
                while cn >= 1:
                    r = rd(addr, cn)
                    if r is not None and len(r) == cn:
                        d = r; nshrink += 1; retried = True; break
                    cn //= 2
            if d is None:
                print("\n  read FAILED @0x%05X after 5 re-reads + chunk-shrink; aborting." % addr)
                return 1
            blocks.append((addr, len(d), retried))
            buf += d; addr += len(d)
            done = addr - READ_LO
            if (done % (CHUNK * 8)) < CHUNK:
                el = _time.time() - t0
                rate = done / el / 1024 if el > 0 else 0
                eta = (span - done) / (done / el) if done and el > 0 else 0
                _report_progress(done, span, "Reading", "KiB", t0, scale=1024)
                sys.stdout.write("\r  %5.1f%%  (0x%05X)  %4.0f KiB/s  ETA %3.0fs   " %
                                 (100.0 * done / span, addr, rate, eta))
                sys.stdout.flush()
            if (done & 0x7FFF) < CHUNK:
                t.request([0x3E, 0x01], timeout_ms=300)   # keep session alive
        _report_progress(span, span, "Reading", "KiB", t0, scale=1024)
        print("\r  100.0%%  (0x%05X)  read %d KiB in %.0fs   (%d slow re-reads, %d shrinks)      " %
              (addr, span // 1024, _time.time() - t0, nstall, nshrink))
        # Verify the blocks that needed a retry, and the block after each. A reply to 0x23 does not repeat its
        # address, so a reply that came back after its request had timed out could have been taken as the answer
        # to the NEXT request: wrong bytes, right length. Each such block is read again; if the two differ, a
        # third read decides (two of three must agree), and three different answers mean nothing is saved.
        check = set()
        for i, (_a, _n, rt) in enumerate(blocks):
            if rt:
                check.update((i, i + 1))
        check = sorted(i for i in check if i < len(blocks))
        def reread(a, n):
            for _k in range(5):
                r = rd(a, n)
                if r is not None and len(r) == n:
                    return bytes(r)
            return None
        nfixed = 0
        for i in check:
            a, n, _rt = blocks[i]
            off = a - READ_LO
            kept = bytes(buf[off:off + n])
            again = reread(a, n)
            if again == kept:
                continue
            third = reread(a, n)
            if again is not None and third == again:
                buf[off:off + n] = again; nfixed += 1
            elif third != kept:
                print("  read FAILED - the ECU gave different data at 0x%05X on three reads, so this read cannot be "
                      "trusted. Nothing was saved; nothing on the ECU was changed. Try again." % a); return 1
        if check:
            print("  verified: %d block(s) that needed a retry, and the block after each, were read again: %s." %
                  (len(check), ("%d corrected (a late reply had been taken for the next block)" % nfixed)
                   if nfixed else "all matched"))
        # assemble the image (fast mode fills loader+app from the trusted reference)
        if fast:
            image = bytearray(ref)
            image[READ_LO:READ_HI] = buf
        else:
            image = buf
        ecu_id = ecu_profile.image_ecu_id(image)
        name_id = ecu_id or eid0                      # eid0 may be the OBD Cal ID when 0x8204 holds none
        if auto_dir:                                  # name the file after the ECU that was read
            tag = "".join(c for c in (name_id or "") if c.isalnum()) or "ECU"
            out_path = os.path.join(auto_dir, "%s_backup_%s.bin" %
                                    (tag, _dt.datetime.now().strftime("%Y%m%d_%H%M%S")))
        # The image's own checksums, by the checksum layout in Supported Calibrations that fits it: a good read has
        # them all valid (the ECU checks them itself). A mismatch means the read, the reference (calibration-only)
        # or the ECU's flash is wrong.
        warns, tags = [], []
        load_supported()                              # its checksum layouts are the ones used here
        layout, how, lnote = ecu_profile.layout_for(bytes(image))
        if layout:
            rows = ecu_profile.all_checksum_rows(image, layout)
            bad = [r["name"] for r in rows if not r["ok"]]
            if not bad:
                print("  checksums: all %d valid (%s layout) - the file agrees with itself." % (len(rows), layout["name"]))
                if how == "fingerprint":
                    print("  note: no checksum layout row lists %s, but the %s layout fits this program and this "
                          "read passes it, so %s can be added to that row's latest_rom_id." % (
                              (ecu_profile.norm_cal_id(name_id or "")[:6] or "this Cal ID"), layout["name"],
                              (ecu_profile.norm_cal_id(name_id or "")[:6] or "its Cal ID")))
            else:
                print("  WARNING: %d of %d checksums do not match (%s, %s layout). %s" % (
                      len(bad), len(rows), ", ".join(bad), layout["name"],
                      "The reference's loader or program is probably not this ECU's: do a full read." if fast else
                      "Either this read or the ECU's flash is wrong: keep the file, but do not rely on it as a "
                      "backup until a second read matches it."))
                warns.append("%d of %d checksums do not match" % (len(bad), len(rows)))
                tags.append("CHECKSUMS_BAD")
        else:
            print("  checksums: not checked - %s. Settings > Checksum layouts > Find in a file can look for them."
                  % lnote)
        out_path = _tagged_path(out_path, tags)
        # Save safely: write a .part file and rename it only once complete, so a failed write leaves no partial .bin.
        part = out_path + ".part"
        try:
            with open(part, "wb") as f:
                f.write(image)
            os.replace(part, out_path)
        except Exception as e:
            try:
                os.remove(part)
            except OSError:
                pass
            print("  SAVE FAILED - %s. No file was left behind; nothing on the ECU was changed." % e); return 1
        import hashlib as _hl
        print("  saved: %s" % out_path)
        print("  %d bytes, sha1 %s%s" % (len(image), _hl.sha1(image).hexdigest(),
              "  (EB8 read from ECU; loader + program from reference)" if fast else ""))
        print("  ECU ID    : %s" % (ecu_id or "(none readable at 0x%04X%s)" % (
            ecu_profile.ECU_ID_ADDR, ("; OBD Cal ID " + eid0) if eid0 else "")))
        print("  Write gate: %s" % supported_status(name_id))
        if not fast:
            # One read just past the end: refused (or a mirror of address 0) confirms the size. Real data means
            # the flash may be bigger than the size used, so the file may be incomplete. Sent after saving.
            past = rd(SIZE, 16)
            if not past:
                print("  end of flash: confirmed - the ECU refuses a read at 0x%05X." % SIZE)
            elif bytes(past) == bytes(image[:len(past)]):
                print("  end of flash: confirmed - 0x%05X mirrors address 0." % SIZE)
            else:
                print("  WARNING: the ECU also answers a read at 0x%05X, past the %s used (from %s). Its flash may "
                      "be bigger, so this file may be INCOMPLETE. %s" % (SIZE, ecu_profile.format_size(SIZE), size_src,
                      "The chip text may not name the real chip; do not rely on this file as a full backup."
                      if size_src.startswith("the chip") else
                      "Check ECU Size / Processor in Supported Calibrations before relying on it."))
                warns.append("the ECU answers past %s, so this file may be incomplete" % ecu_profile.format_size(SIZE))
                new = _tagged_path(out_path, ["INCOMPLETE"])
                try:
                    os.replace(out_path, new)
                    out_path = new
                    print("  renamed: %s" % out_path)
                except OSError as e:
                    print("  could not rename the file to mark it INCOMPLETE (%s)." % e)
        _emit("read", path=out_path, ecu_id=name_id, size=len(image), warn="; ".join(warns))
        print("  " + ecu_profile.format_tuneinfo(ecu_profile.tuneinfo_read(image), ecu_profile.TUNE_ON_ECU))
        print("  " + ecu_profile.format_vq_header(image))
        if ref is not None and do_diff and len(ref) != len(image):
            print("  vs %s: not compared - it is %s, this read is %s." %
                  (verify_path, ecu_profile.format_size(len(ref)), ecu_profile.format_size(len(image))))
        elif ref is not None and do_diff:
            buf = image            # verify the assembled image
            diffs = []
            i = 0
            while i < min(len(ref), len(buf)):
                if ref[i] != buf[i]:
                    j = i
                    while j < min(len(ref), len(buf)) and ref[j] != buf[j]:
                        j += 1
                    diffs.append((i, j))
                    i = j
                else:
                    i += 1
            print("  vs %s:" % verify_path)
            for line in read_diff_report(diffs):
                print("    " + line)
        rc = 0
    except Exception as e:
        print("\n  read error: %s" % e); rc = 1
    finally:
        try:
            import diag
            diag.end_session(t)               # leave the ECU in its default session (OBD answers again)
        except Exception:
            pass
        try:
            t.disconnect(); t.close()
        except Exception:
            pass
    _write_log(log, log_path, "%s %s flash read via 0x23 (session 0xFB)" % (APP_NAME, APP_VERSION))
    return rc


# ---- friendly diagnostics (OBD/UDS) ----------------------------------------

def _with_link(dll, fn):
    """Open the CAN link, run fn(tp), always close. Returns fn's value or 1 on link failure."""
    from transport import J2534Transport
    t = J2534Transport(dll)
    try:
        t.open(); t.connect()
    except Exception as e:
        print("  link failed: %s  (run a link test / --probe to diagnose)" % e); return 1
    try:
        import diag
        diag.end_session(t)      # OBD services answer only in the default session; an earlier job may have left 0xFB
        return fn(t)
    except Exception as e:
        print("  error: %s" % e); return 1
    finally:
        try:
            t.disconnect(); t.close()
        except Exception:
            pass

def _vin_run(t):
    import diag
    vin = diag.read_vin(t)
    _emit("identity", vin=vin or "")
    if vin:
        print("  VIN: %s" % vin)       # owner's own vehicle; shown locally only
        return 0
    print("  VIN not returned. The engine/app must be running (key on). If it just booted,")
    print("  give it a moment and retry.")
    return 1


def _ecu_info_run(t):
    import diag
    none = "(none)"
    info = diag.read_ecu_info(t)
    print("  ECU name  : %s" % (info.get("ecu_name") or none))
    print("  Cal ID    : %s" % (info.get("cal_id") or none))
    print("  CVN       : %s" % (info.get("cvn") or none))
    # OBD requests first: the flash reads below open session 0xFB, where the ECU stops answering them
    batt = read_battery(t)
    batt_why = ("not supported by this ECU" if batt is None and diag.pid_supported(t, 0x42) is False
                else "not reported by the ECU")
    cf = diag.read_flash_calid(t)
    print("  ECU ID @0x8204 : %s" % (cf if cf else none if cf == "" else "(could not read)"))
    chip, chip_ok = diag.read_chip_id(t, session=False)
    print("  Chip      : %s" % (chip if chip else "(none found in the loader)" if chip_ok else "(could not read)"))
    # the write gate goes by the flash ID when both copies agree, else by the OBD Cal ID
    gate_id = cf if (cf and "/" not in cf) else info.get("cal_id")
    supported = load_supported()[0]
    chip_n = ecu_profile.chip_note(chip, ecu_profile.match_supported(gate_id, supported) if gate_id else None)
    if chip_n:
        print("  NOTE: %s." % chip_n)
    status = supported_status(gate_id, supported) if gate_id else "unknown - no Cal ID could be read"
    print("  Write gate: %s" % status)
    flash_n, flash_src, flash_why, flash_notes = size_plan(chip, gate_id)
    print("  Flash     : %s" % (("%s (from %s)" % (ecu_profile.format_size(flash_n), flash_src)) if flash_n else
                                "unknown - %s" % flash_why))
    for n in flash_notes:
        print("  NOTE: %s." % n)
    size_note = "; ".join(flash_notes)
    img, ok_hdr, ok_ti = diag.read_patch_info_image(t)
    tune = (ecu_profile.format_tuneinfo(ecu_profile.tuneinfo_read(img), ecu_profile.TUNE_ON_ECU) if ok_ti else
            "%s : (could not read 0x%05X from the ECU)" % (ecu_profile.TUNE_ON_ECU, ecu_profile.TUNEINFO_ADDR))
    vqp = (ecu_profile.format_vq_header(img) if ok_hdr else
           "VQ_Patch  : (could not read the header 0x%05X from the ECU)" % ecu_profile.VQP_HDR_ADDR)
    print("  " + tune)
    print("  " + vqp)
    diag.end_session(t)                    # back to the default session, so trouble codes etc. answer next
    bmin = battery_min()
    print("  Battery   : %s" % (("%.2f V (ECU)" % batt) if batt is not None else "(%s)" % batt_why))
    if batt is not None and batt < bmin:
        print("  NOTE: the battery is below the %.2f V minimum for a write - connect a charger before writing." % bmin)
    _emit("identity", ecu_name=info.get("ecu_name") or "", cal_id=info.get("cal_id") or "",
          cvn=info.get("cvn") or "", ecu_id=(cf if cf else "" if cf == "" else None), chip=chip or "",
          flash=(ecu_profile.format_size(flash_n) if flash_n else ""), size_note=size_note,
          supported=bool(gate_id and ecu_profile.match_supported(gate_id, supported)), gate=status,
          tune=tune.split(":", 1)[1].strip(), vq_patch=vqp.split(":", 1)[1].strip(),
          battery=batt, battery_min=bmin, battery_why=batt_why)
    return 0


def _dtc_run(t):
    import diag
    d = diag.read_dtcs(t)
    responded = False
    for name in ("stored", "pending", "permanent"):
        entry = d.get(name)
        if entry is None:
            continue
        responded = True
        codes = entry["codes"]
        print("  %-10s: %s" % (name, ", ".join(codes) if codes else "none"))
        # raw response bytes, so a code can be cross-checked against another scan tool
        print("  %-10s  raw: %s" % ("", entry["raw"]))
    if not responded:
        print("  The ECU did not answer the trouble-code requests (key on?).")
    _emit("dtc", responded=responded,
          **{name: (d[name]["codes"] if d.get(name) else None) for name in ("stored", "pending", "permanent")})
    return 0 if responded else 1


def do_find_checksums(path, log=print):
    """Find where a .bin keeps its checksums (no hardware): which checksum layout in Supported Calibrations fits it,
    and a Checksum Layout cell for the checks a search of the file finds. Returns 0 when it found a usable one."""
    load_supported()
    try:
        data = open(path, "rb").read()
    except OSError as e:
        log("Could not read %s (%s)." % (path, e))
        return 1
    log("Checksums of %s  (%s, Cal ID %s)" % (os.path.basename(path), ecu_profile.format_size(len(data)),
                                              ecu_profile.image_ecu_id(data) or "not readable"))
    layout, how, note = ecu_profile.layout_for(data)
    if layout:
        rows = ecu_profile.all_checksum_rows(data, layout)
        bad = [r["name"] for r in rows if not r["ok"]]
        log("  Supported Calibrations: the %s layout fits it (by %s; %s); %s." % (
            layout["name"], how, "marked Yes" if layout["proven"] else "not marked Yes",
            ("all %d checks valid" % len(rows)) if not bad else "%d of %d checks wrong: %s" % (len(bad), len(rows),
                                                                                              ", ".join(bad))))
    else:
        log("  Supported Calibrations: %s." % note)
    found, lines = ecu_profile.find_checksum_layout(data)
    log("  Search of the file:")
    for ln in lines:
        log("    " + ln)
    if not found:
        log("  No usable layout was found: its checks are of a kind VQ_Flasher does not search for, or this file's "
            "checksums are wrong. Use a stock read of the ECU.")
        return 1
    log("  Checksum Layout cell (every check in it is valid on this file):")
    log("    " + ecu_profile.format_layout(found))
    key = lambda l: (sorted(l["match"]), sorted((c["kind"], c["at"], str(c["lo"]), str(c["hi"]), sorted(c["skip"]))
                                                for c in l["checks"]), l.get("loader"))
    if layout and key(layout) == key(found):
        log("  It is the same as the %s layout row in Supported Calibrations%s." % (
            layout["name"], "" if layout["proven"] else ", which is not marked Yes yet: confirm its checks in the "
            "program first"))
        return 0
    log("  To use it, add a 'checksum layout' row to Supported Calibrations: this cell in Checksum Layout, the Cal ID "
        "in latest_rom_id. Before marking that row Yes, confirm each check in the program (the routine that reads "
        "its stored word). The search finds only the kinds VQ_Flasher knows, so a check of another kind would be "
        "missed, and a write would then set a trouble code at key-on.")
    return 0


def do_vin(dll):
    return _with_link(dll, _vin_run)


def do_ecu_info(dll):
    return _with_link(dll, _ecu_info_run)


def do_dtc(dll):
    return _with_link(dll, _dtc_run)


def do_identity(dll):
    """VIN + ECU info on one link (the window's 'Read identity')."""
    def run(t):
        a = _vin_run(t)
        b = _ecu_info_run(t)
        return a or b
    return _with_link(dll, run)


def do_read_all(dll):
    """VIN + ECU info + trouble codes on one link (the ECU page's 'ECU Info')."""
    def run(t):
        a = _vin_run(t)
        b = _ecu_info_run(t)
        print("")
        c = _dtc_run(t)
        return a or b or c
    return _with_link(dll, run)


def do_clear_dtc(dll):
    import diag
    def run(t):
        ok = diag.clear_dtcs(t)
        print("  Trouble codes cleared." if ok else
              "  Clear refused (NRC). Try key-on/engine-off, or retry after it idles.")
        if ok:
            _emit("dtc", responded=True, stored=[], pending=[], permanent=None, cleared=True)
        return 0 if ok else 1
    return _with_link(dll, run)


# ----------------------------------------------------------------------------
# Live-data parameter catalogue: confirmed ECU RAM variables read live via 0x23.
# Each entry: (key, label, group, addr, size_bytes, signed, conv(raw)->value, unit).
# Only signals with a confirmed address AND accurate scaling/units are listed, so every
# value reads properly. Parameters whose scaling was only estimated, provisional or dead
# were removed (2026-11-27 cleanup): intake air-charge (est mg/cyl), modeled torque
# (provisional Nm), drive-force demand (cal-gated off, reads 0), the 0xFFFF2AFC deviation,
# rear O2 (read flat/dead on the drive), base/trim ignition, octane-learn, and the undecoded
# transfer-case/pedal-map state bytes. "Gear (computed)" is derived (see DERIVED_PARAMS),
# not a RAM read. Stored DTCs are read via the Read DTCs button (UDS decode in diag.py).
# ----------------------------------------------------------------------------
RPM_ADDR = 0xFFFF11F8        # engine speed u16, rpm = raw * 3.125 (also feeds the computed gear)
LIVE_PARAMS = [
    # Engine
    # Engine speed: the fine u16 copy (3.125 rpm steps; live-matched to the x25 byte 2026-12-04, the VQ_Patch
    # rpm source). Replaces the coarse x50 byte 0xFFFF11F0 (2026-12-05).
    ("rpm",          "Engine RPM",             "Engine",       RPM_ADDR,   2, False, lambda v: int(round(v * 3.125)), "rpm"),
    ("veh_speed",    "Vehicle speed",          "Engine",       0xFFFF110E, 2, False, lambda v: v * 0.1,          "km/h"),
    # Temps
    ("coolant_C",    "Coolant temp",           "Temps",        0xFFFF1097, 1, False, lambda v: v - 50,           "C"),
    # Electrical. The byte OBD PID 42 reports: the CAN mode-01 handler (0xDFBAA) sends it as raw * 80 mV
    # (pointer @0xE0CBC = 0xFFFF11C5). PID 42 ground truth 12.96 V = raw 162. Read here through 0x23, so it
    # logs in the same sweep as everything else (PID 42 itself answers only in the default session).
    ("battery_v",    "Battery voltage",        "Electrical",   0xFFFF11C5, 1, False, lambda v: v * 0.08,         "V"),
    # Load / Air
    ("load_pct",     "Engine load",            "Load / Air",   0xFFFF1044, 1, False, lambda v: v * 0.78125,      "%"),
    ("maf_airflow",  "MAF airflow",            "Load / Air",   0xFFFF1066, 2, False, lambda v: v / 175.0,        "g/s"),
    ("throttle_pos", "Throttle plate (TPS)",   "Load / Air",   0xFFFF109D, 1, False, lambda v: v * 100.0 / 255,  "%"),
    # Throttle request: 0xFFFF3AA0 = 0xFFFF4446 x 0x505B >> 16, the same constant that makes the TPS byte
    # 0xFFFF109D. 0xFFFF4446 is the angle for the driver's torque-request area alone (the base idle area is added
    # only in the commanded angle 0xFFFF4444), and TPS counts from the base throttle angle 0xFFFF2A14, so at steady
    # throttle the two read close (scale an estimate until RAMLOG item 24; analysis sec 2be add. 2, 2bf). It replaced "Throttle target (cmd)" 0xFFFF11C0 on
    # 2026-12-07: that byte is only a delayed TPS sample (the ECU's throttle-change detector), not a command.
    ("thr_request",  "Throttle request (est.)", "Load / Air",  0xFFFF3AA0, 1, False, lambda v: v * 100.0 / 255,  "%"),
    # Ignition
    ("timing_adv",   "Ignition advance",       "Ignition",     0xFFFF1210, 1, True,  lambda v: v,                "degBTDC"),
    # Knock
    ("octane_flag",  "Regular-fuel flag",      "Knock",        0xFFFF24B9, 1, False, None,                       "0/1", 0x40),
    ("knock_count",  "Knock events/cycle",     "Knock",        0xFFFF2182, 1, False, lambda v: v,                "ct"),
    # Idle
    ("idle_tgt_base","Idle target (base)",     "Idle",         0xFFFF1725, 1, False, lambda v: v * 12.5,         "rpm"),
    # Cam (VQ40 intake CVTC). Commanded target from IntakeCam_Target map (0xD22E2 -> 0xFFFF1C6E),
    # data 128..198 = 0..35 deg advance; (raw-128)*0.5. (analysis sec 2a, map 0xAF71)
    ("cam_intake_tgt","Intake cam target",     "Cam",          0xFFFF1C6E, 1, False, lambda v: (v - 128) * 0.5,  "deg"),
    # Driver / DBW. accel_demand (0xFFFF1240) = the THROTTLE-ANGLE REQUEST after the pedal curves: Pedal_ThrottleMap
    # stores the curve value (0.1 deg) x 727 / 800, so 1 count = 80/727 = 0.110 deg (727 = the 80 deg maximum opening).
    # It is NOT a torque: the old 'x0.5 Nm, max 727 = 363.5 Nm' reading (2026-11-27) was that ceiling (analysis 2bj).
    # The modeled torque (0xFFFF2456), drive-force demand (0xFFFF19AE, cal-gated off) and 0xFFFF2AFC deviation were
    # removed: their absolute Nm/N scaling is provisional/dead, not accurate enough to display.
    ("pedal",        "Accelerator pedal",      "Driver / DBW", 0xFFFF27DC, 2, False, lambda v: v * 0.1,          "deg"),
    ("accel_demand", "Throttle-angle request", "Driver / DBW", 0xFFFF1240, 2, False, lambda v: v * 80 / 727,     "deg"),
    # Switches. The ECU keeps several switches in one byte, so each one is its own parameter with a bit
    # mask: the byte is read once per sample and every parameter takes only its own bit (0/1).
    # 0xFFFF24A4 = pin 101 stop-lamp switch (bit 7) and pin 102 neutral switch (bit 2), live-confirmed
    # 2026-12-04; 0xFFFF24AB bit 4 = pedal released (per-tick snapshot).
    ("neutral_sw",   "Neutral switch",         "Switches",     0xFFFF24A4, 1, False, None,                       "0/1", 0x04),
    ("brake_sw",     "Brake switch",           "Switches",     0xFFFF24A4, 1, False, None,                       "0/1", 0x80),
    ("pedal_released","Pedal released",       "Switches",     0xFFFF24AB, 1, False, None,                       "0/1", 0x10),
    # C6AC pedal-curve crossfade diagnostics (added 2026-11-27 to confirm the ~32 km/h transition).
    # 0xFFFF10E2 = vehicle-speed input to the C6AC Y axis; the table crossfades pedal curve A 0x101B8
    # (soft) -> B 0x101D8 (linear) across 28-38 km/h. 0xFFFF30E4 = the (flat) position X-axis input.
    # 0xFFFF36B6 = the resolved crossfade weight (0x8000 = 1.0 = full linear B). Watch the weight ramp
    # 0 -> 1 as speed crosses ~32 to see C6AC act on the pedal->demand curve. (analysis sec on 0xC6AC)
    ("c6ac_spd_in",  "C6AC speed in (Y)",      "Driver / DBW", 0xFFFF10E2, 2, False, lambda v: v * 0.1,          "km/h"),
    ("c6ac_pos_in",  "C6AC position in (X)",   "Driver / DBW", 0xFFFF30E4, 1, False, lambda v: v * 100.0 / 255,  "%"),
    ("c6ac_weight",  "C6AC crossfade weight",  "Driver / DBW", 0xFFFF36B6, 2, False, lambda v: v / 32768.0,      "x(1=lin)"),
    # Fuel. afr_cmd = COMMANDED air/fuel target from the power-enrichment multiplier 0xFFFF2328 (0x4000=1.0
    # =stoich 14.7); AFR = 14.7*16384/raw. The MEASURED air/fuel per bank is NOT in 0x23 RAM - it is read
    # over OBD mode-01 (front A/F PID 0x24/0x28 lambda, rear O2 0x15/0x19 V) via the Measured AFR button
    # (default session), confirmed live 2026-11-26. The trims below show the closed-loop correction.
    ("afr_cmd",      "Commanded AFR (target)", "Fuel",         0xFFFF2328, 2, False, lambda v: min(14.7 * 16384 / v, 20.0) if v else 0.0, "AFR"),
    # MEASURED air/fuel per bank, read from RAM via 0x23 (traced from the CAN OBD mode-01 handler
    # 0xDFBAA, which sets GBR = *0xDFD10 = 0xFFFF444E). PID 0x24 reads @(0,gbr), PID 0x28 @(2,gbr).
    # AFR = raw/500 (lambda = raw/7350; warm idle raw ~7350). Rear = post-cat O2 (V=raw*0.01).
    # Addresses corrected 2026-11-27 (old 0xFFFF1012/1014/11C8/11C9 read garbage - wrong GBR base).
    ("afr_b1",       "AFR bank1 (measured)",   "Fuel",         0xFFFF444E, 2, False, lambda v: min(v / 500.0, 20.0), "AFR"),
    ("afr_b2",       "AFR bank2 (measured)",   "Fuel",         0xFFFF4450, 2, False, lambda v: min(v / 500.0, 20.0), "AFR"),
    ("stft_pct",     "Short fuel trim",        "Fuel",         0xFFFF231C, 2, False, lambda v: v / 256.0 - 100,  "%"),
    ("ltft_pct",     "Long fuel trim",         "Fuel",         0xFFFF2344, 2, False, lambda v: v / 256.0 - 100,  "%"),
    # Drivetrain. Transfer-case position, decoded to text - owner-confirmed live while shifting the case
    # (analysis sec 2ap): raw 2 = 2HI, 1 = 4HI, 3 = 4LO.
    ("transfer_case","Transfer case",          "Drivetrain",   0xFFFF2838, 1, False,
     lambda v: {2: "2HI", 1: "4HI", 3: "4LO"}.get(v, "?(%d)" % v),                      ""),
    # Removed (not fully defined with accurate scaling): rear O2 0xFFFF4630/4A60 (read ~0.2 V flat / dead on
    # the 2026-11-27 drive) and the pedal-map select flag 0xFFFF2500 (undecoded raw byte).
]
LIVE_BY_KEY = {p[0]: p for p in LIVE_PARAMS}

# Current gear is COMPUTED, not stored (manual transmission reads the VSS directly). It is derived from
# engine rpm / road speed using the rpm-per-km/h each gear showed on the 2026-11-27 drive (tyre-specific,
# 6MT ratios x final 3.692). Appended to the UI/selection lists; it reads no RAM address.
DERIVED_PARAMS = [("gear", "Gear (computed)", "Engine", None, 0, False, None, "")]
LIVE_ALL = LIVE_PARAMS + DERIVED_PARAMS

# What each built-in parameter is, in plain words - the Logger shows it when the pointer rests on
# the parameter. No addresses or bit numbers here, and no figure the tune can change (a limit, a
# threshold, a target, a time): say "set in the tune" instead, so the text stays true after a
# retune. (A parameter-list CSV carries its own text in its Description column; this is for the
# built-in fallback list only.)
LIVE_DESC = {
    "rpm": "Engine speed, in rpm, in steps of about 3 rpm: the finest reading the ECU keeps.",
    "veh_speed": "Road speed, in km/h, in steps of 0.1: the finest reading the ECU keeps.",
    "gear": "The gear in use, 1 to 6, worked out from engine speed against road speed; in 4LO the "
            "low range is allowed for. Shows - at a standstill, with the clutch down, or between gears.",
    "coolant_C": "Engine coolant temperature, in degrees C.",
    "battery_v": "The battery voltage as the ECU measures it at its own supply, in volts, in steps of 0.08 V. "
                 "It is the same reading a scan tool gets, and the one VQ_Flasher checks before a write. "
                 "Higher with the engine running, while the alternator charges.",
    "load_pct": "Engine load, in percent: how full the cylinders are being filled with air. Low at idle "
                "and on a coast, highest at full throttle.",
    "maf_airflow": "Air entering the engine as measured by the mass airflow sensor, in grams per second. "
                   "About 4 g/s at a warm idle, rising with revs and throttle.",
    "throttle_pos": "How far the throttle plate is actually open, in percent, from the throttle position "
                    "sensor.",
    "thr_request": "How far the ECU is opening the throttle for the driver's request, in percent on the same "
                   "scale as the throttle plate reading (an estimate). Like that reading it leaves out the base "
                   "idle opening, so with the throttle steady the two should read about the same.",
    "timing_adv": "The final spark timing, in degrees before top dead centre, after knock control and "
                  "every other correction. Higher = earlier spark.",
    "octane_flag": "1 = the ECU has judged the fuel to be low octane and is using its regular-fuel spark "
                   "trim. 0 = normal timing.",
    "knock_count": "Knock events the ECU detected in the latest engine cycle. 0 is normal; counts under "
                   "load point to knock.",
    "idle_tgt_base": "The idle speed the ECU is aiming for, in rpm: lowest with the engine warm, higher "
                     "after a cold start. The actual idle should follow it closely.",
    "cam_intake_tgt": "The intake cam advance the ECU is commanding, in crankshaft degrees. 0 = no "
                      "advance; higher = the intake valves open earlier.",
    "pedal": "How far the gas pedal is pressed, in degrees: 0 at rest, about 84 at the floor.",
    "accel_demand": "How far the pedal asks the throttle to open, in degrees, after the pedal curves. 0 with "
                    "the pedal released, rising to the most the pedal curves allow at full throttle.",
    "neutral_sw": "The gearbox neutral switch: 1 = shifter in neutral, 0 = in a gear.",
    "brake_sw": "The brake pedal (stop-lamp) switch: 1 = brake pressed, 0 = released.",
    "pedal_released": "1 = the ECU sees the gas pedal as fully released, 0 = pressed. The ECU uses it to "
                      "pick its spark timing and to allow the coast fuel cut.",
    "c6ac_spd_in": "The road speed, in km/h, the ECU uses to blend its soft and its linear gas-pedal curve.",
    "c6ac_pos_in": "The second input the ECU uses to blend its two gas-pedal curves, in percent. It "
                   "normally stays steady.",
    "c6ac_weight": "How much of the linear gas-pedal curve is in use: 0 = only the soft (progressive) "
                   "curve, 1 = only the linear curve, in between = a blend of the two.",
    "afr_cmd": "The air-fuel ratio the ECU is aiming for. 14.7 is the chemically balanced mixture for "
               "gasoline; lower numbers are richer, as under heavy throttle.",
    "afr_b1": "The air-fuel ratio measured by the front air-fuel sensor on bank 1. About 14.7 at a warm "
              "idle or cruise; lower = richer, higher = leaner.",
    "afr_b2": "The air-fuel ratio measured by the front air-fuel sensor on bank 2. About 14.7 at a warm "
              "idle or cruise; lower = richer, higher = leaner.",
    "stft_pct": "The ECU's moment-to-moment fuel correction from the air-fuel sensors, in percent. "
                "Positive = adding fuel, negative = removing it. It should hover around 0.",
    "ltft_pct": "The ECU's learned, slow fuel correction, in percent. Positive = it is adding fuel (the "
                "engine was running lean), negative = removing fuel. Near 0 is ideal.",
    "transfer_case": "Transfer case position: 2HI, 4HI or 4LO.",
}
_GEAR_RPM_PER_KMH = [(1, 111.2), (2, 64.2), (3, 44.75), (4, 32.9), (5, 25.34), (6, 19.4)]
_TC_4LO_RATIO = 2.625   # transfer-case low-range (4LO) reduction; 2HI/4HI = 1.000
GEAR_SPEC = {"label": "Gear", "addr": None, "size": 0, "signed": False, "conv": None,
             "unit": "", "derived": "gear", "cal": "19BE2A"}
# What the computed gear reads, whether or not these are ticked: engine speed (x3.125 rpm), road speed
# (x0.1 km/h) and the transfer case (3 = 4LO). The read plan includes them when Gear is selected.
VSPEED_ADDR, TCASE_ADDR = 0xFFFF110E, 0xFFFF2838
GEAR_INPUTS = ((RPM_ADDR, 2), (VSPEED_ADDR, 2), (TCASE_ADDR, 1))


def _gear_from_bytes(b_rpm, b_kmh, b_tc):
    """The computed gear from the raw bytes of GEAR_INPUTS (None when any is missing or no gear fits)."""
    if not b_rpm or len(b_rpm) < 2 or not b_kmh or len(b_kmh) < 2:
        return None
    is_4lo = bool(b_tc) and b_tc[0] == 3
    return compute_gear(int.from_bytes(b_rpm[:2], "big") * 3.125, int.from_bytes(b_kmh[:2], "big") * 0.1, is_4lo)


def compute_gear(rpm, kmh, is_4lo=False):
    """Current gear from the rpm/speed ratio, or None (standstill, clutch in, or between gears).
    In 4LO the transfer case adds a 2.625:1 reduction, so engine rpm per km/h is 2.625x higher for
    the same gearbox gear - divide that back out (and allow a lower speed floor) before matching."""
    if not rpm or not kmh or kmh < (2 if is_4lo else 5):
        return None
    ratio = rpm / kmh
    if is_4lo:
        ratio /= _TC_4LO_RATIO
    g, r = min(_GEAR_RPM_PER_KMH, key=lambda gr: abs(ratio - gr[1]))
    return g if abs(ratio - r) / r <= 0.12 else None


LIVE_DEFAULT = ["rpm", "veh_speed", "gear", "transfer_case", "coolant_C", "load_pct", "maf_airflow",
                "throttle_pos", "timing_adv", "knock_count", "stft_pct", "afr_b1", "afr_b2",
                "accel_demand", "c6ac_spd_in", "c6ac_pos_in", "c6ac_weight"]


def _spec_from_key(key):
    """Named-param key -> spec dict (with scaling + unit), or None."""
    if key == "gear":
        return dict(GEAR_SPEC)
    p = LIVE_BY_KEY.get(key)
    if not p:
        return None
    _k, label, _grp, addr, size, signed, conv, unit = p[:8]
    return {"label": label, "addr": addr, "size": size, "signed": signed, "conv": conv, "unit": unit,
            "mask": _param_mask(p), "cal": BUILTIN_CAL_ID}


def _param_mask(p):
    """Bit mask of a LIVE_PARAMS entry (optional 9th field), or None for a whole-value parameter."""
    return p[8] if len(p) > 8 else None


def _apply_mask(raw, mask):
    """Keep only the masked bits and shift them down, so a one-bit mask gives 0/1."""
    if not mask:
        return raw
    shift = (mask & -mask).bit_length() - 1
    return (raw & mask) >> shift


# Largest byte count for one RAM read. Measured on the ECU (2026-12-06, 19BE2A, session 0xFB):
# a 0x23 RAM read of 1..63 bytes is answered, and 64 bytes or more is refused with 7F 23 12 on
# every adapter and every ISO-TP pacing. Flash reads (backup) allow far more; RAM does not.
RAM_READ_MAX = 63
# Largest byte count accepted for one typed-address watch (one poll is one RAM read).
MAX_WATCH_BYTES = RAM_READ_MAX


def _parse_watch_specs(s, default_size=1):
    """Parse a comma-separated list of parameter NAMES (from LIVE_PARAMS) and/or raw hex
    addresses 'ADDR[:bytes][&MASK]' into a list of spec dicts (MASK, hex, keeps only those bits,
    shifted down: 0xFFFF24A4&0x04 = the neutral switch as 0/1). Named params carry their scaling and
    unit; raw addresses display as hex / decimal / bits. A requested byte count above
    MAX_WATCH_BYTES is capped and the spec is marked 'clamped' so the caller can warn (rather
    than silently shortening the read)."""
    specs = []
    for tok in (s or "").replace(";", ",").split(","):
        tok = tok.strip()
        if not tok:
            continue
        sp = _spec_from_key(tok)
        if sp:
            specs.append(sp)
            continue
        tok, _, mask_s = tok.partition("&")
        mask = int(mask_s.strip(), 16) if mask_s.strip() else None
        if mask is not None and mask <= 0:
            raise ValueError("bit mask must be above 0")
        addr_s, _, size_s = tok.partition(":")
        a = addr_s.strip().lower()
        a = a[2:] if a.startswith("0x") else a
        addr = int(a, 16)
        size_req = int(size_s, 0) if size_s.strip() else default_size
        size = max(1, min(MAX_WATCH_BYTES, size_req))
        spec = {"label": ("0x%X&0x%X" % (addr, mask)) if mask else ("0x%X" % addr), "addr": addr,
                "size": size, "signed": False, "conv": None, "unit": "", "mask": mask}
        if size_req > size:
            spec["clamped"] = size_req      # asked for more than one poll will read
        specs.append(spec)
    return specs


# -- address lists: one per calibration, in the Addresses folder -------------
# RAM addresses belong to ONE calibration: on another one the same address holds something else. Each list is a
# CSV in the 'Addresses' folder beside the launcher, and its file name starts with the Cal ID it belongs to:
# Addresses\19BE2A_RAM_addresses.csv is calibration 19BE2A's. The Logger shows the list of the ECU's own
# calibration, grouped by its Category column, and refuses to log a list's parameters on any other calibration.
# The built-in list (LIVE_PARAMS) and the computed gear's inputs are calibration 19BE2A's.
ADDRESSES_DIR_NAME = "Addresses"
BUILTIN_CAL_ID = "19BE2A"
# A list's 'List' column names the short lists a row belongs to ('Typical'; several are separated by ';'). The
# Logger opens on TYPICAL_LIST and can show every row; nothing is ever removed from the file.
TYPICAL_LIST = "Typical"


def list_names(cell):
    """The short lists a 'List' cell names: 'Typical; Idle' -> ('Typical', 'Idle')."""
    return tuple(t.strip() for t in re.split(r"[;,]", str(cell or "")) if t.strip())


def addresses_dir():
    """The folder that holds the address lists: 'Addresses' beside the launcher."""
    return os.path.join(_root_dir(), ADDRESSES_DIR_NAME)


def address_list_cal_id(path):
    """The Cal ID an address list belongs to, from its file name: the text before the first '_'
    ('19BE2A_RAM_addresses.csv' -> '19BE2A'). None when the name does not start with one."""
    stem = os.path.splitext(os.path.basename(path or ""))[0]
    cid = ecu_profile.norm_cal_id(stem.split("_", 1)[0])
    return cid if len(cid) >= 5 and cid.isalnum() and any(ch.isdigit() for ch in cid) else None


def address_lists(folder=None):
    """{cal_id: path} of every address list in the Addresses folder (the first file wins for a Cal ID)."""
    folder = folder or addresses_dir()
    try:
        names = sorted(os.listdir(folder))
    except Exception:
        return {}
    out = {}
    for n in names:
        cid = address_list_cal_id(n) if n.lower().endswith(".csv") else None
        if cid and cid not in out:
            out[cid] = os.path.join(folder, n)
    return out


def cal_matches(ecu_id, cal_id):
    """True when an ECU ID ('19BE2A00000') belongs to a Cal ID ('19BE2A')."""
    e, c = ecu_profile.norm_cal_id(ecu_id), ecu_profile.norm_cal_id(cal_id)
    return bool(e and c and e.startswith(c))


def address_list_for(ecu_id, lists=None):
    """(cal_id, path) of the address list for an ECU ID, the longest matching Cal ID first; (None, None)."""
    lists = address_lists() if lists is None else lists
    for cid in sorted(lists, key=len, reverse=True):
        if cal_matches(ecu_id, cid):
            return cid, lists[cid]
    return None, None


def _scaling_to_conv(scaling):
    """Turn a CSV 'Scaling' cell into a value function, or None.

    Accepts the 'value = <arithmetic in raw>' form (e.g. 'value = raw * 0.1',
    'value = raw - 50', 'value = 14.7 * 16384 / raw'); a trailing parenthetical
    note is ignored ('value = raw / 61.0 (estimate)'). Anything else (enum text
    like '0 off, 1 on', or a prose description) yields None, so the reading shows
    its plain integer. The expression is validated to contain ONLY 'raw', digits
    and arithmetic before it is compiled - no names, calls or attributes - so a
    stray cell can never execute arbitrary code."""
    if not scaling:
        return None
    m = re.match(r"(?i)\s*value\s*=\s*(.+)", str(scaling))
    if not m:
        return None
    expr = re.split(r"\s*\(", m.group(1), maxsplit=1)[0].strip().rstrip(",;")
    if not expr:
        return None
    probe = re.sub(r"(?i)\braw\b", "0", expr)
    if not re.fullmatch(r"[0-9.\s+\-*/()]+", probe):
        return None
    try:
        code = compile(expr, "<scaling>", "eval")
    except Exception:
        return None

    def conv(v, _c=code):
        try:
            return eval(_c, {"__builtins__": {}}, {"raw": v})   # arithmetic only (validated)
        except Exception:
            return v
    return conv


_CSV_NUMERIC_FMTS = ("u8", "u16", "u32", "s8", "s16", "s32", "enum", "index", "int", "raw")


def _scaling_to_labels(scaling):
    """Value names from a CSV 'Scaling' cell that lists them: '2 = 2HI, 1 = 4HI, 3 = 4LO' or
    '0 off, 1 on' -> {2: '2HI', 1: '4HI', 3: '4LO'}. Every comma-separated item must be a whole
    number followed by its name (the '=' is optional); otherwise None. The names come from the list
    file only - VQ_Flasher holds no names of its own."""
    if not scaling or "value" in str(scaling).lower():
        return None
    out = {}
    for item in str(scaling).split(","):
        m = re.fullmatch(r"\s*(\d+)\s*(?:=\s*)?(\S.*?)\s*", item)
        if not m:
            return None
        out[int(m.group(1))] = m.group(2)
    return out or None


def _csv_spec_from_row(row):
    """One CSV row (a dict with the file's headers) -> (category, spec), or None
    when it carries no usable Name+Address. The spec dict matches the live model
    exactly: label / addr / size / signed / conv / unit / mask."""
    name = (row.get("Name") or "").strip()
    addr_s = (row.get("Address") or "").strip()
    if not name or not addr_s:
        return None
    try:
        a = addr_s.lower()
        addr = int(a[2:] if a.startswith("0x") else a, 16)
    except Exception:
        return None
    fmt = (row.get("Format") or "").strip().lower()
    try:
        size = int((row.get("Length") or "1").strip() or "1")
    except Exception:
        size = 1
    size = max(1, min(MAX_WATCH_BYTES, size))
    mask = None
    mask_s = (row.get("Bit Mask") or "").strip()
    if mask_s:
        try:
            ms = mask_s.lower()
            mask = int(ms[2:] if ms.startswith("0x") else ms, 16) or None
        except Exception:
            mask = None
    signed = fmt.startswith("s")
    unit = (row.get("Unit") or "").strip()
    conv = _scaling_to_conv(row.get("Scaling"))
    if conv is None and not mask and fmt in _CSV_NUMERIC_FMTS:
        conv = (lambda v: v)                 # named numeric param with no formula -> show the integer
    category = (row.get("Category") or "").strip() or "Uncategorized"
    spec = {"label": name, "addr": addr, "size": size, "signed": signed,
            "conv": conv, "unit": unit, "mask": mask}
    if unit.lower() == "enum":               # a state: show the list's name for each value
        labels = _scaling_to_labels(row.get("Scaling"))
        if labels:
            spec["labels"], spec["unit"] = labels, ""
            if spec["conv"] is None:
                spec["conv"] = (lambda v: v)
    return category, spec


def load_ram_csv(path):
    """Read the RAM-address CSV at `path` into an ordered catalog of
    {key, label, lists, category, spec, desc}. `lists` names the short lists the row's 'List' cell puts it in
    ('Typical'). Every spec carries 'cal', the Cal ID in the file name, which the
    Logger checks against the ECU before it logs. `desc` is the row's optional Description
    cell - plain words for the Logger's hover text - or "". Returns
    (catalog, error_or_None); on any problem the catalog is [] and error is a
    short string. Parse-only - this reads a local file and never touches the ECU."""
    import csv as _csv
    if not path:
        return [], "no CSV path set"
    if not os.path.exists(path):
        return [], "file not found"
    cal = address_list_cal_id(path)
    if not cal:
        return [], "the file name must start with the Cal ID it belongs to, e.g. 19BE2A_RAM_addresses.csv"
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            rows = list(_csv.DictReader(fh))
    except Exception as e:
        return [], str(e)
    catalog, seen = [], {}
    for r in rows:
        out = _csv_spec_from_row(r)
        if not out:
            continue
        category, spec = out
        spec["cal"] = cal
        base = "%s@0x%X" % (spec["label"], spec["addr"])
        key, i = base, 2
        while key in seen:                   # keep keys unique if a name/address repeats
            key, i = "%s#%d" % (base, i), i + 1
        seen[key] = True
        catalog.append({"key": key, "label": spec["label"], "lists": list_names(r.get("List")),
                        "category": category, "spec": spec,
                        "desc": " ".join((r.get("Description") or "").split())})
    return catalog, (None if catalog else "no usable rows in CSV")


def _selftest_ram_csv():
    """Offline checks of the CSV scaling parser and row->spec mapping."""
    assert _scaling_to_conv("value = raw * 0.1")(10) == 1.0
    assert _scaling_to_conv("value = raw - 50")(70) == 20
    assert abs(_scaling_to_conv("value = raw / 61.0 (estimate)")(61) - 1.0) < 1e-9
    assert _scaling_to_conv("0 off, 1 on") is None          # enum text -> no formula
    assert _scaling_to_conv("value = __import__('os')") is None   # rejected: not arithmetic
    cat, spec = _csv_spec_from_row({"Name": "Coolant Temp", "Category": "Temperatures",
                                    "Address": "0xFFFF1097", "Length": "1", "Format": "u8",
                                    "Unit": "C", "Scaling": "value = raw - 50"})
    assert cat == "Temperatures" and spec["addr"] == 0xFFFF1097 and spec["size"] == 1
    assert _live_value(spec, bytes([120]))[0] == 70          # 120 - 50
    _cat2, bit = _csv_spec_from_row({"Name": "Brake Switch", "Category": "Driver Inputs",
                                     "Address": "0xFFFF24A4", "Bit Mask": "0x80", "Length": "1",
                                     "Format": "bit", "Scaling": "1 = brake pressed"})
    assert bit["mask"] == 0x80 and _live_value(bit, bytes([0x80]))[0] == 1
    assert _live_value(bit, bytes([0x00]))[0] == 0
    # named states (Unit 'enum' + a 'N = name' list): the list's name is shown; an unnamed value shows its number
    assert _scaling_to_labels("2 = 2HI, 1 = 4HI, 3 = 4LO") == {2: "2HI", 1: "4HI", 3: "4LO"}
    assert _scaling_to_labels("0 off, 1 on") == {0: "off", 1: "on"}
    assert _scaling_to_labels("value = raw") is None and _scaling_to_labels("~980 = both pedals up") is None
    _c3, tc = _csv_spec_from_row({"Name": "Transfer Case", "Category": "Drivetrain", "Address": "0xFFFF2838",
                                  "Length": "1", "Format": "u8", "Unit": "enum",
                                  "Scaling": "2 = 2HI, 1 = 4HI, 3 = 4LO"})
    assert _live_value(tc, bytes([3])) == ("4LO", "Transfer Case=4LO")
    assert _live_value(tc, bytes([7])) == (7, "Transfer Case=7")
    _c4, gr = _csv_spec_from_row({"Name": "Gear", "Category": "Drivetrain", "Address": "0xFFFF6C46",
                                  "Length": "1", "Format": "u8", "Unit": "enum", "Scaling": "0 = -"})
    assert _live_value(gr, bytes([3])) == (3, "Gear=3") and _live_value(gr, bytes([0])) == ("-", "Gear=-")
    print("  ok: CSV scaling parser + row->spec (safe eval, bit mask, u8 offset, named states)")
    # the computed gear, from the raw input bytes: 3rd at 50 km/h in 2HI, 3rd at 20 km/h in 4LO, none when stopped
    _b = lambda v, n: int(v).to_bytes(n, "big")
    assert _gear_from_bytes(_b(716, 2), _b(500, 2), _b(2, 1)) == 3
    assert _gear_from_bytes(_b(752, 2), _b(200, 2), _b(3, 1)) == 3
    assert _gear_from_bytes(_b(1078, 2), _b(200, 2), _b(3, 1)) == 2 and _gear_from_bytes(_b(1078, 2), _b(200, 2), _b(2, 1)) is None
    assert _gear_from_bytes(_b(240, 2), _b(0, 2), _b(2, 1)) is None and _gear_from_bytes(None, None, None) is None
    print("  ok: computed gear in 2HI and 4LO")
    # the optional Description column: read when present, "" when the cell or the column is missing
    import tempfile
    tmp = tempfile.mkdtemp(prefix="vqcsv_")
    try:
        with_d = os.path.join(tmp, "SELFT1A_with.csv")
        with open(with_d, "w", newline="") as fh:
            fh.write("Name,Category,Address,Length,Format,Unit,Scaling,Description\r\n"
                     "Coolant Temp,Temperatures,0xFFFF1097,1,u8,C,value = raw - 50,"
                     "\"Engine coolant temperature,  in degrees C.\"\r\n"
                     "Engine Load,Air,0xFFFF1044,1,u8,%,value = raw * 0.78125,\r\n")
        cat, err = load_ram_csv(with_d)
        assert err is None and [e["desc"] for e in cat] == ["Engine coolant temperature, in degrees C.", ""]
        assert [e["lists"] for e in cat] == [(), ()]                        # no List column: in no short list
        assert list_names(" Typical ; Idle,") == ("Typical", "Idle") and list_names("") == ()
        without = os.path.join(tmp, "SELFT1B_without.csv")
        with open(without, "w", newline="") as fh:
            fh.write("Name,Category,Address,Length,Format,Unit,Scaling\r\n"
                     "Coolant Temp,Temperatures,0xFFFF1097,1,u8,C,value = raw - 50\r\n")
        cat, err = load_ram_csv(without)
        assert err is None and cat[0]["desc"] == "" and cat[0]["spec"]["addr"] == 0xFFFF1097
        # each list belongs to the Cal ID its name starts with; a name without one is refused
        assert cat[0]["spec"]["cal"] == "SELFT1B" and address_list_cal_id("19BE2A_RAM_addresses.csv") == "19BE2A"
        noname = os.path.join(tmp, "list.csv")
        shutil_copy = open(without, "rb").read()
        with open(noname, "wb") as fh:
            fh.write(shutil_copy)
        assert load_ram_csv(noname)[0] == [] and "Cal ID" in load_ram_csv(noname)[1]
        lists = address_lists(tmp)
        assert lists == {"SELFT1A": with_d, "SELFT1B": without}, lists
        assert address_list_for("SELFT1B00000", lists) == ("SELFT1B", without)
        assert address_list_for("19BE2C00000", lists) == (None, None)
        # the Logger's calibration check: a list's parameters only on its own calibration; custom addresses always
        lst = [{"addr": 1, "cal": "19BE2A"}]
        assert logger_cal_problem("19BE2A00000", lst) is None
        assert "19BE2A" in logger_cal_problem("19BE2C00000", lst) and logger_cal_problem(None, lst)
        assert logger_cal_problem("19BE2A00000", lst + [{"addr": 2, "cal": "19BE2C"}])     # two lists mixed
        assert logger_cal_problem(None, [{"addr": 1}]) is None                             # custom address
        assert _spec_from_key("rpm")["cal"] == BUILTIN_CAL_ID and _spec_from_key("gear")["cal"] == BUILTIN_CAL_ID
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    known = set(p[0] for p in LIVE_ALL)
    assert set(LIVE_DESC) == known, sorted(set(LIVE_DESC) ^ known)
    assert not any(re.search(r"0x|\bbit\b|\baddress\b", t, re.I) for t in LIVE_DESC.values())
    print("  ok: parameter descriptions (CSV Description column optional; one per built-in parameter)")
    print("  ok: address lists tied to a Cal ID by file name; the Logger refuses another calibration's list")


def _clean_unit(unit):
    """Trim a catalogue 'unit' down to a real display unit. Catalogue units double as
    documentation ('1=stored (id 0x58; VDC-attr)', 'raw (vs 8192=0x8B27x256)') that is
    noise in a live readout: a 0/1 flag needs no '1=on' hint, and per-tune 'vs ...' math
    is misleading. So drop anything containing '=' (keeping only a leading plain-word unit
    such as 'raw'), strip parentheticals, and discard anything still carrying a hex/'vs' ref."""
    if not unit:
        return ""
    u = unit.strip()
    if "=" in u:
        head = re.split(r"[\s(;]", u, maxsplit=1)[0]
        return head if (head.isalpha() and head.lower() != "bit") else ""
    u = re.sub(r"\s*\(.*?\)\s*", "", u)                # strip "(id 0x..)", "(CAN ..)" etc
    u = u.split(";")[0].strip()
    if "0x" in u or "vs" in u.lower() or u.lower() in ("bit", "bits"):
        return ""
    return u


def _csv_num(num):
    """Render a numeric live value for a CSV cell (blank for a dead read)."""
    if num is None:
        return ""
    if isinstance(num, float):
        return "%.3f" % num
    return str(num)


def _live_value(spec, d):
    """Return (numeric, display) for one reading (bytes d). numeric is a plain number for
    CSV / min-max (or None for a dead read); display is the short on-screen string."""
    size = spec["size"]
    raw = int.from_bytes(d, "big")
    conv = spec.get("conv")
    label = spec["label"]
    unit = spec.get("unit") or ""
    mask = spec.get("mask")
    if mask:                                           # one signal out of a shared byte / word
        raw = _apply_mask(raw, mask)
        if conv is None:
            return raw, "%s=%d" % (label, raw)
    elif conv is None:                                 # custom raw address
        n = len(d)                                     # width follows bytes actually returned
        bits = (" b" + format(raw, "08b")) if n == 1 else ""
        return raw, "%s=0x%0*X (%d)%s" % (label, n * 2, raw, raw, bits)
    v = raw
    if spec.get("signed") and raw >= (1 << (size * 8 - 1)):
        v = raw - (1 << (size * 8))
    try:
        val = conv(v)
    except Exception:
        val = v
    labels = spec.get("labels")
    if labels:                                         # a named state: the name, as the built-in list did
        try:
            name = labels.get(int(val))
        except Exception:
            name = None
        if name is not None:
            return name, "%s=%s" % (label, name)
        return val, "%s=%s" % (label, val)
    if unit in ("flags", "state"):                     # flag / mode bytes: show bits
        bits = (" b" + format(int(val) & 0xFF, "08b")) if size == 1 else ""
        return int(val), "%s=%d%s" % (label, int(val), bits)
    cu = _clean_unit(unit)
    if isinstance(val, float):
        txt = ("%.1f" % val) if abs(val) < 1000 else ("%.0f" % val)
    else:
        txt = str(val)
    return val, "%s=%s%s" % (label, txt, (" " + cu) if cu else "")


def _fmt_live(spec, d):
    """Short display string for one reading (see _live_value)."""
    return _live_value(spec, d)[1]


# Coalescing: the ECU reads a contiguous span per 0x23 (the backup path proves multi-hundred-
# byte reads are fine), and the per-read cost is mostly fixed round-trip overhead. So instead of
# one request per parameter, we read a few contiguous blocks that cover all the addresses and
# slice each value out of the returned bytes - fewer round-trips => faster, and grouped signals
# share one timestamp.
COALESCE_MAX_GAP = 64        # merge addresses whose gap is <= this many filler bytes
# Cap on a single coalesced block: the ECU's RAM read limit (see RAM_READ_MAX). Flash reads
# allow 4 KB, but live data reads RAM, where a block of 64+ bytes is refused - the old 1024 cap
# made the big merged blocks fail, so every value in them showed "??".
COALESCE_MAX_BLOCK = RAM_READ_MAX


def _split_run(run, max_block):
    """Split a run (sorted list of (lo, hi) member ranges that are within max_gap of each other)
    into blocks each spanning <= max_block, cutting at the LARGEST internal gap first so the
    fewest filler bytes are read. A single member wider than max_block is returned in full."""
    base = run[0][0]
    end = max(hi for _lo, hi in run)
    if end - base <= max_block or len(run) == 1:
        return [(base, end - base)]
    best_i, best_gap, run_end = 1, -1, run[0][1]
    for i in range(1, len(run)):
        gap = run[i][0] - run_end
        if gap > best_gap:
            best_gap, best_i = gap, i
        run_end = max(run_end, run[i][1])
    return _split_run(run[:best_i], max_block) + _split_run(run[best_i:], max_block)


def _plan_reads(specs, max_gap=COALESCE_MAX_GAP, max_block=COALESCE_MAX_BLOCK):
    """Coalesce the RAM reads for `specs` into a minimal, near-optimal set of contiguous 0x23
    blocks. Returns (groups, addr2base): groups = [(base, length), ...] to read once per sample;
    addr2base maps each spec address to the base of the block containing it. Specs with no
    address (derived, e.g. Gear) are ignored.

    Two addresses merge into one block when the gap between them is <= max_gap; merging is a net
    win exactly when reading the filler bytes is cheaper than one extra round-trip, so the caller
    sets max_gap = overhead / per-byte-cost (see _measure_link). Any merged run longer than
    max_block (a hard transport limit) is split at its largest internal gaps, which is optimal
    under the linear cost model."""
    ranges = sorted({(sp["addr"], sp["addr"] + sp["size"])
                     for sp in specs if sp.get("addr") is not None})
    groups, addr2base = [], {}
    if not ranges:
        return groups, addr2base
    run, end = [ranges[0]], ranges[0][1]
    for lo, hi in ranges[1:]:
        if lo - end <= max_gap:
            run.append((lo, hi)); end = max(end, hi)      # keep in the current run
        else:
            groups += _split_run(run, max_block); run, end = [(lo, hi)], hi
    groups += _split_run(run, max_block)
    for b, ln in groups:
        for lo, _hi in ranges:
            if b <= lo < b + ln:
                addr2base[lo] = b
    return groups, addr2base


def _measure_link(rd, probe_addr=0xFFFF1044, small=1, big=RAM_READ_MAX, reps=6):
    """Measure the link's per-read cost on the live ECU: returns (O, B) where a read of n bytes
    costs about O + n*B seconds. O is the fixed round-trip overhead, B the per-byte transfer
    cost. Used to pick the optimal coalescing gap (O/B). Returns None if reads fail. Read-only."""
    import time as _t

    def avg(n):
        ts = []
        for _ in range(reps):
            t0 = _t.perf_counter()
            d = rd(probe_addr, n)
            if d is not None and len(d) >= n:
                ts.append(_t.perf_counter() - t0)
        return (sum(ts) / len(ts)) if ts else None

    avg(small)                                            # one warm-up, discarded
    t1, tk = avg(small), avg(big)
    if not t1 or not tk or tk <= t1:
        return None
    b = (tk - t1) / (big - small)
    o = max(0.0, t1 - b * small)
    return o, b


def logger_cal_problem(ecu_id, specs):
    """Why these Logger parameters must not be read from an ECU with this ECU ID (None when they may). Every
    parameter from an address list (or the built-in list) carries the Cal ID it belongs to; custom addresses carry
    none and are not checked."""
    cals = sorted({ecu_profile.norm_cal_id(sp["cal"]) for sp in specs if sp.get("cal")})
    if not cals:
        return None
    if len(cals) > 1:
        return "the parameters come from lists for different calibrations (%s)." % ", ".join(cals)
    if not ecu_id:
        return ("the ECU's Cal ID could not be read, so it cannot be checked against the parameter list "
                "(calibration %s)." % cals[0])
    if not cal_matches(ecu_id, cals[0]):
        return ("this ECU is %s, but the parameter list is for calibration %s. On another calibration the same "
                "addresses hold other values. Add a list for this calibration to the Addresses folder, named "
                "<Cal ID>_RAM_addresses.csv." % (ecu_id, cals[0]))
    return None


LOG_HZ_MAX = 20.0     # the Logger's sample-rate cap; the window always logs at it (do not raise)


def do_monitor(dll, specs, hz=LOG_HZ_MAX, log_path=None, abort=None, csv_path=None, sample_cb=None,
               calibrate=True):
    """NON-DESTRUCTIVE live data: poll the selected ECU parameters/addresses via 0x23
    ReadMemoryByAddress in session 0xFB and show each value live - scaled, with units, for
    named parameters (see LIVE_PARAMS); hex / decimal / bits for raw addresses. Reads only -
    never writes, never enters the loader; the engine can stay running. specs: list of spec
    dicts (from _parse_watch_specs). Runs until abort() is true (GUI Stop) or Ctrl+C.

    csv_path:  if set, stream one row per sample (elapsed_s, clock, one scaled column per
               parameter) to a CSV that standard logging apps can open.
    sample_cb: if set, called per sample as sample_cb(elapsed_s, rows, eff_hz) where rows is a
               list of (label, numeric_or_None, display_str) and eff_hz is the measured sample
               rate (0 until the first ~1 s window closes) - used by the GUI live dashboard."""
    import time as _time
    from transport import J2534Transport
    abort = abort or (lambda: False)
    hz = max(0.5, min(LOG_HZ_MAX, float(hz)))
    period = 1.0 / hz
    t = J2534Transport(dll)
    log = []

    def rd(addr, n, timeout_ms=400):
        req = [0x23, (addr >> 24) & 0xFF, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF,
               (n >> 8) & 0xFF, n & 0xFF]
        r = t.request(req, timeout_ms=timeout_ms)
        log.append((bytes(req), bytes(r) if r else b""))
        if r and r[0] == 0x63:
            return bytes(r[1:1 + n])
        return None

    plan = list(specs)
    if any(sp.get("derived") == "gear" for sp in specs):       # the gear's own inputs, ticked or not
        plan += [{"addr": a, "size": n} for a, n in GEAR_INPUTS]
    planned = {(sp["addr"], sp["size"]) for sp in plan if sp.get("addr") is not None}
    naddr = len(planned)
    print("LIVE DATA (read-only via 0x23 in session 0xFB). %d parameter(s) at ~%g Hz." %
          (len(specs), hz))
    print("  " + ", ".join(sp["label"] for sp in specs))
    for sp in specs:
        if sp.get("clamped"):
            print("  NOTE: %s capped at %d bytes/poll (asked %d; max %d)." %
                  (sp["label"], sp["size"], sp["clamped"], MAX_WATCH_BYTES))
    print("  Stop (or Ctrl+C) to end. Nothing is written to the ECU.\n")
    try:
        t.open(); t.connect()
    except Exception as e:
        print("  link failed: %s  (run --probe to diagnose)" % e); return 1

    def open_sess():
        r = t.request([0x10, 0xFB], timeout_ms=2000)
        log.append((bytes([0x10, 0xFB]), bytes(r) if r else b""))
        return bool(r and r[0] == 0x50)

    if not open_sess():
        print("  could not open session 0xFB, so live data cannot be read from this ECU. Nothing was changed.")
        try:
            t.disconnect(); t.close()
        except Exception:
            pass
        return 1

    # RAM addresses belong to one calibration: the ECU must be the calibration its parameter list was made for.
    _eid = ecu_profile.ecu_id_from_copies(rd(ecu_profile.ECU_ID_ADDR, 2 * ecu_profile.ECU_ID_LEN, timeout_ms=1500))
    _emit("ecu_id", ecu_id=_eid or "")
    print("  ECU ID: %s" % (_eid or "(not readable)"))
    why = logger_cal_problem(_eid, plan)
    if why:
        print("  NOT LOGGING - %s Nothing was logged; nothing on the ECU was changed." % why)
        try:
            t.disconnect(); t.close()
        except Exception:
            pass
        return 1
    _cals = sorted({sp["cal"] for sp in plan if sp.get("cal")})
    if _cals:
        print("  Parameter list: calibration %s - matches this ECU." % _cals[0])
    else:
        print("  NOTE: custom addresses only - they are not checked against the ECU's calibration.")

    # Ask the adapter to stream multi-frame responses with no inter-frame delay (STmin=0, BS=0),
    # so large coalesced reads come back faster. Best-effort and read-only (only changes frame
    # pacing); done before calibration so the measured per-byte cost reflects the tuned link.
    try:
        fc_tuned = t.set_iso15765_fc(0, 0)
    except Exception:
        fc_tuned = False
    print("  ISO-TP flow control: %s" %
          ("STmin=0, BS=0 applied (faster large reads)" if fc_tuned
           else "adapter kept its default (STmin override not supported)"))

    # Optimize the read plan for THIS link + parameter set. The link's fixed per-read overhead
    # O and per-byte cost B set the break-even gap (O/B): merge two addresses into one block
    # whenever reading the filler between them is cheaper than an extra round-trip. Measured live
    # so it auto-tunes to the adapter (USB vs Wi-Fi); falls back to the static gap if it can't.
    gap = COALESCE_MAX_GAP
    ob = _measure_link(rd) if (calibrate and naddr) else None
    if ob:
        o, b = ob
        gap = int(max(8, min(COALESCE_MAX_BLOCK, (o / b) if b > 0 else COALESCE_MAX_BLOCK)))
    groups, addr2base = _plan_reads(plan, max_gap=gap)
    if groups:
        block_bytes = sum(ln for _b, ln in groups)
        data_bytes = sum(n for _a, n in planned)
        print("  OPTIMIZED READ PLAN for this link:")
        if ob:
            print("    link: overhead %.1f ms/read, %.3f ms/byte -> break-even gap %d bytes" %
                  (o * 1e3, b * 1e3, gap))
        else:
            print("    link: not measured; using static gap %d bytes" % gap)
        print("    %d addresses -> %d block read(s)/sample, %d bytes/sample (%d wanted + %d filler)" %
              (naddr, len(groups), block_bytes, data_bytes, block_bytes - data_bytes))
        if ob and o is not None:
            t_opt = len(groups) * o + block_bytes * b
            t_naive = naddr * o + data_bytes * b
            print("    est. %.1f ms/sample (~%.1f Hz) vs %.1f ms/sample (~%.1f Hz) one-read-per-addr"
                  % (t_opt * 1e3, (1 / t_opt) if t_opt else 0,
                     t_naive * 1e3, (1 / t_naive) if t_naive else 0))
            if t_opt > 0:
                print("    -> %.1fx fewer; the Logger is capped at %g Hz." %
                      (t_naive / t_opt, hz))
    print("")

    # CSV live-log: elapsed seconds, wall clock, then one scaled column per parameter.
    csv_fh = csv_writer = None
    if csv_path:
        try:
            csv_fh = open(csv_path, "w", newline="", encoding="utf-8")
            csv_writer = csv.writer(csv_fh)
            hdr = ["elapsed_s", "clock"]
            for sp in specs:
                cu = _clean_unit(sp.get("unit") or "")
                hdr.append(sp["label"] + ((" (%s)" % cu) if cu else ""))
            csv_writer.writerow(hdr); csv_fh.flush()
            print("  CSV log: %s" % csv_path)
        except Exception as e:
            print("  (could not open CSV %s: %s)" % (csv_path, e))
            csv_fh = csv_writer = None

    last = {}
    short_warned = set()        # addresses that already warned about a short (truncated) read
    last_tp = 0.0
    nsamp = 0
    rc = 0
    t0 = _time.time()
    rate_t0, rate_n, eff_hz = t0, 0, 0.0    # windowed effective sample-rate readout
    try:
        while not abort():
            now = _time.time()
            if now - last_tp > 1.5:
                t.request([0x3E, 0x01], timeout_ms=300); last_tp = now   # keep-alive
            elapsed = now - t0
            parts, dead = [], 0
            rows = []                                        # (label, numeric, display) for GUI
            csv_row = ["%.3f" % elapsed, _time.strftime("%H:%M:%S")]
            cur = {}                                         # addr -> numeric, for derived values
            blocks = {}                                       # base -> bytes: one block read per sample
            for b, ln in groups:
                blocks[b] = rd(b, ln)

            def _bytes_for(addr, size):
                """Slice this parameter's bytes out of its coalesced block (None if the block
                read failed)."""
                base = addr2base.get(addr)
                if base is None:
                    return rd(addr, size)                     # not planned (shouldn't happen) - read direct
                blk = blocks.get(base)
                if blk is None:
                    return None
                off = addr - base
                return blk[off:off + size]

            for sp in specs:
                if sp.get("derived") == "gear":              # computed from rpm / road speed, not a RAM read
                    g = _gear_from_bytes(*[_bytes_for(a, n) for a, n in GEAR_INPUTS])
                    gd = "Gear=%s" % (g if g is not None else "-")
                    parts.append(gd)
                    rows.append((sp["label"], g, gd))
                    csv_row.append(_csv_num(g))
                    continue
                d = _bytes_for(sp["addr"], sp["size"])
                if d is None:
                    dead += 1
                    parts.append("%s=??" % sp["label"])
                    rows.append((sp["label"], None, "%s=??" % sp["label"]))
                    csv_row.append("")
                    continue
                if len(d) < sp["size"] and sp["addr"] not in short_warned:
                    short_warned.add(sp["addr"])
                    print("  WARN: %s returned %d of %d bytes - value truncated by the ECU/link." %
                          (sp["label"], len(d), sp["size"]))
                num, disp = _live_value(sp, d)
                if not sp.get("mask"):
                    cur[sp["addr"]] = num
                parts.append(disp)
                rows.append((sp["label"], num, disp))
                csv_row.append(_csv_num(num))
                if sp.get("conv") is None:          # change-log raw/flag watches (e.g. 4LO, switches)
                    lk = (sp["addr"], sp.get("mask"))
                    prev = last.get(lk)
                    if prev is not None and prev != num:
                        print("  [%s] %s CHANGED 0x%X -> 0x%X" %
                              (_time.strftime("%H:%M:%S"), sp["label"], prev, num))
                    last[lk] = num
            if specs and dead == sum(1 for sp in specs if not sp.get("derived")) and dead:
                print("  [no reads - reopening session 0xFB]")
                open_sess(); _time.sleep(0.3); continue
            if csv_writer:
                try:
                    csv_writer.writerow(csv_row); csv_fh.flush()
                except Exception:
                    pass
            nsamp += 1
            rate_n += 1                                   # effective-rate window (~1 s)
            if now - rate_t0 >= 1.0:
                eff_hz = rate_n / (now - rate_t0)
                rate_t0, rate_n = now, 0
            if sample_cb:
                try:
                    sample_cb(elapsed, rows, eff_hz)
                except Exception:
                    pass
            hz_txt = ("   | %.1f Hz" % eff_hz) if eff_hz else ""
            sys.stdout.write("  " + "   ".join(parts) + hz_txt + "\r"); sys.stdout.flush()
            # Sleep only the remainder of the period after the reads - so the set Hz is actually
            # met when reads are fast, instead of adding a full period on top of the read time.
            _time.sleep(max(0.0, period - (_time.time() - now)))
    except KeyboardInterrupt:
        pass
    except Exception as e:
        print("\n  monitor error: %s: %s" % (type(e).__name__, e)); rc = 1
    finally:
        try:
            t.request([0x10, 0x81], timeout_ms=500)   # back to the default session
        except Exception:
            pass
        try:
            t.disconnect(); t.close()
        except Exception:
            pass
        if csv_fh:
            try:
                csv_fh.close()
            except Exception:
                pass
            print("CSV saved: %s  (%d samples)" % (csv_path, nsamp))
        print("\nlive data stopped (%d samples)." % nsamp)
        if log_path:
            _write_log(log, log_path, "%s %s live data via 0x23 (session 0xFB)" % (APP_NAME, APP_VERSION))
    return rc


def _selftest_coalesce():
    """Offline checks of the live-read coalescing planner (no hardware)."""
    mk = lambda a, n: {"addr": a, "size": n}
    g, m = _plan_reads([mk(0x1000, 1), mk(0x1001, 1), mk(0x1040, 2)], max_gap=64, max_block=512)
    assert g == [(0x1000, 0x42)], g                       # merged into one block
    assert m[0x1000] == 0x1000 and m[0x1040] == 0x1000
    g2, _ = _plan_reads([mk(0x1000, 1), mk(0x1100, 1)], max_gap=64)
    assert g2 == [(0x1000, 1), (0x1100, 1)], g2           # gap too big -> split
    g3, _ = _plan_reads([mk(0x2000, 1), mk(0x2000 + 600, 1)], max_gap=1000, max_block=512)
    assert g3 == [(0x2000, 1), (0x2000 + 600, 1)], g3     # block cap -> split
    g4, _ = _plan_reads([mk(0x3000, 700)], max_block=512)
    assert g4 == [(0x3000, 700)], g4                      # single large item reads in full
    g5, _ = _plan_reads([{"addr": None, "size": 0}, mk(0x10, 1)])
    assert g5 == [(0x10, 1)], g5                          # derived (no address) skipped
    g6, _ = _plan_reads([mk(0x100, 1), mk(0x110, 1), mk(0x200, 1)], max_gap=10000, max_block=100)
    assert g6 == [(0x100, 0x11), (0x200, 1)], g6          # oversize run splits at the LARGER gap
    # Whole Common set should collapse to well under one-read-per-parameter.
    specs = [_spec_from_key(k) for k in LIVE_DEFAULT if _spec_from_key(k) and _spec_from_key(k).get("addr")]
    groups, _ = _plan_reads(specs)
    assert len(groups) < len(specs), (len(groups), len(specs))
    # The default plan must never ask the ECU for a RAM block it refuses (64+ bytes).
    allp = [sp for sp in (_spec_from_key(p[0]) for p in LIVE_PARAMS) if sp and sp.get("addr")]
    for gap in (8, COALESCE_MAX_GAP, 1000):
        big = [ln for _b, ln in _plan_reads(allp, max_gap=gap)[0] if ln > RAM_READ_MAX]
        assert not big, ("block over the RAM read limit", gap, big)
    print("  ok: read coalescing (merge/gap/block-cap/large-item/derived); Common %d params -> %d reads"
          % (len(specs), len(groups)))


# ============================================================================
def main():
    ap = argparse.ArgumentParser(prog="VQ_Flasher.bat",
        description=textwrap.fill(
            "%s %s - for the Nissan VQ40DE engine ECU (SH7058). With no option it opens the window; the options "
            "below run one job headless. Reading and diagnostics change nothing on the ECU." % (APP_TITLE, APP_VERSION),
            78),
        epilog="LEGAL\n\n" + ecu_profile.legal_text(78),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_argument_group("adapter")
    g.add_argument("--dll", help="path to the J2534 adapter DLL (default: the only matching one)")
    g.add_argument("--list", action="store_true", help="list J2534 adapters and their bitness")
    g.add_argument("--probe", action="store_true",
                   help="link test: open the adapter, connect, ping the ECU")

    g = ap.add_argument_group("ECU (read-only, except --clear-dtc)")
    g.add_argument("--vin", action="store_true", help="read the VIN (Mode 09 02)")
    g.add_argument("--ecu-info", action="store_true", dest="ecu_info",
                   help="ECU name, Cal ID, CVN, ECU ID, write-gate status, current tune, VQ_Patch, battery")
    g.add_argument("--dtc", action="store_true", help="read stored / pending / permanent trouble codes")
    g.add_argument("--clear-dtc", action="store_true", dest="clear_dtc",
                   help="clear trouble codes (Mode 04)")
    g.add_argument("--loader-probe", action="store_true", dest="loader_probe",
                   help="check the loader recovery path is intact (reset gate + loader checksum)")

    g = ap.add_argument_group("logger (read-only)")
    g.add_argument("--monitor",
                   help="live data: comma-separated parameter names (see --live-params) and/or raw hex "
                        "ADDR[:bytes][&MASK], e.g. rpm,coolant_C,0xFFFF2838. Ctrl+C stops.")
    g.add_argument("--hz", type=float, default=LOG_HZ_MAX,
                   help="monitor: samples per second (default and maximum %g; lower only to slow it)" % LOG_HZ_MAX)
    g.add_argument("--live-params", action="store_true", dest="live_params",
                   help="list the built-in live-data parameter names")

    g = ap.add_argument_group("read the flash (read-only)")
    g.add_argument("--backup", "--read-ecu", action="store_true", dest="backup",
                   help="read the whole 1 MiB flash to a .bin")
    g.add_argument("--fast", action="store_true",
                   help="read only the calibration block; loader + program come from --verify-backup, "
                        "which must match this ECU (checked first)")
    g.add_argument("--backup-out", dest="backup_out",
                   help="output file or folder (default: backups\\<ECU ID>_backup_<date>_<time>.bin)")
    g.add_argument("--verify-backup", dest="verify_backup",
                   help="reference .bin to compare the read against")

    g = ap.add_argument_group("write (needs --firmware and --arm %s)" % FLASH_CONFIRM_PHRASE)
    g.add_argument("--recover-cal", action="store_true", dest="recover_cal",
                   help="write the calibration block only")
    g.add_argument("--recover-full", action="store_true", dest="recover_full",
                   help="write calibration + program (needed for VQ_Patch code; also the recovery write)")
    g.add_argument("--firmware", help="the 1 MiB .bin image")
    g.add_argument("--arm", help='type "%s" to allow a write' % FLASH_CONFIRM_PHRASE)
    g.add_argument("--supported-cals", dest="supported_cals",
                   help="Supported Calibrations CSV (default: the "
                        "one set in Settings, else '%s' next to the launcher). It decides what may be "
                        "written: rows marked Yes, with their ECU Size and Processor, and checksum layout rows marked Yes" % ecu_profile.SUPPORTED_CSV_NAME)
    g.add_argument("--min-volts", dest="min_volts", metavar="V",
                   help="refuse the write when the battery reads below V volts, %.0f-%.0f (default: the "
                        "value set in Settings, else %.1f)" % (BATT_MIN_RANGE + (BATT_MIN_DEFAULT,)))

    g = ap.add_argument_group("patch a .bin on disk (no hardware)")
    g.add_argument("--apply-patch", dest="apply_patch",
                   help="apply a VQ_Patch .vqpatch to --firmware and write <base>_Patched.bin beside it")
    g.add_argument("--out", dest="out_path", help="apply-patch: output path")
    g.add_argument("--force", action="store_true",
                   help="apply-patch: override a guard refusal (base already carries this patch)")

    g.add_argument("--find-checksums", dest="find_checksums", metavar="FILE",
                   help="find where a .bin keeps its checksums and print a Checksum Layout cell for Supported "
                        "Calibrations")

    g = ap.add_argument_group("other")
    g.add_argument("--version", action="version", version="%s %s" % (APP_TITLE, APP_VERSION))
    g.add_argument("--shortcut", action="store_true",
                   help="make VQ_Flasher.lnk beside the launcher, with the icon, ready to pin to the taskbar "
                        "(run it again after moving the folder)")
    g.add_argument("--log", dest="log_path", help="save this run's request/response frames to a text file")
    g.add_argument("--selftest", action="store_true", help="offline logic tests (no hardware)")
    args = ap.parse_args()

    if args.supported_cals:
        _SUPPORTED_OVERRIDE[0] = args.supported_cals
    if args.min_volts is not None:
        if parse_batt_min(args.min_volts) is None:
            print("--min-volts must be a number of volts from %.0f to %.0f." % BATT_MIN_RANGE)
            return 1
        _BATT_MIN_OVERRIDE[0] = args.min_volts
    if args.selftest:
        return do_selftest()
    load_supported()                                  # sets the checksum layouts every check below uses
    if args.find_checksums:
        return do_find_checksums(args.find_checksums)
    if args.list:
        do_list()
        return 0
    simple = (("probe", do_probe), ("loader_probe", do_loader_probe), ("vin", do_vin), ("dtc", do_dtc),
              ("clear_dtc", do_clear_dtc), ("ecu_info", do_ecu_info))
    for flag, fn in simple:
        if getattr(args, flag):
            dll = resolve_dll(args.dll)
            return fn(dll) if dll else 1
    if args.shortcut:
        return do_shortcut()
    if args.apply_patch:
        import binpatch
        if not args.firmware:
            print("--apply-patch needs a base image:  --firmware <base.bin>")
            return 1
        try:
            rep = binpatch.apply_patch_file(args.firmware, args.apply_patch,
                                            out_path=args.out_path, overwrite=True,
                                            force=args.force)
        except Exception as e:
            print("Patch FAILED: %s (no file written)" % e)
            return 1
        print(binpatch.format_report(rep))
        try:
            print(ecu_profile.format_vq_patch_info(
                ecu_profile.vq_patch_info(open(rep["out_path"], "rb").read())))
        except Exception:
            pass
        return 0
    if args.backup:
        dll = resolve_dll(args.dll)
        if not dll:
            return 1
        return do_backup(dll, out_path=args.backup_out, verify_path=args.verify_backup,
                         log_path=args.log_path, fast=args.fast)
    if args.recover_cal or args.recover_full:
        _mode = "full" if args.recover_full else "cal"
        _flag = "--recover-full" if args.recover_full else "--recover-cal"
        if args.arm != FLASH_CONFIRM_PHRASE:
            print('%s writes flash on the ECU (loader-recoverable; cannot touch the loader).\n'
                  'Re-run with:  --arm "%s"' % (_flag, FLASH_CONFIRM_PHRASE))
            return 1
        dll = resolve_dll(args.dll)
        if not dll:
            return 1
        if not args.firmware:
            print('%s needs a source image:  --firmware <1MiB .bin>' % _flag)
            return 1
        return do_recover(dll, args.firmware, log_path=args.log_path, mode=_mode)
    if args.live_params:
        print("Built-in live-data parameters (calibration 19BE2A) - use these names with --monitor:\n")
        print("  %-14s %-26s %-13s %-9s %s" % ("name", "label", "group", "addr", "unit"))
        for p in LIVE_PARAMS:
            key, label, group, addr, size, signed, conv, unit = p[:8]
            m = _param_mask(p)
            print("  %-14s %-26s %-13s 0x%08X%s %s" % (key, label, group, addr,
                                                        (" &0x%02X" % m) if m else "", unit))
        print("\nYou can also give raw hex addresses, e.g. 0xFFFF2838:1 (1 byte), or one bit of a byte,"
              " e.g. 0xFFFF24A4&0x04 (neutral switch, 0/1).")
        return 0
    if args.monitor:
        dll = resolve_dll(args.dll)
        if not dll:
            return 1
        try:
            specs = _parse_watch_specs(args.monitor)
        except Exception as e:
            print("bad --monitor list (%s). Use parameter names (see --live-params) or hex, e.g. "
                  "rpm,0xFFFF2838:1" % e)
            return 1
        if not specs:
            print("--monitor needs at least one parameter or address (see --live-params)")
            return 1
        return do_monitor(dll, specs, hz=args.hz, log_path=args.log_path)
    return launch_gui()


if __name__ == "__main__":
    sys.exit(main())
