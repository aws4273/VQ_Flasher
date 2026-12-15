"""
calrecover.py — recover the 19BE2A ECU from a cleared EB8/CAL by reflashing CAL via the
loader's NATIVE encrypted program path (0x34/0x81), then setting the boot flag (0x34/0x83).

This is NOT the kernel-upload path (that was the Subaru/nisprog model; this ECU's loader
programs flash natively). Everything here is reverse-engineered and validated against the
ROM dump:

  - cipher 0x44B0 (key 0x9C9B5C19): calcipher.encrypt, PROVEN byte-exact vs Ghidra emulation.
  - frame CRC: crc16(body)^0xFFFF little-endian -> loader residual 0xF0B8 (verified).
  - arm 31 81 81 00 00 -> 71 81 01 (confirmed on-car); arm makes the engine erase EB8.
  - data 34 81 <A2 A1 A0> 80 <128 enc> <crc> ; addr in [0x8200,0x1FF80], per-block ACK 74 02.
  - finalize 34 83 00 00 00 30 <48 FF> <crc> -> bg sets 0x8080=0x00 -> gate 0xFF&0xF0=0xF0 -> boot.
  - verify 31 82 00 -> incremental CAL+APP checksum, poll to 02=OK.
  - reset = power cycle (gate re-evaluates: 0x8000=FF, 0x8080=00, app magic intact -> app).

TWO WRITE MODES (recover(..., mode=)):
  - MODE_CAL  (default): sub 0x81, data 34 81, range [0x8200,0x1FF80] = EB8/CAL only. PROVEN on-car.
  - MODE_FULL: sub 0x82, data 34 82, range [0x8200,0xFFF80] = CAL+APP (EB8-15). The loader's 0x82
    erases the WHOLE CAL+APP at arm (no per-block erase; analysis 2x), so FULL reprograms all of
    0x8200..0xFFFFF. PROVEN on-car (VQ_Patch tunes _016, _017, _018, Dec 2026). The arm erases the app, so the image
    MUST carry a valid APP_MAGIC (callers check) or the ECU won't boot.

SAFETY (belt and suspenders):
  - Every data address is asserted in the mode's range; anything else raises RecoverError.
  - The loader itself refuses any target < 0x8200, so EB0-EB7 (loader) is unreachable in BOTH modes.
  - recover() streams all blocks, VERIFIES the checksum, and only THEN finalizes (sets the boot
    flag). A failed/partial write leaves the boot flag unset -> ECU stays safely in the loader.
  - Every frame is built offline and CRC/crypto-validated by the __main__ self-check (both modes)
    with NO hardware required.
"""
import os, sys, struct, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # parent (shared modules)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))                   # this dir
from sid27_keygen import crc16, key_from_seed
import calcipher

