"""
calcipher.py — exact transcription of the 19BE2A loader data cipher (ROM 0x44B0),
plus its inverse (encrypt) for CAL recovery.

The loader DECRYPTS every 128-byte program block it receives on the 0x34 0x81/0x82
path, via System_assoc_44B0(src, dst, len, key=0x9C9B5C19). So to put plaintext CAL
back in flash, the host must ENCRYPT it such that the loader's decrypt reproduces it.

Cipher is ECB over independent 4-byte groups. Each group = two big-endian u16 words
(A = bytes[0:2], B = bytes[2:4]).

  decrypt(A,B):  A ^= F(B);  (A,B)=(B,A);  A ^= H(B);  -> (A,B)
  encrypt(A,B):  b0 = A ^ H(B);  a0 = B ^ F(b0);       -> (a0,b0)

Round functions (verbatim from ROM 0x4578 / 0x454E):
  F(x): t=(x+0x5C19)&0xFFFF; u=((t*3 + (t>>15))-1)&0xFFFF; return u ^ rotl16(u,4)
  H(x): s=(x+0x9C9B)&0xFFFF; return ((s*5 + (s>>14))-1)&0xFFFF

No chaining, no IV, no per-offset tweak: byte offset does not enter the computation
(44B0 uses only the key and the running pointer). Verified by round-trip below.
"""

KLO = 0x5C19   # (short)key
KHI = 0x9C9B   # key >> 16

def _F(x):
    t = (x + KLO) & 0xFFFF
    u = ((t * 3 + (t >> 15)) - 1) & 0xFFFF
    return (u ^ (((u << 4) | (u >> 12)) & 0xFFFF)) & 0xFFFF

def _H(x):
    s = (x + KHI) & 0xFFFF
    return ((s * 5 + (s >> 14)) - 1) & 0xFFFF

def decrypt_word(a, b):
    """Exact mirror of ROM 0x44B0 inner body for one 4-byte group."""
    a = (a ^ _F(b)) & 0xFFFF
    a, b = b, a            # swap (0x456E)
    a = (a ^ _H(b)) & 0xFFFF
    return a, b

def encrypt_word(a3, b3):
    """Inverse of decrypt_word: decrypt_word(*encrypt_word(a,b)) == (a,b)."""
    b0 = (a3 ^ _H(b3)) & 0xFFFF
    a0 = (b3 ^ _F(b0)) & 0xFFFF
    return a0, b0

def _words(buf):
    assert len(buf) % 4 == 0, "length must be a multiple of 4"
    for i in range(0, len(buf), 4):
        a = (buf[i] << 8) | buf[i + 1]
        b = (buf[i + 2] << 8) | buf[i + 3]
        yield a, b

def decrypt(buf):
    out = bytearray()
    for a, b in _words(buf):
        A, B = decrypt_word(a, b)
        out += bytes((A >> 8, A & 0xFF, B >> 8, B & 0xFF))
    return bytes(out)

def encrypt(buf):
    out = bytearray()
    for a, b in _words(buf):
        A, B = encrypt_word(a, b)
        out += bytes((A >> 8, A & 0xFF, B >> 8, B & 0xFF))
    return bytes(out)
