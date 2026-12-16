# How VQ_Flasher Works — in plain language

What every function of VQ_Flasher does to the engine computer, step by step. You
should not need to know car electronics or programming to follow it. For *how to
use* the program, read `FLASHER_USER_GUIDE.md`.

VQ_Flasher targets the **Nissan VQ40DE engine ECU (Renesas SH7058)**. The write
path was reverse-engineered from, and proven on, calibration `19BE2A`; writing is
therefore limited to the rows marked writable in `Supported Calibrations.csv` (§5).
Reading sizes itself from the ECU's chip (§4); logging needs the address list for the
ECU's calibration (§3).

**Off-road and competition use only.** See the Legal section of the README.

---

## 1. The big picture

The ECU is a small computer with **1 megabyte of flash memory**. That megabyte
holds three things:

| Region | Address range | Size | What it is | Can this tool write it? |
|---|---|---|---|---|
| **Loader** | `0x00000`–`0x07FFF` | 32 KB | A built-in rescue program | **No — the ECU refuses** |
| **Calibration (CAL)** | `0x08000`–`0x1FFFF` | 96 KB | The tuning tables and settings | **Yes** — both write modes |
| **Program (APP)** | `0x20000`–`0xFFFFF` | 896 KB | The engine-control program | **Yes** — *Write full* only |

Think of a book. The **loader** is the inside cover with instructions for
re-printing the pages. The **calibration** is a set of reference tables — what a
tune changes. The **program** is the story itself.

**The loader protects itself.** It will not accept a write to any address below
`0x08200`. That rule is in the ECU, not in this software, so nothing this tool
does — or gets wrong — can overwrite the loader. And as long as the loader is
intact, the calibration and program can always be written again.

### How the PC connects

Through the **OBD-II port**, using a **J2534 adapter** — a standard bridge between
a PC and a vehicle network. The adapter appears to Windows as a driver file
(`*.dll`), usually 32-bit.

The conversation is question-and-answer:

> **PC:** "Please do X."  **ECU:** "Here is the result" — or — "No, because…"

A reply beginning `7F` means "no", followed by a reason code. Everything below is
a specific version of that conversation.

---

## 2. ECU page — identity, trouble codes, diagnostics

These only **ask questions**. They change nothing (except *Clear codes*), need no
password, and are fine with the engine running.

**Identity.** The standard OBD services give the VIN (`09 02`), the ECU name, the
Cal ID and the CVN (`09 04 / 06 / 0A`). VQ_Flasher then reads three things
straight from the ECU's memory:

- the **ECU ID** — 11 characters at `0x8204`, e.g. `19BE2A00000`. It is stored
  twice; if the two copies differ, that is reported;
- the **current tune** — the file name VQ_Flasher writes at `0x1FE00` on every write;
- the **VQ_Patch** header — signature, patch version and settings layout.

The VIN is shown on screen only. It is never saved to a file or sent anywhere.

**Chip.** The loader carries an ID block at `0x50B4`: `LOADER80`, `DATABASE`, then
the chip text `SH705828N` at `0x50D2`. `SH7058` is the Renesas SH7058 microcontroller,
with 1 MB of flash; `28N` is the ECU maker's variant tag for this loader. The text is
written in the loader, not read from the silicon.

The page also says whether this ECU's calibration is one VQ_Flasher can write.

**Battery.** The ECU's own measurement of its supply voltage, asked for with the
standard OBD request `01 42`. It is shown red when it is below the write minimum (§5).

**Trouble codes.** Three lists (services `03`, `07`, `0A`): stored, pending, and
permanent, shown as familiar `P####` codes. *Clear codes* (service `04`) erases
stored codes and freeze-frame data and resets the readiness monitors.

**Link test.** Opens the adapter, connects the CAN channel, and asks the ECU one
standard OBD question (`01 00`). Each step prints OK or FAIL, and the last line says
what the result means.

**One thing to know about sessions.** The flash and memory reads (`23`) work only in
the ECU's read session (`10 FB`), and the OBD requests (voltage, trouble codes, live
OBD values) work only in its normal session. VQ_Flasher switches back to the normal
session (`10 81`) after every read, so the two never get in each other's way.