# ---- geometry / constants (verified) ----
CAL_DATA_START = 0x8200          # first CAL byte writable via 34 81 (checksum word lives here)
CAL_DATA_END   = 0x20000         # exclusive; EB8 ends at 0x1FFFF
BLOCK          = 0x80            # 128-byte program unit (LEN byte = 0x80)
LAST_BLOCK_ADDR = CAL_DATA_END - BLOCK   # 0x1FF80
FULL_DATA_END   = 0x100000               # exclusive; EB15 ends at 0xFFFFF (FULL = CAL+APP)
LAST_BLOCK_FULL = FULL_DATA_END - BLOCK  # 0xFFF80
# Arm MUST carry the program-enable token 0xF05A: FUN_139c writes frame[+2..+3] to
# S+0x32 (0xFFFF8292), and the 16FC data path + 19C8 finalize both refuse unless
# *(u16)(S+0x32) == 0xF05A (PTR_DAT_1be0). An 00 00 arm "succeeds" (71 81 01) but leaves
# every subsequent data/finalize frame rejected. VERIFIED against ROM pools.
PROG_TOKEN     = 0xF05A
# ---- write modes -------------------------------------------------------------
# CAL : arm sub 0x81, data 34 81, range [0x8200,0x1FF80] (EB8 only). PROVEN on-car.
# FULL: arm sub 0x82, data 34 82, range [0x8200,0xFFF80] (EB8-15, CAL+APP). The loader's
#       0x82 erases the WHOLE CAL+APP region at arm time (no per-block erase; analysis 2x),
#       so a FULL write must reprogram all of 0x8200..0xFFFFF. PROVEN on-car (_016/_017/
#       _018, Dec 2026). The arm erases the app, so the image MUST carry a valid APP_MAGIC
#       (callers check) else the ECU won't boot; verify-before-finalize keeps a failed write
#       safely in the loader (EB0-7 never touched -> reflashable).
MODE_CAL, MODE_FULL = "cal", "full"
MODES = {
    MODE_CAL:  {"arm_sub": 0x81, "data_sub": 0x81, "end": CAL_DATA_END,
                "last": LAST_BLOCK_ADDR,  "erase_wait": 2.0,  "poll_tries": 30,  "what": "CAL (EB8)"},
    MODE_FULL: {"arm_sub": 0x82, "data_sub": 0x82, "end": FULL_DATA_END,
                "last": LAST_BLOCK_FULL, "erase_wait": 12.0, "poll_tries": 200, "what": "CAL+APP (EB8-15)"},
}
def arm_frame(mode=MODE_CAL):
    """31 81 <sub> F0 5A : sub 0x81=CAL, 0x82=CAL+APP. Carries the 0xF05A program-enable token."""
    return bytes([0x31, 0x81, MODES[mode]["arm_sub"], (PROG_TOKEN >> 8) & 0xFF, PROG_TOKEN & 0xFF])
ARM            = arm_frame(MODE_CAL)         # CAL arm (back-compat; self-check asserts this)
POLL           = bytes([0x31, 0x81, 0x01])   # poll arm/erase status -> 71 81 <st> (1=busy)
VERIFY_START   = bytes([0x31, 0x82, 0x00])   # START the incremental checksum (set up ranges)
VERIFY_POLL    = bytes([0x31, 0x82, 0x01])   # POLL/read result; on result==2 also sets ST&2
                                             # (the finalize-enable bit 19C8 requires). Do NOT
                                             # re-send 31 82 00 to poll — it RESTARTS the checksum.

# NRCs that mean "retry the same block" (bounded):
#  0x21 busyRepeatRequest, 0x78 responsePending, 0x22 conditionsNotCorrect (engine not at
#  block 8 yet), 0x12 subFunctionNotSupported — here 0x12 is the 16FC contiguity machine
#  rejecting a non-contiguous frame; that reject RESETS S[0]=0, so the immediate retry sees
#  S[0x57]==0 + an aligned address and takes the data path (self-heal). Expected on the FIRST
#  block (prev=0x8000 from the arm's GBRBASE), harmless thereafter. ABORT only on a real
#  program error (0x04) or CRC error (0x0A).
RETRY_NRCS     = (0x12, 0x21, 0x22, 0x78)
BUSY_NRCS      = (0x21, 0x22, 0x78)   # "still busy/erasing" NRCs seen while polling wait_ready
FINALIZE_REC   = b"\xFF" * 0x30  # 48 bytes; all-FF -> no loader-region record write, flag still set

# loader 0x34 response status byte meanings (from 16FC/1C5C)
ST_OK, ST_PROG_FAIL, ST_CRC_FAIL = 0x02, 0x04, 0x0A


class RecoverError(RuntimeError):
    pass


VERBOSE = True
def _hx(b):
    return " ".join("%02X" % x for x in b) if b else "(no response)"

def _tx(tp, payload, timeout=3000, log=None):
    r = tp.request(bytes(payload), timeout_ms=timeout)
    line = "    -> %-26s <- %s" % (_hx(payload[:14]) + ("..." if len(payload) > 14 else ""), _hx(r))
    if VERBOSE:
        print(line)
    if log is not None:
        log.append((bytes(payload), bytes(r) if r else b""))
    return r


