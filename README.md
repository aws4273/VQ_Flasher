# VQ_Flasher

A self-contained Windows tool for the **Nissan VQ40DE engine ECU (Renesas SH7058)**.
Over a J2534 adapter it reads ECU identity and trouble codes, logs live data, backs up
the whole flash, and writes a calibration or a full image. It also applies VQ_Patch files
to an image offline.

> ⚠️ **Off-road use only.** Writing an ECU can damage the engine or make
> the vehicle unsafe, and can be illegal on public roads. Keep a verified backup and use
> entirely at your own risk — see [LICENSE](LICENSE).

> **New to this?** Three repos work together for the Nissan VQ40DE V6 ECU — use them in order:
> 1. **VQ_Flasher** (you are here) — connect to the ECU, read codes, and **back up your stock tune**. *Start here.*
> 2. **[VQ_Definitions](https://github.com/aws4273/VQ_Definitions)** — open that backup in TunerPro to view and edit the tune.
> 3. **[VQ_Patch](https://github.com/aws4273/VQ_Patch)** — add extra features (high idle, rev-match, …) to your image.
>
> You always work on **your own** backup, read from **your own** ECU, first. New to the words? See [Jargon, briefly](#jargon-briefly) at the bottom.

> **Support this work.** Developing and maintaining these tools isn't fast, free, or easy. If you
> find them useful, donations are appreciated — **[paypal.me/AL3C4273](https://www.paypal.me/AL3C4273)**.
> Donations support development only; they do **not** grant any commercial rights or license (see
> [LICENSE](LICENSE)).

## How you can help

I can build definitions for you from a **full `.bin` read**. The best way to help is to send one
from an ECU that doesn't have a definition yet. To get your ECU added:

1. On the **ECU** page, run **ECU Info**, then do a **full read** — it saves a backup
   `.bin` automatically (in `backups/`, named `<ECU>_backup_<date>.bin`). A full read also
   lets that ECU's checksum layout be added to Supported Calibrations.
2. Click **Save…** under the Output panel to save that session's log to a file.
3. **Zip both files** — the backup `.bin` and the saved log — and email them to
   **aws427301@gmail.com**.

Only send a read of **your own** vehicle, and don't post it publicly — a stock `.bin` contains
your **VIN**, which is why it goes by email rather than an Issue.

For questions or problems, open an [Issue](../../issues) and include your **Cal ID** — but please
don't attach `.bin` files there.

No warranty and no guaranteed response — this is a hobby project shared as is.

## Quick start

1. Install a **32-bit J2534 adapter driver** and **32-bit Python 3** (see [Hardware](#hardware)).
2. Double-click **`VQ_Flasher.bat`**.
3. **Settings → pick your adapter → Link test.** Then, on the **ECU** page, **ECU Info**.

> **Vehicle setup:** for **both reading and writing**, the key must be **ON with the engine OFF
> (not running)**. Keep the voltage stable with a **battery charger/maintainer** — essential during
> a write, since the engine isn't running to charge the battery.

Before your first write, use **Read** to back up your own ECU. Make sure to save the stock bin and set it to read only. Full step-by-step:
[`docs/FLASHER_USER_GUIDE.md`](docs/FLASHER_USER_GUIDE.md).

> **Getting the files:** use the green **Code → Download ZIP** button and extract the **whole**
> folder (the app needs all of it). If Windows blocks `VQ_Flasher.bat` with "Windows protected
> your PC," click **More info → Run anyway** — or right-click the ZIP → **Properties → Unblock**
> before extracting.

> **Taskbar shortcut (optional):** **Settings → Make shortcut** makes `VQ_Flasher.lnk` beside the
> launcher — it opens the app directly, with its icon. Right-click it → **Pin to taskbar** (Windows
> won't pin a `.bat`). Re-make it if you move or rename the folder.

## What it does

| Page | Purpose |
|---|---|
| **ECU** | Identity (VIN, Cal ID, CVN, ECU ID, current tune, VQ_Patch), trouble codes, link & loader checks |
| **Logger** | Live data from ECU memory, with a pop-out dashboard and optional CSV log |
| **Read** | Back up the whole flash to a `.bin`, or the calibration only (1 MB ECUs) |
| **Write** | Write a calibration, or a full image (calibration + program) |
| **Patch** | Apply a VQ_Patch file to an image on disk (no hardware) |
| **Settings** | Adapter, write safety, calibration catalog, checksum layouts, address lists, log folder |

How it communicates with the ECU, in plain language:
[`docs/FLASHER_OPERATIONS.md`](docs/FLASHER_OPERATIONS.md).

## Hardware

**Requirement:** any **SAE J2534 pass-thru adapter** that supports **ISO 15765 (CAN)**,
with a **32-bit Windows driver**, connected **over USB**.

> **Use a wired USB connection.** Wireless (Wi-Fi / Bluetooth) adapters are currently
> **unreliable** for the sustained reads and writes this tool performs — a dropped link
> mid-write is exactly what you want to avoid.

> **No adapters listed in Settings?** Your J2534 driver is almost certainly **64-bit only** —
> install the adapter's **32-bit** driver so it matches 32-bit Python. The adapter dropdown stays
> empty until a 32-bit driver is registered.

**Suggested adapters:**

- Any mainstream USB J2534 interface (e.g. Tactrix OpenPort 2.0, GODIAG GT101, or similar).
- **No J2534 interface? A low-cost option:** a **Macchina A0** (an ESP32-based OBD-II
  dongle) running the open-source **esp32-isotp-ble-bridge** firmware by Switchleg1 —
  <https://github.com/Switchleg1/esp32-isotp-ble-bridge> — used **over USB** with its
  J2534 driver. VQ_Flasher already handles this bridge's CAN-ID format. (Use the USB link,
  not the wireless one.)

**Also needed:** **32-bit Python 3** and a battery charger on the vehicle for writing.
There is no packaged `.exe` — the tool runs from source. Install Python from
[python.org](https://www.python.org/downloads/windows/): pick the **Windows installer (32-bit /
x86)**, *not* the default 64-bit one, and leave both **"py launcher"** and the default
**"tcl/tk and IDLE"** option ticked. The launcher is how `VQ_Flasher.bat` finds the right Python
(a 64-bit install alone will not work with a 32-bit adapter driver), and the window itself needs
tcl/tk — without it the app won't open.

## Which ECUs

`Supported Calibrations.csv` is the catalog of Xterra and Frontier VQ40DE calibrations
(2005–2019). It decides what may be written, and helps size reads.

- **Reading** works on a VQ40DE ECU that answers flash reads over CAN. Proven with
  VQ_Flasher on 19BE2A.
  - **Size.** VQ_Flasher reads the chip ID from the ECU, and the chip sets the size:
    SH7058 = 1 MB, SH7059 = 1.5 MB. For a chip it doesn't know, it uses the row's
    **ECU Size** from the catalog. Either way the ECU must answer at the end of that size
    before the read starts; if the size can't be told, nothing is read.
  - **Not every ECU answers.** Pre-2008 ECUs may only talk K-line, which isn't supported,
    and some ECUs may refuse reads. Then the read stops and nothing is saved.
  - **Every read checks itself.** Blocks that needed a retry are read again. If the catalog
    has a checksum layout for that ECU's program, the file's checksums are checked too.
    A suspect file gets `_CHECKSUMS_BAD` or `_INCOMPLETE` in its name.
- **Writing** is set row by row in the catalog. Today that is **19BE2A** only. A write
  needs all of this:
  - the calibration's row marked **Yes**, with its **ECU Size** and **Processor** confirmed;
  - a **checksum layout** row marked **Yes** that lists its Cal ID, so its checksums can
    be recomputed correctly;
  - the image and the ECU reporting the same Cal ID, and both loaders carrying the row's
    Processor (`SH705828N` on 19BE2A).

  VQ_Flasher's write code handles 1 MB SH7058 ECUs only.
- **Logging** uses the address list for the ECU's own calibration (`Addresses/<Cal ID>_RAM_addresses.csv`).
  Only 19BE2A's list ships today.

## Related projects

Part of the VQ40DE tuning toolset:

- **VQ_Definitions** — TunerPro XDF definitions, a tuning guide, and the calibration
  catalog for VQ40 ECUs. Use these to open a `.bin` and edit it into a tune.
  <https://github.com/aws4273/VQ_Definitions>
- **VQ_Patch** — the patch system behind the `.vqpatch` files the **Patch** page applies:
  prebuilt code and table modifications for the ECU image.
  <https://github.com/aws4273/VQ_Patch>

## Safety

- Reading, logging and diagnostics change nothing on the ECU.
- The ECU's loader refuses every write below `0x08200`, so this tool cannot overwrite it;
  an interrupted write leaves the ECU recoverable with **Write full**.
- Before a write, the file's checksums are recomputed with its program's checksum layout and
  re-checked.
- A write finalizes only after the ECU's own checksum of what was written passes.
- The **Loader check** compares the ECU's recovery loader with the values for its own program
  from the catalog.

## Jargon, briefly

<details><summary>New to ECU tuning? Expand for the key terms.</summary>

- **ECU** — the engine computer. This tool talks to the VQ40DE's ECU (a Renesas SH7058 chip).
- **Read** — copy what's on the ECU out to a file. Changes nothing on the vehicle.
- **Write / flash** — send a file back onto the ECU. This is the part that can do harm — back up first.
- **`.bin`** — a raw copy of the ECU's memory (1 MB on most VQ40DE ECUs). Your backup is a `.bin`.
- **Calibration / Cal ID** — the ECU's software version (e.g. `19BE2A`). Files must match your ECU's Cal ID.
- **Checksums** — numbers stored in the `.bin` that the ECU checks against the rest of it. Each
  program keeps them in its own places, which the catalog's **checksum layout** rows record.
- **J2534 adapter** — the USB box between your laptop and the OBD-II port that this tool drives.
- **Loader** — a protected part of the ECU this tool cannot overwrite; it's what lets you recover from a bad write.
- **XDF / TunerPro** — a definition file (`.xdf`) and the free program ([TunerPro](https://www.tunerpro.net/)) used to view and edit a `.bin`. See **[VQ_Definitions](https://github.com/aws4273/VQ_Definitions)**.

</details>

## License & legal

Released under a **custom non-commercial license** (MIT-based) — see [LICENSE](LICENSE).
You may use, modify and share it for **non-commercial** purposes; it may not be sold,
used commercially (including charging to flash/tune vehicles), or used as the basis for a
commercial tool. The Software is provided **as is, with no warranty**, for **off-road and
competition use only**, and is **not affiliated with Nissan or Renesas** — those names
identify only the compatible vehicles and hardware.