**Loader check.** Confirms, by reads only, that the loader recovery path is
intact: the loader's start address, the two boot flags, the program-valid mark, and
a checksum of the loader block `0x0000`–`0x7FFF`. The boot flag at `0x8080` reads
`EE` from the factory and `00` after a write by VQ_Flasher; both start the program.
A dropped reply is simply read again.

The start address and loader checksum are compared with the values for the ECU's own
program. Those come from the `loader` clause of its checksum layout row in Supported
Calibrations (see [Checksum layouts](#checksum-layouts)):

- **Which row:** the row that lists the ECU's Cal ID, or else the one whose `match`
  words the ECU holds, read from the ECU.
- **No values for this ECU:** both values are shown, marked `SKIPPED`, and the result is
  **NOT CONFIRMED**, never "ready". Once a stock read of that ECU confirms them, add
  them to its row.
- **A mismatch** means either the loader has changed or the row's values are wrong.

---

## 3. Logger — live data

Reads variables from the ECU's working memory, many times a second, and shows them
scaled with units. It uses the read-memory service (`0x23`) in a diagnostic session,
sends a keep-alive, and reopens the session if it drops. Nothing is written.

- **The parameters come from an address list**, a CSV in the `Addresses` folder:
  name, category, address, size, scaling, unit, an optional bit mask, and an
  optional plain-language description (shown when the pointer rests on the
  parameter).
- **A short list for everyday use.** The list's `List` column marks the rows of the
  Typical list (about 30 of the 329); the Logger opens on it and can show every
  row. A search always covers every row.
- **One list per calibration, tied by its file name.** Memory addresses belong to one
  calibration; a list made for one reads nonsense on another. A list's name starts
  with its Cal ID (`19BE2A_RAM_addresses.csv`). When the Logger starts it reads the
  ECU ID at `0x8204` and stops, before logging anything, if the list is for another
  calibration. Custom addresses are not checked. A small built-in list for 19BE2A
  is the fallback when the folder has none.
- **One signal per parameter.** The ECU packs several switches into one byte. A
  parameter can carry a bit mask, so the byte is read once and each parameter keeps
  only its own bits.
- **States show their names.** A parameter whose unit is `enum` and whose scaling
  lists names (`2 = 2HI, 1 = 4HI, 3 = 4LO`) shows the name, and the CSV log records
  it. A value the list does not name shows as its number. The names come from the
  list file only.
- **Reads are combined.** Parameters that sit close together in memory are fetched
  in one request, which is what makes higher sample rates possible. The Logger always runs as fast as
  the link allows, capped at 20 samples per second.
- **CSV logging is optional** and off by default.

It reads from *inside* the ECU. It is not a CAN-bus sniffer and does not capture
traffic between other modules.

---

## 4. Read — copying the flash to a file

Copies the ECU's memory to a `.bin` on the PC. Read-only. Do this before your
first write; the file is your reference.

**Why it is slow.** The ECU refuses any single read longer than 63 bytes, so a full
1 MB read is about 16,600 small question-and-answer round trips. A dropped reply is
simply asked for again. *Stop* cancels cleanly; no partial file is written.

**The size is settled first.** A read covers the whole flash. Before reading,
VQ_Flasher reads the chip ID from the loader's ID block (§2), or searches the whole
loader when it is not there, and the ECU ID at `0x8204`. Then:

1. A chip it knows sets the size: SH7055 = 512 KB, SH7058 = 1 MB, SH7059 = 1.5 MB.
   If the catalog's **ECU Size** or **Processor** for the ECU's calibration disagrees,
   Output names the cell; the chip decides.
2. Otherwise (later SH725xx chips, whose loader text does not map cleanly to a size,
   or no chip ID) the size comes from Supported Calibrations: the **ECU Size** of the
   ECU's Cal ID row, or of the rows whose **Processor** is exactly the chip text (they
   must agree). Sizes above 8 MB are refused. The Cal ID is the ECU ID at `0x8204`.
   When that settles nothing (a newer ECU may keep its ID elsewhere), VQ_Flasher leaves
   session 0xFB, asks the standard OBD Cal ID once (Mode 09 PID 04, default session),
   reopens 0xFB and looks the row up by it. A read sized by its chip never does this.
3. Otherwise the read is refused, naming the cells to fill in.

**The size is confirmed on the ECU.** Before the long read, the ECU must answer a
16-byte read at the very end of that size; if it does not, the size is too big and
nothing is read. After the file is saved, one 16-byte read just past the end must be
refused, or return the same bytes as address 0 (a mirror). If other data comes back,
the flash may be bigger than the size used: Output warns that the file may be
INCOMPLETE and the window's status bar says so. Both are plain reads in session 0xFB.
*Not yet confirmed on a vehicle:* how the 19BE2A ECU answers the read past its end.

A calibration-only read is for 1 MB ECUs only. A loader variant other than
`SH705828N` is read, with a note that it cannot be written.

**It works on any calibration.** The read does not depend on what the
flash contains. The file is named after the ECU ID it finds, and Output says whether
that calibration is one VQ_Flasher can write. If the ECU does not answer the read
request at all, the job stops with an error and nothing is saved.

**Guards against a wrong file.**

- **Late replies.** A `0x23` reply does not repeat its address, so a reply that came
  back after its request timed out could be taken as the answer to the next request:
  the right length, but the wrong bytes. Every block that needed a retry, and the
  block after it, is therefore read again and compared. Two reads out of three must
  agree, or nothing is saved.
- **Checksums.** With the checksum layout that fits the read, every check of the
  assembled image must be valid. Otherwise the file is saved with `_CHECKSUMS_BAD` in its name and a
  warning. This also catches a calibration-only read whose reference program is not
  the ECU's.
- **More flash past the end.** A file whose end check found more data is renamed
  `_INCOMPLETE`.
- **Saving.** The image is written to `<name>.part` and renamed when complete, so a
  failed write leaves no partial `.bin`.

**Calibration only.** With a trusted full image as the reference, VQ_Flasher can
read just the 96 KB calibration from the vehicle and take the loader and program
from the reference — about 11× fewer reads. Because that assumes the reference
really is this ECU's loader and program, VQ_Flasher first reads samples of both
from the ECU and compares them. If they differ, it stops rather than produce a
file that mixes two different ECUs.

**Compare.** With a reference image, the read is compared with it byte for byte.
After a calibration write, the expected differences from a pre-write read are the
calibration bytes you changed, the tune-name block, and the "program is valid"
flag at `0x08080`.

---

## 5. Write — the one operation that changes the ECU

### The gate: Supported Calibrations

The write path, the checksum layout and the loader behaviour were verified on a
specific calibration. Writing an ECU that differs in ways nobody has checked is how
ECUs get damaged, so a write is refused unless it passes all of this **before
anything is sent**:

1. **The file.** Its Cal ID is on a row of `Supported Calibrations.csv` marked
   **Yes**, and that row's **ECU Size** and **Processor** are filled in and confirmed
   (not `(INF)`; the Processor as the full chip text). A `checksum layout` row marked
   **Yes** lists the Cal ID (today: 19BE2A). The file is that size, its loader carries
   that Processor, and the layout fits it (its fingerprint words are there and every
   range lies inside the file).
2. **The battery.** Over the same read-only link, the ECU reports its supply voltage
   (`01 42`). It must be at least the minimum set in Settings (default 12.2 V). An
   ECU that does not report it - including one waiting in its loader, which cannot -
   gets a warning in Output, and the write goes ahead.
3. **The ECU.** Over a read-only link, VQ_Flasher reads the ECU's own ID. It must
   be the same Cal ID as the file's, its loader must carry the row's Processor, and
   the flash size that chip implies must equal the image's size. Revisions
   count as different calibrations: a `19BE2A` image is not written to a `19BE2C` ECU.
   - A running ECU whose ID cannot be read is refused.
   - An ECU that does not answer at all is, in practice, one waiting in its loader
     after an interrupted write. It cannot report an ID. *Write full* is allowed
     for it — that is the recovery path. A calibration-only write is not.
4. **The program** (calibration-only writes). The ECU keeps its program, so the
   flasher compares the ECU's program fingerprint — the program checksum at
   `0x20000` and the self-test words at `0x20404` / `0x20408` — with the image's.
   A calibration written on top of a different program would set a fault and put
   the engine in limp mode, so a mismatch is refused. *Write full* writes both.

The Cal ID is the leading part of the ECU ID (`19BE2A` in `19BE2A00000`). A tune
keeps the Cal ID of the stock calibration it started from.

**The gate is the CSV.** `Supported Calibrations.csv` is the VQ40DE calibration
catalog: one row per calibration, giving its newest software and the older revisions
that flash to it (read as `1` + the part number's suffix: `9BE2A` = `19BE2A`). Its
**VQ_Flasher Supported**, **ECU Size** and **Processor** cells, and the checksum
layout rows, are the write gate for that row, so a calibration is enabled, or its facts corrected, by editing the file;
the program is not changed. A row marked Yes with a missing, inferred or unusable
cell is held back, and Settings and Output say why. With the file missing, nothing is
written.

**What stays in the program** is what its write path can physically do: 1 MB SH7058
ECUs, and the checksum formulas (`sum16`, `sum32`, `xor32`). Where each program keeps
its checksums is in the CSV (see [Checksum layouts](#checksum-layouts)). A Yes row outside that is refused with that
reason. The ECU's own checks (Cal ID, loader, program fingerprint, battery) run on
every write whatever the file says.

The same checks run from the command line. The window greys out the write buttons
when they could not pass, but the action itself enforces them.

### What happens to the file

- A **writable** `.bin` is stamped with its file name at `0x1FE00` (so the ECU
  carries the name of the tune), every checksum of its layout is recomputed and
  re-checked,
  and the result is saved over the file. After a successful write the file is set
  read-only. File and ECU are then identical.
- A **read-only** `.bin` is never edited. It is written only if every checksum is
  already valid and its stamp already equals its file name.

### Checksum layouts

A `checksum layout` row holds one program's checks in its **Checksum Layout** cell:
clauses separated by `;`, hex numbers.

- `match A=V ...` — 32-bit words the program holds: its fingerprint. A layout whose
  words are not in a file never applies to it.
- `loader entry=E sum16=S over LO-HI` — optional: the program's recovery loader, for the
  Loader check. `E` is the start address (the word at `0x0`), and `S` is the Sum16 of
  the loader block (`over` defaults to `0-7FFF`). It is never written to a file.
- `Name: FORMULA at S over LO-HI [skip A ...]` — one check. `sum16` sums 16-bit
  big-endian words (mod 2^16); `sum32` / `xor32` sum or XOR 32-bit words. The words
  start at `LO` and step by their width while the start is at most `HI`, so `HI` may
  be the last byte or the last word. `[C]` for either end is the address held in
  cell `C`, read the way the ECU reads it. A check never covers its own stored word.

Rules the program enforces:

- A cell that cannot be parsed applies to nothing; Settings shows why.
- Two checks may not share stored bytes, and none may be stored in a pointer cell.
- **Order.** When recomputing, a check whose stored word lies inside another check's
  range goes first. For 19BE2A this works out as self-test, whole-flash pair, then
  Sum16. Checks that cover each other in a circle are refused.
- **Re-check.** After recomputing, every check is verified again. Only the stored
  words change.

**Which layout an image gets.** First the layout row that lists its Cal ID, if its
fingerprint fits. Otherwise the one layout whose `match` words it holds, which a read
reports, with a note that its Cal ID can be added. Writes use only the Cal ID route,
and only rows marked Yes.

**The two layouts today:**

| | 19BE2A | 19CJ3A |
|---|---|---|
| CAL / APP Sum16 | `0x8200` / `0x20000` | same |
| Whole-flash XOR / SUM over `0x8200-0xFFFFF` | `0x97AC` / `0x97B4` | `0x96D8` / `0x96E0` |
| Code self-test SUM / XOR | `0x20404` / `0x20408` | same |
| Self-test range pointers | `0x2255C` / `0x22560` → `0x2040C-0x224B0` | `0x156D4` / `0x156D8` → `0x2040C-0x221A4` |
| Loader start / Sum16 (`0x0-0x7FFF`) | `0x2614` / `B5A4` | `0x2470` / `60A0` |
| Status | Proven on a vehicle (Yes) | Found on a read (not Yes) |

The whole-flash routine keeps its addresses together in its constants. 19BE2A has
`0x97AC, 0x97B4, 0x8200` at `0x217A8`, and 19CJ3A has `0x96D8, 0x96E0, 0x8200` at
`0x21500`. On the 19CJ3A read, each 19CJ3A address was the only match in the image.

**The finder** (`--find-checksums`, Settings → Find in a file) searches for:

- a Sum16 word at the start of a block that covers the rest of it;
- a whole-flash XOR/SUM pair, solved directly from the image's totals;
- a self-test SUM/XOR pair stored just before the range given by two consecutive
  pointer cells;
- the file's loader values (start address and the Sum16 of the block below the first
  Sum16 block), which are right only if the file is a read of the ECU.

It found both layouts above exactly. It proves that the formulas hold on that file,
not that the ECU checks nothing else, so a layout row is marked Yes only after its
routines are confirmed in the program.

### The write itself

**Preconditions:** engine off, key on, battery on a charger, vehicle stationary.
The ECU must not lose power.

1. **Enter programming mode.** The PC opens the programming session and completes
   the security handshake (§6). The ECU is now running its loader.
2. **Arm and erase.** An "arm" command enables programming and tells the loader to
   erase the region about to be written — the calibration for *Write calibration*,
   the calibration **and** the program for *Write full*. VQ_Flasher waits until the
   ECU reports the erase is finished.
3. **Send the data.** The loader expects each 128-byte block encrypted with a
   specific cipher; it decrypts on the way in. VQ_Flasher encrypts each block
   before sending, so what lands in flash is your original bytes. Each block carries
   its address and a CRC, and the ECU acknowledges each one.
4. **Whole-region checksum.** After the last block, the PC asks the loader to add
   up what it now holds and check it. This must pass before the next step.
5. **Finalize.** Only then does VQ_Flasher write the small record that sets the
   "program is valid" flag at `0x08080` — the flag the loader checks at power-up to
   decide whether to start the engine program or stay in rescue mode.
6. **Wait for the cooling fan.** The ECU switches the cooling fan on while it is
   being written and keeps it running for about 5 seconds afterwards. VQ_Flasher
   closes the link, shows **WAIT FOR COOLING FAN OFF**, and counts 5 seconds down
   before it asks for the key.
7. **Power-cycle.** Key off for about 15 seconds, then on. The loader sees the valid
   flag and starts the program.

### If it goes wrong

A write that stops partway never reaches step 5 (finalize), so the flag is not set and the ECU
stays in its loader — which no write can touch. Restore the preconditions and run
**Write full** again.

### Why there is no "change VIN" function

The VIN is not stored in the 1 MB flash image; on this ECU it lives in a separate
memory this tool does not write.

---

## 6. The security handshake

Before the ECU enters programming mode it demands a challenge-response exchange
(service `0x27`):

1. **PC:** "Give me a seed." **ECU:** sends a random 4-byte number.
2. The PC runs the seed through a formula to compute the matching key.
3. **PC:** "Here is the key." **ECU:** "Access granted", or "wrong key".

The formula was recovered from the ECU's own program, so VQ_Flasher computes the
key automatically. You never type a password.

---

## 7. Patch — offline

Applies a VQ_Patch file to a `.bin` on disk. No hardware is involved and the base
image is never changed: the result is written beside it as `<name>_Patched.bin`
with every checksum recomputed. The patcher refuses a base that is not the ROM the
patch was built for.

A patch that changes program code must be written with **Write full**, because a
calibration-only write leaves the old program in the ECU (and the gate in §5 would
refuse it).

---

## 8. Every function in one table

| Function | Page | Service(s) | Writes anything? |
|---|---|---|---|
| Link test | ECU, Settings | `01 00` | No |
| Identity | ECU | `09 02/04/06/0A`, `23`, `01 42` | No |
| Read codes | ECU | `03 / 07 / 0A` | No |
| Clear codes | ECU | `04` | Clears codes only |
| Loader check | ECU | `23` | No |
| Logging | Logger | `23` | No |
| Read ECU | Read | `23` | No |
| Write calibration | Write | `01 42`, `10 / 27 / 31 / 34` | Calibration |
| Write full | Write | `01 42`, `10 / 27 / 31 / 34` | Calibration and program |
| Apply patch | Patch | (offline) | A new file on disk |

**The guardrails, restated.** The loader refuses every write below `0x08200`, so it
cannot be overwritten. Writing is limited to the rows marked writable in Supported
Calibrations, with their ECU Size and Processor, and the image and the ECU must agree. The ECU must read
the battery at or above the minimum. Checksums are corrected before a write and
checked by the ECU after it, and the "program is valid" flag is set only when that
check passes. Reading changes nothing, and a read is sized from the chip and confirmed on the ECU. The Logger
refuses an address list made for another calibration.
