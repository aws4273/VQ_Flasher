#!/usr/bin/env python3
"""
19BE2A (Nissan VQ40DE / SH7058) bootloader SID 0x27 SecurityAccess key generator.
FULLY reversed from the stock loader. Self-contained;
needs only the 4-byte seed the ECU returns to 27 01.

Scheme (CRC-16/CCITT based; NOT nisprog enc1):
  CRC16 = reflected CRC-16/CCITT, init 0xFFFF, poly 0x8408, no xorout   (ROM 0x15CC)
  KeyMix1(x) = (x*0xAA) mod 0x7673      KeyMix2(x) = (x*0xAB) mod 0x763D (ROM 0x2BD8/0x2C1A)

  Seed (0x2040): built from a session counter and a FREE-RUNNING TIMER (ram16, @0xFFFFF430):
     seed = (CRC16(be16(counter)+be16(timer)) << 16) | CRC16(be16(timer)+be16(counter))
  Key  (0x2082):
     salt = 0xFFFF   (ROM salt slots 0x6080/0x6280/.. are blank -> init value 0xFFFF; CONFIRMED)
     crc_hi = CRC16( be16(KeyMix1(seed>>16)) + be16(KeyMix2(seed & 0xFFFF)) + be16(salt) )
     crc_lo = CRC16( be16(counter)           + be16(KeyMix1(seed & 0xFFFF)) + be16(KeyMix2(salt)) )
     key = (crc_hi << 16) | crc_lo

The timer only randomizes the seed; it is not in the key. The counter is not transmitted
but is recovered from the seed (CRC is GF(2)-linear / invertible). So key_from_seed(seed) is
fully determined. Protocol: 27 01 -> 67 01 <seed(4)> ; 27 02 <key(4)> -> 67 02.

VALIDATION STILL ADVISED: confirm on the bench with a NON-DESTRUCTIVE unlock (27 01 -> compute
-> 27 02 -> expect 0x67), then STOP (no erase/write). salt=0xFFFF holds only while the ROM salt
slots stay blank (true for this dump); re-check if a different bin is used.
"""

POLY = 0x8408
SALT = 0xFFFF

# byte-indexed reflected CRC-16/CCITT table + reverse table (for inversion)
_T = []
for i in range(256):
    c = i
    for _ in range(8):
        c = (c >> 1) ^ POLY if (c & 1) else (c >> 1)
    _T.append(c & 0xFFFF)
_TR = {}
for i in range(256):
    _TR[_T[i] >> 8] = i  # top byte of table entry is unique -> reverse index


def crc16(data: bytes, crc: int = 0xFFFF) -> int:
    for b in data:
        crc = (crc >> 8) ^ _T[(crc ^ b) & 0xFF]
    return crc & 0xFFFF


def _rev_step(crc_out: int, b: int) -> int:
    idx = _TR[crc_out >> 8]
    hi = (crc_out ^ _T[idx]) & 0xFF
    return ((hi << 8) | ((idx ^ b) & 0xFF)) & 0xFFFF


def _rev2(target: int, two: bytes) -> int:
    """State that, after processing `two`, yields `target`."""
    c = target
    for b in reversed(two):
        c = _rev_step(c, b)
    return c


def be16(x: int) -> bytes:
    return bytes([(x >> 8) & 0xFF, x & 0xFF])


def keymix1(x): return ((x & 0xFFFF) * 0xAA) % 0x7673
def keymix2(x): return ((x & 0xFFFF) * 0xAB) % 0x763D


def seed_from(counter: int, timer: int) -> int:
    return (crc16(be16(counter) + be16(timer)) << 16) | crc16(be16(timer) + be16(counter))


def recover_counter(seed: int):
    """Recover (counter,timer) from a 32-bit seed. O(65536) via CRC inversion."""
    hi, lo = (seed >> 16) & 0xFFFF, seed & 0xFFFF
    A = {}
    for c in range(0x10000):
        A.setdefault(crc16(be16(c)), []).append(c)   # state after be16(counter)
    hits = []
    for t in range(0x10000):
        need = _rev2(hi, be16(t))                     # state the counter-prefix must reach
        for c in A.get(need, ()):
            if crc16(be16(t) + be16(c)) == lo:
                hits.append((c, t))
    return hits


def key_from_parts(counter: int, seed: int, salt: int = SALT) -> int:
    sh, sl = (seed >> 16) & 0xFFFF, seed & 0xFFFF
    crc_hi = crc16(be16(keymix1(sh)) + be16(keymix2(sl)) + be16(salt))
    crc_lo = crc16(be16(counter) + be16(keymix1(sl)) + be16(keymix2(salt)))
    return (crc_hi << 16) | crc_lo


def key_from_seed(seed: int, salt: int = SALT):
    """End-to-end: seed -> key(s). Usually one counter candidate -> one key."""
    return [key_from_parts(c, seed, salt) for (c, t) in recover_counter(seed)]


def _selftest():
    assert crc16(b"123456789") == 0x6F91, hex(crc16(b"123456789"))
    c, t = 0x1234, 0xABCD
    s = seed_from(c, t)
    assert (c, t) in recover_counter(s), "counter/timer recovery failed"
    k = key_from_parts(c, s)
    assert k in key_from_seed(s), "key_from_seed mismatch"
    print("self-test OK: CRC=0x6F91; seed(0x%04X,0x%04X)=0x%08X -> key=0x%08X (salt=0xFFFF)"
          % (c, t, s, k))


if __name__ == "__main__":
    _selftest()
    print("Usage: key_from_seed(<4-byte seed int>) -> [key]. Validate once on the bench")
    print("(27 01 -> key_from_seed -> 27 02 -> expect 0x67), then STOP before erase/write.")
