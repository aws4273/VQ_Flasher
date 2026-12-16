"""
diag.py — OBD/UDS diagnostics for the Nissan VQ40DE SH7058 ECU over the J2534 CAN transport.

All functions take an already-open transport `tp` (J2534Transport) with a .request(bytes,
timeout_ms) method that returns the response payload (response-SID first) or None. These are
the standard SAE J1979 / ISO 15765 services the ECU answers in its normal running state, so
they work with the engine running and need no security.

VIN handling: the VIN is the owner's data. We display it to the user (their own vehicle) but
never send it anywhere external and never store it in memory files.
"""

# ---- DTC decoding (SAE J2012) -------------------------------------------------
_DTC_CAT = "PCBU"

def decode_dtc(b0, b1):
    cat = _DTC_CAT[(b0 >> 6) & 3]
    return "%c%d%X%X%X" % (cat, (b0 >> 4) & 3, b0 & 0xF, (b1 >> 4) & 0xF, b1 & 0xF)

def _decode_dtc_body(body):
    """Decode the DTC list from the response body (everything AFTER the response SID).

    ISO 15765-4 Mode 03/07/0A put a DTC-COUNT byte first, then count*2 DTC bytes. The
    earlier code decoded straight from index 1 and never skipped that count byte, so with
    one or more DTCs every code was byte-shifted and mis-decoded (that is what produced a
    phantom P-code such as 'P0106' this ECM cannot actually emit).

    Robust auto-detect: a body WITH the count byte has ODD length (1 + 2n) and satisfies
    (len-1) == body[0]*2; a body of raw pairs has EVEN length and never matches. So the
    parity makes the test unambiguous for ECUs that include or omit the count byte."""
    body = bytes(body)
    if body and (len(body) - 1) == body[0] * 2 and body[0] > 0:
        body = body[1:]                      # drop the DTC-count byte
    out = []
    for i in range(0, len(body) - 1, 2):
        b0, b1 = body[i], body[i + 1]
        if (b0, b1) != (0, 0):               # skip 0000 padding
            out.append(decode_dtc(b0, b1))
    return out


# ---- services -----------------------------------------------------------------
def _ascii(bs):
    return "".join(chr(c) if 32 <= c < 127 else "." for c in bs)

def read_vin(tp):
    """OBD Mode 09 PID 02 -> 49 02 01 <17 ASCII>. Returns the VIN string or None."""
    r = tp.request([0x09, 0x02], timeout_ms=3000)
    if not r or r[0] != 0x49 or len(r) < 4:
        return None
    # layout: 49 02 <NODI> <VIN...>; some ECUs omit NODI -> try both
    for start in (3, 2):
        vin = _ascii(r[start:start + 17]).strip("\x00. ")
        if len(vin) >= 11 and vin[:1].isalnum():
            return vin
    return None

def read_dtcs(tp):
    """OBD Mode 03 (stored), 07 (pending), 0A (permanent).

    Returns dict mode -> {"codes": [str,...], "raw": "43 .."} , or None if the mode is
    unsupported / no response. `raw` is the exact response bytes so a reading can be
    verified against an independent scan tool."""
    result = {}
    for name, mode in (("stored", 0x03), ("pending", 0x07), ("permanent", 0x0A)):
        r = tp.request([mode], timeout_ms=3000)
        if r and r[0] == mode + 0x40:
            result[name] = {"codes": _decode_dtc_body(r[1:]),
                            "raw": " ".join("%02X" % c for c in r)}
        else:
            result[name] = None            # not supported / no response
    return result

def clear_dtcs(tp):
    """OBD Mode 04 -> clears DTCs + freeze frames + readiness. Returns True on 44."""
    r = tp.request([0x04], timeout_ms=3000)
    return bool(r and r[0] == 0x44)