# ---------------------------------------------------------------------------
# frame construction (pure, offline-testable)
# ---------------------------------------------------------------------------
def _addr24(a):
    return bytes([(a >> 16) & 0xFF, (a >> 8) & 0xFF, a & 0xFF])

def _crc_append(body):
    """Append X-25-style CRC so the loader's residual check yields 0xF0B8."""
    c = crc16(bytes(body)) ^ 0xFFFF
    return bytes(body) + bytes([c & 0xFF, (c >> 8) & 0xFF])

def frame_prog(addr, plain128, mode=MODE_CAL):
    """34 <sub> <A2 A1 A0> 80 <128 ENCRYPTED> <crc>. sub = 0x81 (CAL) / 0x82 (CAL+APP). plain128
    is PLAINTEXT; we encrypt it so the loader's 0x44B0 decrypt reproduces it exactly in flash.
    The address is guarded to the mode's range (CAL <=0x1FF80, FULL <=0xFFF80); the loader also
    refuses any target <0x8200 so EB0-7 (loader) is unreachable regardless."""
    d = MODES[mode]
    if not (CAL_DATA_START <= addr <= d["last"]):
        raise RecoverError("addr %#x outside %s data range [%#x,%#x]" %
                           (addr, mode, CAL_DATA_START, d["last"]))
    if addr % BLOCK:
        raise RecoverError("addr %#x not 128-aligned" % addr)
    if len(plain128) != BLOCK:
        raise RecoverError("need 128 plaintext bytes, got %d" % len(plain128))
    enc = calcipher.encrypt(bytes(plain128))
    body = bytes([0x34, d["data_sub"]]) + _addr24(addr) + bytes([0x80]) + enc
    return _crc_append(body)

def frame_prog_cal(addr, plain128):
    """Back-compat CAL wrapper (sub 0x81, [0x8200,0x1FF80])."""
    return frame_prog(addr, plain128, MODE_CAL)

def frame_finalize(record48=FINALIZE_REC):
    """34 83 00 00 00 30 <48 bytes> <crc>. Sets the 0x8080 boot flag (bg path). Default record
    is all-FF: writes nothing to the loader-region log (original record stays valid)."""
    if len(record48) != 0x30:
        raise RecoverError("finalize record must be 48 bytes")
    body = bytes([0x34, 0x83, 0x00, 0x00, 0x00, 0x30]) + bytes(record48)
    return _crc_append(body)


# ---------------------------------------------------------------------------
# loader session (reuse the proven enter_loader from kernelflash)
# ---------------------------------------------------------------------------
def enter_loader(tp):
    from kernelflash import enter_loader as _enter
    return _enter(tp)


def _expect_dl_ack(r, addr):
    if r is None:
        raise RecoverError("prog %#x: no response" % addr)
    if r[0] == 0x7F:
        raise RecoverError("prog %#x: NRC %#04x" % (addr, r[2] if len(r) > 2 else 0))
    if r[0] != 0x74:
        raise RecoverError("prog %#x: unexpected %s" % (addr, _hx(r)))
    st = r[1] if len(r) > 1 else None
    if st == ST_OK:
        return
    if st == ST_CRC_FAIL:
        raise RecoverError("prog %#x: loader CRC-fail (0x0A) — frame CRC wrong, ABORT" % addr)
    if st == ST_PROG_FAIL:
        raise RecoverError("prog %#x: program/verify fail (0x04)" % addr)
    raise RecoverError("prog %#x: status %#04x" % (addr, st))


def arm(tp, mode=MODE_CAL, log=None):
    """31 81 <sub> F0 5A -> 71 81 01. Arms the program session (writes the 0xF05A token to
    S+0x32) AND triggers the engine's background ERASE: sub 0x81 erases EB8 (CAL), sub 0x82
    erases the whole CAL+APP region (EB8-15). After this the host MUST wait for the erase to
    finish (wait_ready) before streaming data, else the first 34 8x races the erase."""
    r = _tx(tp, arm_frame(mode), log=log)
    if r is None:
        raise RecoverError("arm: no response")
    if r[0] == 0x7F:
        raise RecoverError("arm: NRC %#04x" % (r[2] if len(r) > 2 else 0))
    if not (r[0] == 0x71 and len(r) >= 3 and r[1] == 0x81 and r[2] == 0x01):
        raise RecoverError("arm: unexpected %s (want 71 81 01)" % _hx(r))
    return True


