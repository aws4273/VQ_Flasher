#!/usr/bin/env python3
"""
transport.py - message transport for VQ_Flasher (Nissan VQ40DE, SH7058 ECU).

J2534Transport talks to real hardware over a SAE J2534 pass-thru adapter (any
ISO15765/CAN-capable device: Wi-Fi dongles, USB adapters, etc.) on an
ISO15765 (CAN) channel.

Interface (what the actions in gui.py, diag.py and calrecover.py rely on):
    t.open()                      # acquire the device
    t.connect()                   # open the CAN channel + flow-control filter
    t.request(payload, timeout)   # send a KWP request, return the response
                                  #   payload/response are KWP bytes (no CAN id)
    t.disconnect(); t.close()
    t.describe()                  # one-line human description

discover_adapters() / dll_bits() list the installed adapters and their bitness.
"""

import ctypes as C
import time

from ecu_profile import (
    CAN_BAUD, REQ_ID_PHYS, RESP_ID,
    NEGATIVE_RESPONSE, NRC_RESPONSE_PENDING,
)


class TransportError(RuntimeError):
    pass


# ============================================================================
# J2534 real-hardware transport
# ============================================================================
ISO15765 = 6
FLOW_CONTROL_FILTER = 3
ISO15765_FRAME_PAD = 0x40
CLEAR_RX_BUFFER = 8
SET_CONFIG = 0x02          # PassThruIoctl: apply a list of channel config parameters (J2534 v04.04;
                           # 0x04 is FIVE_BAUD_INIT - drivers ignored it, so STmin/BS were never set)
ISO15765_BS = 0x1E         # flow-control block size the adapter sends while receiving
ISO15765_STMIN = 0x1F      # flow-control separation time (STmin) the adapter sends
ERR_TIMEOUT = 0x09
ERR_BUFFER_EMPTY = 0x10
ERR_BUFFER_FULL = 0x11   # more msgs waiting than fit this read; not a failure


class PASSTHRU_MSG(C.Structure):
    _fields_ = [
        ("ProtocolID", C.c_ulong),
        ("RxStatus", C.c_ulong),
        ("TxFlags", C.c_ulong),
        ("Timestamp", C.c_ulong),
        ("DataSize", C.c_ulong),
        ("ExtraDataIndex", C.c_ulong),
        ("Data", C.c_ubyte * 4128),
    ]

    @classmethod
    def make(cls, protocol, txflags, payload):
        m = cls()
        m.ProtocolID = protocol
        m.TxFlags = txflags
        m.DataSize = len(payload)
        for i, b in enumerate(payload):
            m.Data[i] = b
        return m

    def to_bytes(self):
        return bytes(self.Data[:self.DataSize])


class SCONFIG(C.Structure):
    _fields_ = [("Parameter", C.c_ulong), ("Value", C.c_ulong)]


class SCONFIG_LIST(C.Structure):
    _fields_ = [("NumOfParams", C.c_ulong), ("ConfigPtr", C.POINTER(SCONFIG))]