def read_ecu_info(tp):
    """Pull identification: Mode 09 Cal ID (04), CVN (06), ECU name (0A), plus the in-flash
    cal-ID string at 0x8204 if readable via 0x23 in session 0xFB. Returns a dict."""
    info = {}
    # Mode 09 PID 04 = Calibration IDs (16-byte ASCII blocks)
    r = tp.request([0x09, 0x04], timeout_ms=3000)
    if r and r[0] == 0x49 and len(r) > 3:
        info["cal_id"] = _ascii(r[3:]).strip("\x00. ")
    # Mode 09 PID 06 = CVN (4-byte calibration verification numbers)
    r = tp.request([0x09, 0x06], timeout_ms=3000)
    if r and r[0] == 0x49 and len(r) > 3:
        info["cvn"] = r[3:].hex().upper()
    # Mode 09 PID 0A = ECU name
    r = tp.request([0x09, 0x0A], timeout_ms=3000)
    if r and r[0] == 0x49 and len(r) > 3:
        info["ecu_name"] = _ascii(r[3:]).strip("\x00. ")
    return info

def read_obd_calid(tp):
    """The standard OBD Cal ID (Mode 09 PID 04), normalized ('19BE2A'), or None. One request; it answers only in
    the default session. Every OBD-compliant ECU reports it, so it also identifies ECUs whose own ECU ID is not
    at 0x8204."""
    try:
        r = tp.request([0x09, 0x04], timeout_ms=3000)
    except Exception:
        return None
    if r and r[0] == 0x49 and len(r) > 3:
        cid = "".join(_ascii(r[3:]).strip("\x00. ").split()).upper()
        return cid or None
    return None


def end_session(tp):
    """Return the ECU to its default session (10 81). This ECU answers the OBD services (Mode 01 PIDs such as
    the voltage, Mode 03/07/0A trouble codes) ONLY in the default session - not in 0xFB, which every flash/RAM
    read (0x23) opens (analysis 2l, confirmed on the vehicle). Call it after 0xFB reads. True when acknowledged."""
    try:
        r = tp.request([0x10, 0x81], timeout_ms=800)
        return bool(r and r[0] == 0x50)
    except Exception:
        return False


