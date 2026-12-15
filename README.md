# VQ_Flasher

A self-contained Windows tool for the **Nissan VQ40DE engine ECU (Renesas SH7058)**.
Over a J2534 adapter it reads ECU identity and trouble codes, logs live data, backs up
the 1 MB flash, and writes a calibration or a full image. It also applies VQ_Patch files
to an image offline.

> ⚠️ **Off-road use only.** Writing an ECU can damage the engine or make
> the vehicle unsafe, and can be illegal on public roads. Keep a verified backup and use
> entirely at your own risk — see [LICENSE](LICENSE).

## Quick start

1. Install a **32-bit J2534 adapter driver** and **32-bit Python 3** (see [Hardware](#hardware)).
2. Double-click **`VQ_Flasher.bat`**.
3. **Settings → pick your adapter → Link test.** Then, on the **ECU** page, **ECU Info**.

Before your first write, use **Read** to back up your own ECU. Make sure to save the stock bin and set it to read only. Full step-by-step:
[`docs/FLASHER_USER_GUIDE.md`](docs/FLASHER_USER_GUIDE.md).

## What it does

| Page | Purpose |
|---|---|
| **ECU** | Identity (VIN, Cal ID, CVN, ECU ID, current tune, VQ_Patch), trouble codes, link & loader checks |
| **Logger** | Live data from ECU memory, with a pop-out dashboard and optional CSV log |
| **Read** | Back up the flash to a `.bin` — full 1 MB or calibration-only |
| **Write** | Write a calibration, or a full image (calibration + program) |
| **Patch** | Apply a VQ_Patch file to an image on disk (no hardware) |
| **Settings** | Adapter, write safety, calibration catalog, address lists, log folder |

How it communicates with the ECU, in plain language:
[`docs/FLASHER_OPERATIONS.md`](docs/FLASHER_OPERATIONS.md).

## Hardware

**Requirement:** any **SAE J2534 pass-thru adapter** that supports **ISO 15765 (CAN)**,
with a **32-bit Windows driver**, connected **over USB**.

> **Use a wired USB connection.** Wireless (Wi-Fi / Bluetooth) adapters are currently
> **unreliable** for the sustained reads and writes this tool performs — a dropped link
> mid-write is exactly what you want to avoid.

**Suggested adapters:**

- Any mainstream USB J2534 interface (e.g. Tactrix OpenPort 2.0, GODIAG GT101, or similar).
- **No J2534 interface? A low-cost option:** a **Macchina A0** (an ESP32-based OBD-II
  dongle) running the open-source **esp32-isotp-ble-bridge** firmware by Switchleg1 —
  <https://github.com/Switchleg1/esp32-isotp-ble-bridge> — used **over USB** with its
  J2534 driver. VQ_Flasher already handles this bridge's CAN-ID format. (Use the USB link,
  not the wireless one.)

**Also needed:** 32-bit Python 3 (nothing else to install; there is no packaged `.exe`),
and a battery charger on the vehicle for writing.

## Which ECUs

- **Reading** works on any VQ40DE ECU with an **SH7058** chip (proven on 19BE2A; pre-2008
  ECUs may not answer over CAN). A read covers exactly 1 MB and is refused on any other chip.
- **Writing** is limited to the calibrations built into VQ_Flasher — **19BE2A, 19BE2B,
  19BE2C** — and the `SH705828N` loader. The image and the ECU must report the same Cal ID.
- **Logging** uses the address list for the ECU's own calibration (`Addresses/<Cal ID>_RAM_addresses.csv`).

## Related projects

Part of the VQ40DE tuning toolset:

- **VQ_Definitions** — TunerPro XDF definitions, a tuning guide, and the calibration
  catalog for VQ40 ECUs. Use these to open a `.bin` and edit it into a tune.
  <https://github.com/aws4273/VQ_Definitions>
- **VQ_Patch** — the patch system behind the `.vqpatch` files the **Patch** page applies:
  prebuilt code and table modifications for the ECU image.
  <https://github.com/aws4273/VQ_Patch>

## Layout

```
VQ_Flasher/
  VQ_Flasher.bat               launcher
  Supported Calibrations.csv   VQ40DE calibration catalog (details shown beside each calibration)
  Addresses/                   Logger address lists, one per calibration
  app/                         Python source
  docs/                        user guide + operations notes
  LICENSE
```

Created per user at runtime (not in this repository): `settings.json` in
`%LOCALAPPDATA%\VQ_Flasher\`, the `backups/` and `logs/` folders, and the
`VQ_Flasher.lnk` taskbar shortcut.

## Safety

- Reading, logging and diagnostics change nothing on the ECU.
- The ECU's loader refuses every write below `0x08200`, so this tool cannot overwrite it;
  an interrupted write leaves the ECU recoverable with **Write full**.
- A write finalizes only after the ECU's own checksum of what was written passes.

## License & legal

Released under a **custom non-commercial license** (MIT-based) — see [LICENSE](LICENSE).
You may use, modify and share it for **non-commercial** purposes; it may not be sold,
used commercially (including charging to flash/tune vehicles), or used as the basis for a
commercial tool. The Software is provided **as is, with no warranty**, for **off-road and
competition use only**, and is **not affiliated with Nissan or Renesas** — those names
identify only the compatible vehicles and hardware.