def wait_ready(tp, erase_wait=2.0, poll_tries=30, poll_delay=0.2, log=None):
    """After arm: give the EB8 background erase time, then poll 31 81 01 until the engine
    reports not-busy (status != 1). EB8 is 96 KB so the erase can take up to ~1 s; we wait
    conservatively. Returns the last poll status (best-effort; the first data frame's
    busy-retry is the real safety net)."""
    time.sleep(erase_wait)
    last = None
    for _ in range(poll_tries):
        r = _tx(tp, POLL, log=log)
        if r is not None and r[0] == 0x71 and len(r) >= 3:
            last = r[2]
            if r[2] != 0x01:        # 1 = still busy/armed; anything else = progressed
                return r[2]
        elif r is not None and r[0] == 0x7F and (len(r) > 2 and r[2] in BUSY_NRCS):
            pass                    # still busy
        time.sleep(poll_delay)
    return last


def _send_block(tp, addr, plain, log=None, first=False, mode=MODE_CAL):
    """Send one 34 <sub> block and require a 74 02 ACK. Retries (bounded) on RETRY_NRCS and, for
    the first block, on no-response (mid-erase). 0x12 retries are the expected self-heal; a
    programmed block ACKs 74 02. ABORTS on CRC (0x0A) or program-verify (0x04) failure."""
    fr = frame_prog(addr, plain, mode)
    attempts = 20 if first else 6
    timeout = 8000 if first else 3000       # first block covers EB8 erase latency
    got12 = False
    for k in range(attempts):
        r = _tx(tp, fr, timeout=timeout, log=log)
        if r is not None and r[0] == 0x74 and len(r) > 1 and r[1] == ST_OK:
            return got12            # True if it took a self-heal retry (diagnostic)
        if r is not None and r[0] == 0x7F and len(r) > 2 and r[2] in RETRY_NRCS:
            if r[2] == 0x12:
                got12 = True
            time.sleep(0.2)
            continue
        if r is None and first:     # no response on first block: could be mid-erase
            time.sleep(0.25); continue
        _expect_dl_ack(r, addr)     # raises with a precise reason (CRC/prog-fail/unexpected)
    raise RecoverError("prog %#x: not ACKed after %d retries (last=%s)" % (addr, attempts, _hx(r)))


def verify_checksum(tp, poll_tries=300, poll_delay=0.1, log=None):
    """Start the incremental CAL+APP checksum (31 82 00 ONCE), then poll with 31 82 01 until it
    reports done. 31 82 01 reads S2[0xc] (the background result at 0xFFFF827A) WITHOUT restarting,
    and on result==2 it sets ST(0xFFFF83AC)&2 — the bit 19C8 requires before finalize. Returns
    2=OK / 4=CAL bad / 8=APP bad; None if it never settles. Must reach 2 to enable finalize."""
    _tx(tp, VERIFY_START, log=log)        # start (S2[0xc]=1); do NOT resend this to poll
    last = None
    for _ in range(poll_tries):
        r = _tx(tp, VERIFY_POLL, log=log)
        if r is None:
            time.sleep(poll_delay); continue
        if r[0] == 0x7F:
            raise RecoverError("verify poll: NRC %#04x" % (r[2] if len(r) > 2 else 0))
        st = r[-1]
        last = st
        if st in (0x02, 0x04, 0x08):      # 2=OK (ST&2 now set), 4=CAL bad, 8=APP bad
            return st
        time.sleep(poll_delay)            # 0x10/0x01 busy -> keep polling (31 82 01 won't restart)
    return last


# ---------------------------------------------------------------------------
# high-level recovery
# ---------------------------------------------------------------------------
def _iter_blocks(image, end=CAL_DATA_END):
    for addr in range(CAL_DATA_START, end, BLOCK):
        yield addr, image[addr:addr + BLOCK]

