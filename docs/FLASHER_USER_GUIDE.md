# VQ_Flasher — User Guide

How to use VQ_Flasher, part by part. For what happens on the wire, see
[`FLASHER_OPERATIONS.md`](FLASHER_OPERATIONS.md).

---

## What you need

- A **J2534 pass-thru adapter** (ISO15765 / CAN) on the OBD-II port, with its **32-bit**
  Windows driver installed, connected **over USB** (see the README for suggested adapters).
- **32-bit Python 3** (most J2534 drivers are 32-bit). VQ_Flasher runs from source.
- For writing only: a **battery charger** on the vehicle.

## Start it

Double-click **`VQ_Flasher.bat`** — the window opens on the **ECU** page.

| Command | What you get |
|---|---|
| `VQ_Flasher.bat` | The window |
| `VQ_Flasher.bat --console` | The window plus a console echoing Output |
| `VQ_Flasher.bat --help` | List every command-line option |

## The window

- **Left rail** — the six pages (shrinks to icons when narrow).
- **Top of each page** — its main action button.
- **Status bar** — the current adapter (click to open Settings), progress, **Stop**, and **Show output**.
- **Output** — everything a job prints; opens automatically when needed.

| Shortcut | Action |
|---|---|
| `Ctrl+1`…`Ctrl+6` | Switch page |
| `F5` | Start / stop logging |
| `Esc` | Stop the running job |
| `Ctrl+L` / `Ctrl+S` | Clear / save Output |

## First run — choose your adapter

1. Open **Settings**. 2. Pick your adapter (**Detect** rescans). 3. The line below must
say it matches the program (**32-bit**). 4. Key on, press **Link test** — Output should
show the adapter opening, the channel connecting, and the ECU answering. 5. **Save as default**.

> A 64-bit adapter DLL will not load — the most common reason a link fails.

---

## ECU page — identity & diagnostics

Key on (engine may run). Nothing here changes the ECU except **Clear codes**.

- **ECU Info** — reads everything below at once: VIN (shown on screen only, never saved),
  ECU name / Cal ID / CVN, the ECU ID at `0x8204`, the chip, whether this ECU is writable,
  battery voltage (red if below the write minimum), the current tune name, and VQ_Patch info.
- **Read codes / Clear codes** — list, or clear, stored/pending/permanent trouble codes
  (clearing also resets freeze-frame and readiness monitors; it asks first).
- **Link test** — opens the adapter and pings the ECU.
- **Loader check** — confirms the recovery loader is intact. Run it before your first write.

## Logger page — live data (read-only)

1. Tick parameters to watch. Hover for a description; click a category to toggle it all;
   **Show** switches between **Typical** (~30) and **All parameters**; **Search** finds any
   parameter; **Common / Save as Common / All / None** manage the selection.
2. Tick **Save CSV log** if you want a file (off by default; saved to the log folder).
3. **Start logging** (`F5`) — opens a **Dashboard** with one tile per parameter (value +
   session min/max). It runs as fast as the link allows, up to 20 samples/sec.
4. **Stop logging** (`F5` / `Esc` / close the dashboard).

- Parameters come from the **address list for the ECU's calibration** (`Addresses\<Cal ID>_RAM_addresses.csv`).
  The Logger refuses a list made for a different calibration.
- **Custom addresses** accepts raw hex, comma-separated, with `:N` bytes or `&MASK` bits —
  e.g. `0xFFFF2838:1, 0xFFFF24A4&0x04`.

## Read page — back up the flash (read-only)

**Take a full read of your own ECU before your first write.**

1. Choose **Full flash (1 MB)** (several minutes) or **Calibration only** (faster; needs a
   reference image, which is checked against this ECU first).
2. **Save to** a file/folder (blank → `backups\<ECU ID>_backup_<date>_<time>.bin`).
3. Optional **Reference image** + **Compare** lists byte differences in Output.
4. **Read ECU** (**Stop**/`Esc` cancels — no partial file is saved).

Only an SH7058 chip is read; any other chip is refused so a backup is never cut short.

## Write page — the only operation that changes the ECU

1. **Image file** — browse to the 1 MB `.bin`; the card shows its Cal ID, writability,
   tune name, checksums and VQ_Patch version.
2. **Before you write** — engine off / key on, charger connected, vehicle stationary — then
   tick the box.
3. Type **`FLASH`** in the arm box.
4. Pick the write:

   | Button | Writes | Use it for |
   |---|---|---|
   | **Write calibration** | Calibration only | A tune change (ECU keeps its program, which must match the image) |
   | **Write full** | Calibration + program | A VQ_Patch image, or recovering an interrupted write (asks to confirm first) |

5. Watch Output and **do not touch the key** until told.
6. **WAIT FOR COOLING FAN OFF** — leave the key on through the 5-second countdown.
7. When prompted, key **off 15 s, then on**.

- A write is refused unless the image **and** the ECU report the same built-in Cal ID
  (19BE2A/B/C) and the `SH705828N` loader, and the battery reads at/above the minimum
  (default 12.2 V). A calibration-only write also checks the ECU's program matches the image.
- A **writable** `.bin` is stamped with its file name, checksum-corrected, saved, written,
  then set read-only. A **read-only** `.bin` is written only if its checksums and stamp are
  already correct (clear its read-only flag to let VQ_Flasher fix it).
- **If a write is interrupted:** the ECU waits in its loader — restore the preconditions and
  run **Write full** again with the same image.
- **Confirm a write:** ECU page → **ECU Info** should show your file's tune name; for a
  byte check, do a calibration-only **Read** against your file.

## Patch page — offline (no hardware)

1. **Base image** (your current tune — never changed). 2. **Patch file** (`.vqpatch`).
3. **Apply patch** → result saved beside the base as `<name>_Patched.bin`, all checksums
corrected. A patch that changes program code must be written with **Write full**.
Each patch is made for one calibration (the report names it): an image with a different Cal ID,
or none readable, is refused — **Force** does not override that. Use the patch for your calibration.

## Settings page

| Setting | Notes |
|---|---|
| **Adapter** | The J2534 DLL; **Save as default** remembers it |
| **Minimum battery voltage** | Write refused below this (10–15 V; default 12.2 V) |
| **Supported calibrations** | The catalog shown beside each writable calibration (**Reload** after editing) |
| **Address lists** | The `Addresses` folder of Logger lists (**Open folder** / **Reload**) |
| **Log folder** | Where Logger CSV files go |
| **Make shortcut** | Makes `VQ_Flasher.lnk` for pinning to the taskbar |
| **Legal** | The off-road / no-warranty notice |

Settings are stored per user in `%LOCALAPPDATA%\VQ_Flasher\settings.json`.

## Troubleshooting

| Symptom | Likely cause → fix |
|---|---|
| No adapter listed | No 32-bit J2534 driver → install it, then **Detect** |
| "This adapter is 64-bit…" | Wrong DLL → choose the 32-bit one |
| Link test: adapter won't open | PC can't reach it → check the USB connection and driver |
| Link test: ECU silent | Key off / wiring → key on, check the OBD cable |
| Logger: "NOT LOGGING — this ECU is…" | No list for this calibration → add `Addresses\<Cal ID>_RAM_addresses.csv`, **Reload** |
| Read: "REFUSING TO READ" + a chip ID | Not an SH7058 → cannot be read |
| Write buttons stay grey | A condition isn't met → the line under the buttons says which |

For a problem to diagnose later, run the job from the command line with `--log run.txt`.
