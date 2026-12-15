# How VQ_Flasher Talks to the ECU

A plain-language explanation of how VQ_Flasher communicates with the engine computer
(ECU) and what happens on the wire during each operation. You should not need to know
car electronics or programming to follow it. For *how to use the program*, see
[`FLASHER_USER_GUIDE.md`](FLASHER_USER_GUIDE.md).

VQ_Flasher works with the **Nissan VQ40DE engine ECU (Renesas SH7058)**. It is for
**off-road and competition use only** (see the README's Legal section).

---

## 1. The connection

```
PC (VQ_Flasher)  →  J2534 USB adapter  →  OBD-II port  →  vehicle CAN bus  →  engine ECU
```

The PC never touches the car directly. It talks to a **J2534 pass-thru adapter** — a
standard USB bridge between a PC and a vehicle network — which appears to Windows as a
driver file (a 32-bit `.dll`). The adapter relays messages onto the car's **CAN bus**
(the ISO 15765 diagnostic channel, 500 kbit/s), addressed only to the engine ECU.

VQ_Flasher reads and writes *that one ECU's memory*. It is not a bus sniffer and does
not watch traffic between other modules.

## 2. The language: question and answer

Every exchange is one request and one reply:

> **PC:** "Please do X."  →  **ECU:** "Here is the result" — or — "No, because…"

A reply that begins with **`7F`** means *no*, followed by a reason code. Each request
names a numbered job called a **service** (for example `23` = read memory). The
services VQ_Flasher uses are listed in §7.

## 3. Sessions: which mode the ECU is in

The ECU answers different requests depending on the "session" it is in. VQ_Flasher
switches as needed and always returns the ECU to normal when it is done:

- **Normal session** (`10 81`) — everyday OBD questions: battery voltage, trouble
  codes, standard live values.
- **Read session** (`10 FB`) — required for the memory/flash reads (service `23`).
- **Programming session** — required before any write, and entered only after the
  security handshake (§4).

During long jobs the PC sends a **keep-alive** (`3E`, "tester present") so the ECU
does not drop back to normal mid-operation.

## 4. The security handshake (writing only)

Before the ECU will enter programming mode it demands a challenge-response
(service `27`):

1. **PC:** "Give me a seed." → **ECU:** sends a random number.
2. The PC runs that seed through a formula to compute the matching key.
3. **PC:** "Here is the key." → **ECU:** "Access granted" or "wrong key".

The formula was recovered from the ECU's own program, so VQ_Flasher computes the key
automatically. **You never type a password.** Reading and diagnostics need no handshake.

## 5. Reading memory (service `23`)

VQ_Flasher asks the ECU for the bytes at an address. Two uses:

- **Logging** reads small *live variables* from working memory (RAM) many times a
  second. Variables that sit close together are fetched in one request to go faster.
- **Backup** reads the whole **1 MB flash** to a file. The ECU refuses any single read
  longer than **63 bytes**, so a full read is about **16,600** small round-trips and
  takes several minutes. A dropped reply is simply asked for again.

Reading **changes nothing** in the ECU. Before a backup, VQ_Flasher checks the chip is
an SH7058 (its flash is exactly 1 MB) so a backup can never come out cut short.

## 6. Writing flash (the only operation that changes the ECU)

The 1 MB flash has three regions:

| Region | Address range | What it is | Writable? |
|---|---|---|---|
| **Loader** | `0x00000`–`0x07FFF` | Built-in rescue program | **No** — the ECU refuses |
| **Calibration** | `0x08000`–`0x1FFFF` | The tuning tables/settings | Yes (both write modes) |
| **Program** | `0x20000`–`0xFFFFF` | The engine-control program | Yes (*Write full* only) |

**The loader protects itself:** it rejects any write below `0x08200`. That rule lives
in the ECU, so nothing this tool does can overwrite the loader — and while the loader
is intact, the calibration and program can always be rewritten.

A write proceeds on the wire like this:

1. **Enter programming mode** — open the programming session and pass the security
   handshake (§4). The ECU is now running its loader.
2. **Arm and erase** (`31`) — enable programming and erase the region to be written
   (calibration only, or calibration + program for *Write full*). Wait for "erase done".
3. **Send the data** (`34`) — in **128-byte blocks**, each **encrypted** with the
   cipher the loader expects (it decrypts on the way in, so your original bytes land in
   flash). Each block carries its address and a CRC, and the ECU acknowledges each one.
4. **Region checksum** — the loader adds up what it now holds and verifies it. This
   must pass before the next step.
5. **Set the "program valid" flag** (`0x08080`) — the last thing written. The loader
   checks this flag at power-up to decide whether to start the engine program.
6. **Cooling-fan wait, then power-cycle** — the ECU runs the cooling fan during and ~5 s
   after a write; VQ_Flasher counts that down, then has you turn the key off ~15 s and on.

**If a write is interrupted,** steps never reach the "valid" flag, so the ECU stays in
its loader (which no write can touch) and is recovered by running *Write full* again.

## 7. The services VQ_Flasher uses

| Service | Meaning | Used for |
|---|---|---|
| `01` | OBD live value | Battery voltage (`01 42`), link test (`01 00`) |
| `03 / 07 / 0A` | Read trouble codes | Stored / pending / permanent codes |
| `04` | Clear trouble codes | *Clear codes* |
| `09` | Vehicle info | VIN (`09 02`), ECU name / Cal ID / CVN |
| `10` | Session control | Switch session (`10 81` normal, `10 FB` read, programming) |
| `23` | Read memory by address | Logging, backup, identity, loader check |
| `27` | Security access | The write handshake (seed/key) |
| `31` | Routine control | Arm / erase before a write |
| `34` | Transfer data | Send the encrypted flash blocks |
| `3E` | Tester present | Keep-alive during long jobs |

## 8. Communication-level guardrails

- The loader (ECU-side) refuses every write below `0x08200`.
- A backup runs only on an SH7058 chip, so it is never cut short.
- A write is allowed only when the image **and** the ECU report a built-in Cal ID and
  the expected loader; both are checked over a read-only link first.
- Checksums are corrected before sending and re-verified by the ECU after; the "valid"
  flag is set only if that check passes.
- Reading, logging, and diagnostics never write (except *Clear codes*).