def pid_supported(tp, pid):
    """True / False from the ECU's supported-PID list (Mode 01 PID 00/20/40/...), None when it does not answer."""
    base = ((pid - 1) // 0x20) * 0x20
    try:
        r = tp.request([0x01, base], timeout_ms=1500)
    except Exception:
        return None
    if not (r and len(r) >= 6 and r[0] == 0x41 and r[1] == base):
        return None
    i = pid - base - 1
    return bool(r[2 + i // 8] & (0x80 >> (i % 8)))


def read_module_voltage(tp):
    """OBD Mode 01 PID 42 (control module voltage): the supply voltage the ECU itself measures, in volts
    ((A*256 + B) / 1000). Answered only by the running application in its DEFAULT session - not by the loader,
    and not while session 0xFB is open (see end_session). Returns None when the ECU does not answer it or the
    value is implausible."""
    try:
        r = tp.request([0x01, 0x42], timeout_ms=1500)
    except Exception:
        return None
    if not (r and len(r) >= 4 and r[0] == 0x41 and r[1] == 0x42):
        return None
    v = (r[2] * 256 + r[3]) / 1000.0
    return v if 3.0 <= v <= 30.0 else None


def read_flash_calid(tp):
    """The ECU ID at 0x8204: 11 characters stored TWICE back to back (0x8204-0x820E and 0x820F-0x8219, analysis
    2aq.5; e.g. '19BE2A00000'). Reads all 22 bytes via 0x23 in session 0xFB. Returns the ID when both copies match
    (the same rule the ECU's own 0x21 handlers use), '<copy 1> / <copy 2> (the two copies differ)' when they do not,
    '' when the area is blank, or None when it could not be read."""
    raw = read_flash(tp, 0x8204, 22)
    if raw is None:
        return None
    c1, c2 = raw[:11], raw[11:22]
    if c1 == c2 and 0xFF not in c1:
        return _ascii(c1).strip("\x00. ")
    if set(raw) <= {0xFF, 0x00}:
        return ""
    return "%s / %s (the two copies differ)" % (_ascii(c1), _ascii(c2))


def read_flash(tp, a0, n, session=True):
    """Read n bytes of flash from a0 via 0x23 in session 0xFB, using the largest read size the ECU answers in
    full (n itself, then 0x80 / 0x40 / 0x20). Returns bytes, or None if the ECU would not give them."""
    try:
        if session:
            s = tp.request([0x10, 0xFB], timeout_ms=1500)
            if not (s and s[0] == 0x50):
                return None
        for step in (n, 0x80, 0x40, 0x20):
            step = min(step, n)
            out = bytearray()
            for a in range(a0, a0 + n, step):
                k = min(step, a0 + n - a)
                r = tp.request([0x23, (a >> 24) & 0xFF, (a >> 16) & 0xFF, (a >> 8) & 0xFF, a & 0xFF,
                                (k >> 8) & 0xFF, k & 0xFF], timeout_ms=2000)
                if not (r and r[0] == 0x63 and len(r) >= 1 + k):
                    out = None
                    break
                out += bytes(r[1:1 + k])
            if out is not None:
                return bytes(out)
    except Exception:
        pass
    return None


def read_chip_id(tp, session=True, search=True):
    """The chip ID the ECU's loader carries ('SH705828N'), read via 0x23 in session 0xFB: the ID block at 0x50B4
    first and, with search=True, the whole loader (32 KiB) when it is not there. Returns (chip, readable):
    chip is the text or None; readable is False when the ECU would not give the bytes at all."""
    import ecu_profile
    a, n = ecu_profile.LOADER_BLOCK
    raw = read_flash(tp, a, n, session=session)
    if raw is None:
        return None, False
    chip = ecu_profile.find_chip_id(raw)
    if chip or not search:
        return chip, True
    lo, hi = ecu_profile.LOADER_SPAN
    raw = read_flash(tp, lo, hi - lo, session=False)
    return (ecu_profile.find_chip_id(raw) if raw is not None else None), True


def read_patch_info_image(tp):
    """The ECU's VQ_Patch header (8 bytes @0x13D02) and TUNE_INFO block, placed at their addresses in a 1 MiB buffer
    of 0xFF (so ecu_profile's decoders work on it unchanged). Returns (buffer, ok_header, ok_tuneinfo)."""
    import ecu_profile
    img = bytearray([0xFF]) * ecu_profile.ROM_SIZE
    h = read_flash(tp, ecu_profile.VQP_HDR_ADDR, ecu_profile.VQP_HDR_LEN)
    if h is not None:
        img[ecu_profile.VQP_HDR_ADDR:ecu_profile.VQP_HDR_ADDR + ecu_profile.VQP_HDR_LEN] = h
    ti = read_flash(tp, ecu_profile.TUNEINFO_ADDR, ecu_profile.TUNEINFO_LEN, session=False)
    if ti is not None:
        img[ecu_profile.TUNEINFO_ADDR:ecu_profile.TUNEINFO_ADDR + ecu_profile.TUNEINFO_LEN] = ti
    return img, h is not None, ti is not None


def read_program_fingerprint(tp):
    """The ECU's program fingerprint (ecu_profile.app_fingerprint) and VQ_Patch header, read with 0x23 in session
    0xFB (application only - the loader has no 0x23). Returns (fingerprint tuple, header-line) or (None, None)."""
    import ecu_profile
    img = bytearray([0xFF]) * ecu_profile.ROM_SIZE
    first = True
    for a, n in ecu_profile.APP_FP_READS + ((ecu_profile.VQP_HDR_ADDR, ecu_profile.VQP_HDR_LEN),):
        d = read_flash(tp, a, n, session=first)
        first = False
        if d is None:
            return None, None
        img[a:a + n] = d
    return ecu_profile.app_fingerprint(img), ecu_profile.format_vq_header(img)