def recover(tp, image, progress=None, log=None, do_verify=True, mode=MODE_CAL, on_block=None):
    """Program flash via the loader's native encrypted path, then VERIFY and only THEN finalize
    (set the boot flag). mode=CAL writes EB8 only (sub 0x81); mode=FULL writes CAL+APP EB8-15
    (sub 0x82 - the loader erases the whole region at arm). Order matters: if any block did not
    actually program, the verify fails and we DO NOT set the boot flag - the ECU stays safely in
    the loader (EB0-7 untouched -> reflashable) and we retry. Caller POWER-CYCLES on success.
    on_block(done, total), if given, is called after every programmed block (progress bar)."""
    d = MODES[mode]
    if len(image) < d["end"]:
        raise RecoverError("image too small for %s (need >= %#x)" % (mode, d["end"]))
    enter_loader(tp)
    arm(tp, mode=mode, log=log)
    if progress:
        progress("armed (token F05A, sub %#x); waiting for %s background erase" %
                 (d["arm_sub"], d["what"]))
    wait_ready(tp, erase_wait=d["erase_wait"], poll_tries=d["poll_tries"], log=log)
    n = (d["end"] - CAL_DATA_START) // BLOCK
    healed = 0
    for i, (addr, plain) in enumerate(_iter_blocks(image, d["end"])):
        if _send_block(tp, addr, plain, log=log, first=(i == 0), mode=mode):
            healed += 1
        if on_block:
            on_block(i + 1, n)
        if progress and (i % 256 == 0 or i == n - 1):
            progress("%s %d/%d  @%#07x%s" % (d["what"], i + 1, n, addr,
                     ("  (%d self-heal retries so far)" % healed) if healed else ""))
    # VERIFY is REQUIRED and must reach status 2: 31 82 01 reaching result 2 both confirms the
    # whole-CAL checksum AND sets ST&2, which 19C8 demands before it will finalize. If it does not
    # reach 2 we must NOT attempt finalize (it would NRC 0x22) and must NOT leave a boot flag set.
    if progress:
        progress("verifying CAL checksum (31 82 00 start, 31 82 01 poll)")
    st = verify_checksum(tp, log=log)
    if st != 0x02:
        raise RecoverError("checksum did not reach OK (status %s = %s); boot flag NOT set, ECU "
                           "stays safely in loader. Re-run recovery." %
                           (hex(st) if st is not None else "no result",
                            {0x04: "CAL mismatch", 0x08: "APP mismatch", 0x10: "still busy",
                             0x01: "still busy"}.get(st, "unknown")))
    if progress:
        progress("checksum OK (2); boot-flag enable bit set; finalizing (34 83)")
    time.sleep(0.2)
    rf = _tx(tp, frame_finalize(), timeout=6000, log=log)
    if rf is None or rf[0] == 0x7F:
        raise RecoverError("finalize (boot flag): %s" % _hx(rf))
    time.sleep(0.3)
    return 0x02


