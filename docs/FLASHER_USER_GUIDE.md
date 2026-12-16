# VQ_Flasher — User Guide

How to use VQ_Flasher, page by page. For what each function does to the ECU
under the hood, read `FLASHER_OPERATIONS.md`.

---

## What you need

1. **A J2534 pass-thru adapter** (ISO15765 / CAN) on the OBD-II port, with its
   **32-bit** driver DLL installed. For a Wi-Fi adapter, join its network first.
2. **32-bit Python 3.** VQ_Flasher runs from source; nothing else is installed.
3. **A battery charger** on the vehicle — for writing only.

## Starting it

Double-click **`VQ_Flasher.bat`**. The window opens on the **ECU** page.

| Command | What you get |
|---|---|
| `VQ_Flasher.bat` | The window |
| `VQ_Flasher.bat --console` | The window, plus a console that echoes Output |
| `VQ_Flasher.bat --vin` | One job on the command line (see [Command line](#command-line)) |

## The window at a glance

- **Left rail** — the six pages. It shrinks to icons when the window is narrow.
- **Top of each page** — the page's main action (for example **Read ECU**).
- **Status bar** — the adapter in use (click it to open Settings), what the program
  is doing, a progress bar and **Stop** while a job runs, and **Show output**.
- **Output** — everything a job prints. It is hidden until it is needed: reads,
  writes, diagnostics and any failure open it automatically. Drag its top edge to
  resize it.

| Shortcut | Action |
|---|---|
| `Ctrl+1` … `Ctrl+6` | Switch page |
| `F5` | Start or stop logging |
| `Esc` | Stop the running job |
| `Ctrl+L` / `Ctrl+S` | Clear / save the output |

---

## First run: choose the adapter

1. Open **Settings**.
2. Pick your adapter from the list. **Detect** rescans the installed adapters.
3. The line under the list must say the adapter matches the program (32-bit).
4. Key on, then **Link test**. Output should show the adapter opening, the channel
   connecting, and the ECU answering.
5. **Save as default**.

A 64-bit adapter DLL will not load — this is the most common reason a link fails.

---

## ECU page

Key on (the engine may be running). Nothing on this page changes the ECU except
**Clear codes**.

**ECU Info** (top right) reads everything below in one go.

### Identity

| Field | Meaning |
|---|---|
| VIN | Shown on screen only. It is never saved or sent anywhere. |
| ECU name, Cal ID, CVN | As reported over OBD |
| ECU ID | The 11 characters stored at `0x8204`, e.g. `19BE2A00000` |
| Chip | The chip ID in the ECU's loader and the ECU's flash size, e.g. `SH705828N · 1 MB`. A write needs the Processor its Supported Calibrations row gives |
| Writing | Whether VQ_Flasher can write this ECU's calibration |
| Battery | The battery voltage as the ECU measures it. Red when it is below the write minimum |
| Current tune | The name of the `.bin` now on the ECU — the file last written with VQ_Flasher |
| VQ_Patch | Patch signature, version and settings layout, if a patch is installed |

### Trouble codes

**Read codes** lists stored, pending and permanent codes. **Clear codes…** asks
first; clearing also resets freeze-frame data and the readiness monitors.

### Diagnostics

- **Link test** — opens the adapter, connects, and pings the ECU.
- **Loader check** — confirms the recovery loader is intact. Run it before your
  first write. It compares the loader with the values for the ECU's own program from
  Supported Calibrations. If that ECU has no loader values yet, it shows what it found
  and says **NOT CONFIRMED**.

---

## Logger page

Live data read from ECU memory. Read-only; the engine can be running.

1. Tick the parameters to watch.
   - **Rest the pointer on a parameter** for a short description: what it is, what
     its values mean, and what it is useful for.
   - Click a **category name** to select or clear the whole category.
   - **Show** picks what is listed: **Typical** (the most useful 30 or so,
     the default) or **All parameters**. A ticked parameter keeps logging when
     it is not shown; the count at the top says how many are out of view.
   - **Search all parameters** finds any parameter by name or category,
     whatever Show is set to.
   - **Common** selects your saved set; **Save as Common** stores the current
     selection as that set. **All** selects everything listed; **None** clears
     the selection.
2. Tick **Save CSV log** if you want a file. It is off by default.
3. **Start logging** (`F5`). The **Dashboard** window opens with one tile per
   parameter, showing the value and its minimum – maximum for the session.
   It always logs as fast as it can, up to 20 samples per second; the
   dashboard shows the rate it reached.
4. **Stop logging** (`F5`, `Esc`, or close the dashboard).

**Custom addresses** takes raw hex addresses, comma-separated. Add `:N` to read N
bytes or `&MASK` to keep individual bits, e.g. `0xFFFF2838:1, 0xFFFF24A4&0x04`.

CSV logs are saved as `VQ40DE_live_<date>_<time>.csv` in the log folder
(Settings → Log folder; `logs\` by default).

The parameters come from the **address list for the ECU's calibration**, a CSV in
the `Addresses` folder named after its Cal ID (`19BE2A_RAM_addresses.csv`).

- **A list is specific to one calibration.** On another calibration the same
  addresses hold other values, so the Logger checks the ECU's Cal ID when it starts
  and stops before logging if the list is for another calibration.
- The Logger switches to the right list whenever VQ_Flasher reads an ECU ID
  (ECU Info, a read, or starting the Logger). With no list for that calibration the
  page says so; custom addresses can still be logged.
- If the folder has no 19BE2A list, a small built-in list for 19BE2A is used.

Which parameters are **Typical** is set by the list's **List** column: a row
marked `Typical` is in it, a blank row only shows under All parameters. Edit the
column and press **Reload** (Settings → Address lists) to change it. Nothing is
ever removed from the file.

The descriptions come from the list's **Description** column. To change one, or to
describe a parameter you add, edit that cell and press **Reload** (Settings → Address lists). A
parameter with an empty Description simply has no pop-up.

---

## Read page

Saves the ECU's flash to a `.bin`. Read-only — take a full read of your own ECU
before your first write.

1. Choose **what to read**:
   - **Full flash** — the whole flash: loader, calibration and program (1 MB on
     19BE2A). The ECU allows only small reads, so this takes several minutes.
   - **Calibration only** — much faster, 1 MB ECUs only. The loader and program are copied from
     the reference image, which is first checked against this ECU; if they do not
     match, the read stops.
2. **Save to** — a file or a folder. Left blank, the read goes to the `backups`
   folder as `<ECU ID>_backup_<date>_<time>.bin`.
3. **Reference image** — optional for a full read, required for calibration only.
   With **Compare the read with the reference image** ticked, the differences are
   listed in Output. A written ECU always differs from its file in the 128-byte
   boot-flag record at `0x08080`: the loader sets it to `00` when a write finishes,
   while the file keeps the factory `EE`. Output reports that as **MATCH**.
4. **Read ECU**. **Stop** (or `Esc`) cancels; no partial file is written.

**How big the read is.** Before reading, VQ_Flasher reads the chip ID from the ECU's
loader; the chip sets the size (SH7055 = 512 KB, SH7058 = 1 MB, SH7059 = 1.5 MB).

- When the chip is one it knows, the chip decides. If the catalog's **ECU Size** or
  **Processor** disagrees, Output says which cell to fix.
- When it is not (a later SH725xx chip, or none found), the size comes from
  Supported Calibrations: the **ECU Size** of the row for the ECU's Cal ID, or of a row
  whose **Processor** is the ECU's exact chip text. The Cal ID is the ECU ID at
  `0x8204`, or, when that is not there, the standard OBD Cal ID. With neither size, the
  read is refused and Output says what to fill in.
- **Before the read**, the ECU must answer at the last bytes of that size; if it does
  not, the size is wrong and nothing is read.
- **After the file is saved**, one read just past the end must be refused. If real data
  comes back, Output and the status bar warn that the file may be incomplete.

Output states the chip, the size and where it came from, the ECU ID and whether that
calibration can be written. If the ECU does not answer, the read stops with an error
and nothing is saved.

**How a read guards against a bad file.**

- **Retried blocks are read again.** A block that needed a retry, and the block after
  it, are read once more and compared. If they differ, a third read decides; if all
  three differ, nothing is saved.
- **The checksums are checked** with the checksum layout that fits the read (from
  Supported Calibrations); every check must be valid. With no layout, Output says they
  were not checked. If one is wrong,
  the file is saved with `_CHECKSUMS_BAD` in its name, and Output and the status bar
  warn you. On a calibration-only read this usually means the reference is not this
  ECU's.
- **Possibly short files are renamed.** If the ECU answers past the end, the file gets
  `_INCOMPLETE` in its name.
- **No partial files.** The file is written as `.part` and renamed only when complete,
  so a disk error leaves nothing behind.

---

## Write page

Writes a calibration or a full image to the ECU.

### Battery voltage

The ECU's own battery reading is taken when the write is checked, before anything is sent, and shown
in Output.

- A write is refused if the ECU reads the battery below the minimum (**12.2 V** unless you change it
  in Settings).
- If the ECU does not report the voltage, Output shows a warning and the write goes ahead. An ECU
  waiting in its loader after an interrupted write never reports it. Make sure the charger is connected.

### Write full asks first

**Write full** opens a confirmation before anything starts: the write takes about 10 minutes, the
cooling fan runs the whole time, and a battery charger must be connected. **Cancel** (or `Esc`) stops
there and nothing is sent.

### Which calibrations can be written

The ones on rows marked **Yes** in `Supported Calibrations.csv` that also have a
checksum layout row marked **Yes**; today that is **19BE2A**. A write starts only when
the image **and** the ECU both report the same one of those Cal IDs, and both loaders
carry that row's **Processor** (`SH705828N`). This is checked before anything is sent.
See
[Supported Calibrations](#supported-calibrations).

### Steps

1. **Image file** — browse to the 1 MB `.bin`. The card shows its calibration,
   whether it can be written, its tune name, checksums and VQ_Patch version. If the
   image cannot be written, a notice says why.
2. **Before you write** — confirm all three, then tick the box:
   - Engine off, key on.
   - Battery charger connected.
   - Vehicle stationary, nothing else using the OBD port.
3. Type `FLASH` in the arm box.
4. Choose the write:

   | Button | Writes | Use it for |
   |---|---|---|
   | **Write calibration** | The calibration block only | A tune change. The ECU keeps its program, which must match the image. |
   | **Write full** | Calibration and program | An image with VQ_Patch code, or recovering an interrupted write. |

5. Watch Output. Do not touch the key until it tells you to.
6. **WAIT FOR COOLING FAN OFF.** The ECU runs the cooling fan during a write and
   for about 5 seconds after it. VQ_Flasher counts those 5 seconds down before it
   prompts you; leave the key on until the fan has stopped.
7. When Output says so, switch the key **off for 15 seconds**, then on.

The arm box is cleared after every write.

### What happens to your file

- A **writable** file is stamped with its own file name (the tune name), its
  checksums are corrected, and it is saved. After a successful write it is set
  **read-only**, so the file on disk is exactly what is in the ECU.
- A **read-only** file is never edited. It is written only if its checksums are
  valid and its stamp matches its file name. To let VQ_Flasher correct it, clear
  the read-only flag in the file's Properties.

### If a write is refused

| Message | What to do |
|---|---|
| The ECU reads the battery below the minimum | Connect a charger, or let it charge longer, and try again |
| Calibration not in the Supported Calibrations list | The image or the ECU is a calibration VQ_Flasher has not been proven on. It cannot be written. |
| The ECU is calibration X but this image is for Y | Use an image for the calibration the ECU reports. |
| The program in the ECU does not match the image | Use **Write full**. |
| The ECU did not answer (calibration-only write) | The ECU is in its loader. Use **Write full**. |
| Read-only file with wrong checksums or stamp | Clear the file's read-only flag and try again. |
| No checksum layout row marked Yes lists the Cal ID | Its checksums cannot be made right. See [Checksum layouts](#checksum-layouts). |

### If a write is interrupted

The ECU waits in its loader, which this tool cannot overwrite. Restore the
preconditions and run **Write full** again with the same image.

### Confirming a write

After the power-cycle, open **ECU** and press **ECU Info**. The current tune should be
your file's name. For a byte-level check, do a calibration-only **Read** against
your file.

---

## Patch page

Applies a VQ_Patch file to an image on disk. No hardware is involved.

1. **Base image** — your current tune. It is never changed.
2. **Patch file** — the `.vqpatch`.
3. **Apply patch**. The result is saved beside the base image as
   `<name>_Patched.bin` with all checksums corrected, and a report appears under
   **Result**.

Each patch is made for one calibration (its folder and report name it). The patcher
refuses an image whose Cal ID is a different one, or that has no readable Cal ID -
**Force** does not change that; use the patch made for your calibration. It also
refuses a base that is not the ROM the patch was built for. **Force** is only for a
base you know already carries the same patch.

A patch installs its default settings; tune them afterwards. A patch that changes
program code must be written with **Write full**.

---

## Settings page

| Setting | Notes |
|---|---|
| **Adapter** | The J2534 DLL. **Save as default** remembers it. |
| **Minimum battery voltage** | A write is refused below this ECU reading. 10–15 V; default 12.2 V. Saved when you press Enter or leave the field. |
| **Supported calibrations** | The calibration catalog: details shown beside each writable calibration. **Reload** after editing it. |
| **Address lists** | The `Addresses` folder of Logger lists, one per calibration. **Open folder**; **Reload** after editing a list. |
| **Log folder** | Where Logger CSV files go. |
| **Checksum layouts** | The layouts Supported Calibrations lists. **Find in a file** searches a `.bin` for its checksums. |
| **Make shortcut** | Makes `VQ_Flasher.lnk` beside the launcher, with the VQ_Flasher icon. Right-click it → **Pin to taskbar**. Make it again after moving the folder. |

Settings are stored per user in `%LOCALAPPDATA%\VQ_Flasher\settings.json`.

### Supported Calibrations

`Supported Calibrations.csv` sits next to `VQ_Flasher.bat`. It is the catalog of
Xterra and Frontier VQ40DE engine calibrations (2005–2019), one row per calibration,
plus `reference` rows with notes and sources. **It is VQ_Flasher's write gate**, so it
is the one file to update as more is learned about each calibration. Open it in Excel,
save it as CSV, then press **Reload** next to it in Settings.

Settings shows which Cal IDs are writable, and why any row marked Yes is held back.
The image and the ECU must still report the **same** Cal ID: a `19BE2A` image is not
written to a `19BE2C` ECU.

| Column | Meaning |
|---|---|
| **VQ_Flasher Supported** | `Yes` on the rows VQ_Flasher may write: the row's latest Cal ID and every older revision. Mark a row Yes only once it is proven on a vehicle. |
| **latest_rom_id** | The newest Cal ID of the row, e.g. `19BE2C`. |
| **older_or_service_pns_that_flash_to_it** | Older revisions, e.g. `9BE2A; 9BE2B`. Each counts as Cal ID `1` + the suffix (`19BE2A`). |
| **ECU Size** | The ECU's flash size: `1 MB`, `1.5 MB`, `1024 KB`. `(INF)` marks an inferred value; blank or `Unknown` claims nothing. |
| **Processor** | The chip text in the ECU's loader (`SH705828N`), or just its family (`SH7058`). Same `(INF)` / `Unknown` rules. |
| **Checksum Layout** | Only on `checksum layout` rows: where one ECU program keeps its checksums. See below. |

**A row marked Yes needs both ECU Size and Processor**, confirmed: not blank, not
`Unknown`, not `(INF)`, and the Processor as the full chip text (`SH705828N`, not
`SH7058`). The image must be that size, and the image's and the ECU's loaders must carry
that Processor. A Yes row that falls short is held back, with the reason in Settings.

- The **Cal ID** is the leading part of the ECU ID at `0x8204` (`19BE2A` in
  `19BE2A00000`). A tune keeps the Cal ID of the stock calibration it started from.
- If the file is missing or cannot be read, **nothing is written**. Reading, logging
  and diagnostics still work.
- **VQ_Flasher's write code handles 1 MB SH7058 ECUs only.** A Yes row for any other
  size or chip is held back with that reason: that needs a program change, not a CSV
  change.
- **For reading,** ECU Info and Read compare ECU Size and Processor with the ECU's chip
  and note a disagreement. They size a read only when the chip is unknown, and the ECU
  must confirm that size.
- A calibration is added only after it has been proven on a vehicle: the checksum
  layout and the write path are verified per calibration.

### Checksum layouts

Each ECU program keeps its checksums in its own places. A `checksum layout` row in
Supported Calibrations says where, for the Cal IDs in its `latest_rom_id`.

- **19BE2A** is proven on a vehicle and marked **Yes**.
- **19CJ3A** was found on a read of a 19CJ3A ECU. It is not marked Yes.
- **A Yes calibration needs a layout row marked Yes** that lists its Cal ID. Without
  one it is held back, and Settings says so: today 19BE2B and 19BE2C wait for one.
- **Reads** check the file with the layout that fits it.
- **The Loader check** uses the row's optional `loader` values: the loader's start
  address and checksum.

**Find in a file** (Settings → Checksum layouts) searches a `.bin` and puts what it
finds in Output:

1. Use a stock read of the ECU, so its checksums are all valid.
2. If a row already describes it, Output says so.
3. Otherwise, add a row: record_type `checksum layout`, the Cal ID in `latest_rom_id`,
   and the cell from Output in **Checksum Layout**.
4. **Before marking it Yes,** confirm each check in the ECU's program. The search
   finds only the kinds VQ_Flasher knows; a missed check would set a trouble code at
   key-on after a write.

### Legal

Settings → **Legal** holds the notice: off-road and competition use only, use at your
own risk, no warranty, not affiliated with Nissan or Renesas. The README has the full
text.

---

## Command line

`VQ_Flasher.bat --help` lists every option. Each runs one job and prints to the console.

```
Adapter
  --list                         list J2534 adapters and their bitness
  --probe                        link test
  --dll PATH                     use this adapter DLL

ECU
  --vin                          read the VIN
  --ecu-info                     identity, write-gate status, current tune, VQ_Patch, battery
  --dtc                          read trouble codes
  --clear-dtc                    clear trouble codes
  --loader-probe                 loader check

Logger
  --monitor rpm,coolant_C,0xFFFF2838    live data (Ctrl+C stops)
  --hz N                         samples per second (default and maximum 20)
  --live-params                  list the built-in parameter names

Read
  --backup                       read the full flash
  --backup --fast --verify-backup REF.bin    calibration only
  --backup-out PATH              output file or folder
  --verify-backup REF.bin        compare the read with a reference

Write
  --recover-cal  --firmware IMAGE.bin --arm FLASH    write the calibration
  --recover-full --firmware IMAGE.bin --arm FLASH    write calibration + program
  --supported-cals FILE.csv      read calibration details from this catalog
  --min-volts V                  minimum battery voltage for this write (default: Settings, else 12.2)

Patch
  --apply-patch P.vqpatch --firmware BASE.bin [--out PATH] [--force]

Other
  --find-checksums FILE.bin      find where a .bin keeps its checksums
  --log FILE                     save the request/response frames of this run
  --selftest                     offline logic tests (no hardware)
  --shortcut                     make the taskbar shortcut (VQ_Flasher.lnk)
  --version                      show the version
```

The same checks (calibration, loader, battery) apply on the command line.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| No adapter in the list | No 32-bit J2534 driver installed | Install the adapter's 32-bit driver, then **Detect** |
| "This adapter is 64-bit…" | Wrong DLL | Choose the 32-bit DLL |
| Link test: adapter does not open | PC cannot reach the adapter | Check USB, or join the adapter's Wi-Fi network |
| Link test: channel opens, ECU silent | Key off, or wiring | Key on; check the OBD cable |
| Identity fields empty | ECU not fully awake | Wait a few seconds after key-on and read again |
| Logger: "NOT LOGGING - this ECU is …" | No address list for this ECU's calibration | Add `Addresses\<Cal ID>_RAM_addresses.csv`, then **Reload** |
| Read: "REFUSING TO READ … Fill in ECU Size" | The chip is one VQ_Flasher does not know, and the catalog has no size for it | Fill in **ECU Size** (and **Processor**) on the ECU's row, then read again |
| Read: "REFUSING TO READ … does not answer at 0x…" | The size used is bigger than the ECU's flash | Correct **ECU Size** / **Processor** for that row |
| Read: "WARNING … may be INCOMPLETE" | The ECU answers past the size used | Do not rely on the file as a full backup; check the row's size |
| Read: file ends `_CHECKSUMS_BAD` | The read, the reference or the ECU's flash is wrong | Read again; keep the file until a second read matches it |
| Read: "checksums: not checked" | No checksum layout fits this ECU's program | **Find in a file** on the read (Settings → Checksum layouts) |
| Read: "read FAILED … three reads" | The ECU gave different data each time | Check the connection and read again |
| Write page: **Not writable** / **Nothing writable** | The image's row is not marked Yes, or is held back (Settings says why) | Fix the row in Supported Calibrations, then **Reload** (Settings) |
| Write page: **Other loader** / **Size mismatch** | The image's loader or size differs from its row's Processor / ECU Size | Use an image for this ECU, or correct the row |
| Write buttons stay grey | A condition is not met | The line under the buttons names what is missing |

For a problem you want to diagnose later, run the job from the command line with
`--log run.txt` and keep the file.