class J2534Transport:
    def __init__(self, dll_path, req_id=REQ_ID_PHYS, resp_id=RESP_ID, baud=CAN_BAUD):
        self.dll_path = dll_path
        self.req_id = req_id
        self.resp_id = resp_id
        self.baud = baud
        self.lib = None
        self.dev = C.c_ulong(0)
        self.ch = C.c_ulong(0)
        self._opened = False       # PassThruOpen succeeded. A device ID of 0 is valid (some adapters return it).
        self._connected = False

    def describe(self):
        return "J2534 adapter: %s (CAN %d, req 0x%03X resp 0x%03X)" % (
            self.dll_path, self.baud, self.req_id, self.resp_id)

    @staticmethod
    def _bitness(dll_path):
        import struct
        with open(dll_path, "rb") as f:
            f.seek(0x3C)
            pe = struct.unpack("<I", f.read(4))[0]
            f.seek(pe + 4)
            machine = struct.unpack("<H", f.read(2))[0]
        return 64 if machine == 0x8664 else 32

    def open(self):
        dll64 = self._bitness(self.dll_path) == 64
        py64 = (C.sizeof(C.c_void_p) == 8)
        if dll64 != py64:
            raise TransportError(
                "Bitness mismatch: DLL is %d-bit but Python is %d-bit. Most "
                "adapter DLLs are 32-bit - run this tool with 32-bit Python."
                % (64 if dll64 else 32, 64 if py64 else 32))
        self.lib = C.WinDLL(self.dll_path)
        no_id = 0xFFFFFFFF                 # sentinel: still here after success = the driver gave no ID
        self.dev = C.c_ulong(no_id)
        self._check(self.lib.PassThruOpen(None, C.byref(self.dev)), "PassThruOpen")
        self._opened = True
        if self.dev.value == no_id:
            self.close()
            raise TransportError(
                "PassThruOpen succeeded but returned no device handle - the "
                "adapter is not reachable. For a Wi-Fi adapter, confirm the PC "
                "has joined the adapter's network and that the adapter's own "
                "app/driver can connect to it first.")

    def last_error(self):
        if self.lib is None:
            return ""
        buf = C.create_string_buffer(160)
        try:
            self.lib.PassThruGetLastError(buf)
            return buf.value.decode("ascii", "replace")
        except Exception:
            return ""

    def _check(self, rc, what):
        if rc == 0:
            return
        raise TransportError("%s failed rc=0x%X %s" %
                             (what, rc, self.last_error()))

    def connect(self):
        """Open the CAN channel. On failure the device is released too, so the next attempt does not
        get "Device is already open" (callers return straight after a failed open/connect)."""
        try:
            self._connect()
        except Exception:
            self.disconnect()
            self.close()
            raise

    def _connect(self):
        self._check(self.lib.PassThruConnect(self.dev, ISO15765, 0, self.baud,
                                             C.byref(self.ch)), "PassThruConnect")
        # NOTE: a channel ID of 0 can be valid; do not treat it as a failure.
        # The real test of the link is whether a message actually sends below.
        self._connected = True
        mask = PASSTHRU_MSG.make(ISO15765, ISO15765_FRAME_PAD, [0, 0, 0x07, 0xFF])
        patt = PASSTHRU_MSG.make(ISO15765, ISO15765_FRAME_PAD,
                                 [0, 0, (self.resp_id >> 8) & 0xFF, self.resp_id & 0xFF])
        flow = PASSTHRU_MSG.make(ISO15765, ISO15765_FRAME_PAD,
                                 [0, 0, (self.req_id >> 8) & 0xFF, self.req_id & 0xFF])
        fid = C.c_ulong(0)
        self._check(self.lib.PassThruStartMsgFilter(self.ch, FLOW_CONTROL_FILTER,
                    C.byref(mask), C.byref(patt), C.byref(flow), C.byref(fid)),
                    "PassThruStartMsgFilter")
        self.lib.PassThruIoctl(self.ch, CLEAR_RX_BUFFER, None, None)

    def set_iso15765_fc(self, stmin=0, bs=0):
        """Best-effort: set the ISO-TP flow-control the adapter sends while RECEIVING a
        multi-frame response - STmin=`stmin`, block-size=`bs`. STmin=0/BS=0 makes the ECU stream
        all consecutive frames back-to-back, which speeds up large 0x23 reads. This only changes
        frame pacing; it never changes what is read or written. Returns True if the adapter
        accepted the config, False otherwise (not every adapter supports the override)."""
        if self.lib is None or not self._connected:
            return False
        arr = (SCONFIG * 2)(SCONFIG(ISO15765_STMIN, stmin & 0xFF),
                            SCONFIG(ISO15765_BS, bs & 0xFF))
        lst = SCONFIG_LIST(2, C.cast(arr, C.POINTER(SCONFIG)))
        try:
            return self.lib.PassThruIoctl(self.ch, SET_CONFIG, C.byref(lst), None) == 0
        except Exception:
            return False

    def request(self, payload, timeout_ms=2000):
        if self.lib is None or not self._connected:
            raise TransportError("channel not open (call connect() first)")
        self.lib.PassThruIoctl(self.ch, CLEAR_RX_BUFFER, None, None)
        header = [0, 0, (self.req_id >> 8) & 0xFF, self.req_id & 0xFF]
        tx = PASSTHRU_MSG.make(ISO15765, ISO15765_FRAME_PAD, header + list(payload))
        n = C.c_ulong(1)
        self._check(self.lib.PassThruWriteMsgs(self.ch, C.byref(tx), C.byref(n), 1000),
                    "PassThruWriteMsgs")
        deadline = time.time() + timeout_ms / 1000.0
        arr = (PASSTHRU_MSG * 8)()
        while time.time() < deadline:
            num = C.c_ulong(8)
            rc = self.lib.PassThruReadMsgs(self.ch, arr, C.byref(num), 20)
            if rc not in (0, ERR_TIMEOUT, ERR_BUFFER_EMPTY, ERR_BUFFER_FULL):
                self._check(rc, "PassThruReadMsgs")
            for i in range(num.value):
                m = arr[i]
                if m.RxStatus & 0x01:          # tx echo / start-of-message indication
                    continue
                d = m.to_bytes()
                if len(d) < 5:
                    continue
                if not self._is_reply_id(d):
                    continue
                p = d[4:]
                if (len(p) >= 3 and p[0] == NEGATIVE_RESPONSE and
                        p[2] == NRC_RESPONSE_PENDING):
                    deadline = time.time() + 5.0  # ECU asked us to wait
                    continue
                return p
        return None

    def _is_reply_id(self, d):
        """True if a received message's 4-byte CAN-ID header marks it as the ECU's reply.
        Standard J2534 adapters put the ECU's ID there, big-endian (00 00 07 E8). Some bridge-style
        adapters put the link's request ID there, little-endian (E0 07 00 00),
        so accept either ID in either byte order. Transmit echoes are already skipped by RxStatus,
        and the flow-control filter only passes this one ECU link, so nothing else can match."""
        be = (d[0] << 24) | (d[1] << 16) | (d[2] << 8) | d[3]
        le = (d[3] << 24) | (d[2] << 16) | (d[1] << 8) | d[0]
        ids = (self.resp_id, self.req_id)
        return be in ids or le in ids

    def disconnect(self):
        try:
            if self._connected:
                self.lib.PassThruDisconnect(self.ch)
                self._connected = False
        except Exception:
            pass

    def close(self):
        try:
            if self._opened:
                self._opened = False
                self.lib.PassThruClose(self.dev)
        except Exception:
            pass


# ============================================================================
# Adapter discovery (Windows registry) - shared helper for the GUI/CLI
# ============================================================================
def discover_adapters():
    found = []
    try:
        import winreg
    except ImportError:
        return found
    for flag in (getattr(__import__("winreg"), "KEY_WOW64_32KEY", 0),
                 getattr(__import__("winreg"), "KEY_WOW64_64KEY", 0)):
        import winreg
        try:
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                               r"SOFTWARE\PassThruSupport.04.04", 0,
                               winreg.KEY_READ | flag)
        except OSError:
            continue
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(k, i)
            except OSError:
                break
            i += 1
            try:
                sk = winreg.OpenKey(k, sub)
                name = winreg.QueryValueEx(sk, "Name")[0]
                dll = winreg.QueryValueEx(sk, "FunctionLibrary")[0]
                if (name, dll) not in found:
                    found.append((name, dll))
            except OSError:
                pass
    return found


def dll_bits(path):
    import struct
    try:
        with open(path, "rb") as f:
            f.seek(0x3C)
            pe = struct.unpack("<I", f.read(4))[0]
            f.seek(pe + 4)
            return 64 if struct.unpack("<H", f.read(2))[0] == 0x8664 else 32
    except Exception:
        return None