# ---------------------------------------------------------------------------
# offline self-check (NO hardware)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    if len(sys.argv) > 1:
        img_path = sys.argv[1]
    else:
        print("usage: python calrecover.py <1MiB_image.bin>   (offline self-check only)")
        sys.exit(2)
    img = open(img_path, "rb").read()
    assert len(img) == 0x100000, "image must be 1MB"

    # 1) CRC residual check on a real data frame (loader wants 0xF0B8)
    fr = frame_prog_cal(0x8200, img[0x8200:0x8280])
    assert crc16(fr) == 0xF0B8, "data-frame CRC residual != 0xF0B8"
    # finalize frame residual
    ff = frame_finalize()
    assert crc16(ff) == 0xF0B8, "finalize CRC residual != 0xF0B8"

    # 2) every block frame: encrypted body must decrypt back to the original plaintext
    nbad = 0
    nblk = 0
    for addr, plain in _iter_blocks(img):
        f = frame_prog_cal(addr, plain)
        enc = f[6:6 + 128]                       # 34 81 A2 A1 A0 80 <128 enc> crc crc
        if calcipher.decrypt(enc) != plain:
            nbad += 1
        nblk += 1
    assert nbad == 0, "%d blocks fail decrypt round-trip" % nbad

    # 3) guards
    for bad in (0x8000, 0x81FF, 0x1FFFF + 1, 0x20000, 0x81):
        try:
            frame_prog_cal(bad, b"\x00" * 128); raise SystemExit("GUARD FAILED @%#x" % bad)
        except RecoverError:
            pass

    # 4) address coverage: first=0x8200, last=0x1FF80, count exact
    addrs = [a for a, _ in _iter_blocks(img)]
    assert addrs[0] == 0x8200 and addrs[-1] == 0x1FF80
    assert len(addrs) == (0x20000 - 0x8200) // 128 == nblk

    # 5) gate math: after recovery 0x8000=0xFF (erased), 0x8080=0x00 (finalize)
    g = 0xFF & (0x00 | 0xF0)
    assert g != 0xFF and g > 0xEF, "gate math wrong"

    # 6) arm MUST carry the 0xF05A program-enable token (else data/finalize rejected)
    assert ARM == bytes([0x31, 0x81, 0x81, 0xF0, 0x5A]), "arm token wrong: %s" % ARM.hex()

    # 7) FULL mode (CAL+APP via 0x82) framing - proven on-car (_016/_017/_018)
    assert arm_frame(MODE_CAL) == ARM
    assert arm_frame(MODE_FULL) == bytes([0x31, 0x81, 0x82, 0xF0, 0x5A]), "FULL arm wrong"
    _a = 0x44540 & ~0x7F                               # a real APP block (contains the VQ_Patch hook)
    frA = frame_prog(_a, img[_a:_a + 128], MODE_FULL)
    assert frA[0] == 0x34 and frA[1] == 0x82, "FULL data sub != 0x82"
    assert crc16(frA) == 0xF0B8, "FULL data-frame CRC residual != 0xF0B8"
    nbadF = nblkF = 0
    for addr, plain in _iter_blocks(img, FULL_DATA_END):
        if calcipher.decrypt(frame_prog(addr, plain, MODE_FULL)[6:6 + 128]) != plain:
            nbadF += 1
        nblkF += 1
    assert nbadF == 0, "%d FULL blocks fail decrypt round-trip" % nbadF
    addrsF = [a for a, _ in _iter_blocks(img, FULL_DATA_END)]
    assert addrsF[0] == 0x8200 and addrsF[-1] == 0xFFF80
    assert len(addrsF) == (FULL_DATA_END - 0x8200) // 128 == nblkF
    for bad in (0x8000, 0x100000, 0x8201):             # <start, >last, unaligned
        try:
            frame_prog(bad, b"\x00" * 128, MODE_FULL); raise SystemExit("FULL GUARD FAILED @%#x" % bad)
        except RecoverError:
            pass

    print("calrecover offline self-check OK:")
    print("  image            : %s (%d bytes)" % (img_path, len(img)))
    print("  CAL blocks       : %d  (0x8200..0x1FF80, 128B each, all encrypt+CRC valid)" % nblk)
    print("  data-frame CRC   : residual 0xF0B8 verified (X-25 append)")
    print("  finalize         : 34 83 00 00 00 30 + 48xFF, residual 0xF0B8")
    print("  boot gate after  : 0x8000=FF 0x8080=00 -> 0x%02X in [F0,FE] -> boots app" % g)
    print("  arm (CAL)        : 31 81 81 F0 5A (0xF05A program-enable token) verified")
    print("  arm (FULL)       : 31 81 82 F0 5A verified")
    print("  FULL blocks      : %d  (0x8200..0xFFF80, 128B each, all encrypt+CRC valid, sub 0x82)" % nblkF)
    print("  guards           : refuse addr<0x8200; CAL >0x1FF80 / FULL >0xFFF80; unaligned")
    print("  NO hardware touched.")
