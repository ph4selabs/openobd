# OpenOBD

OpenOBD is a local-first, read-only OBD-II diagnostic workstation for Linux. It connects to an ELM327-compatible adapter over Bluetooth Classic or USB/serial, records everything the car reports in a local SQLite database, and shows it in a clean dashboard that runs in your browser or in a desktop app window. It is written in Python with a small web UI, keeps your data on your own computer, and is released under the MIT license.

## Contents

- [Overview](#overview)
- [Capabilities](#capabilities)
- [Gaps and limitations](#gaps-and-limitations)
- [Choosing a Bluetooth adapter](#choosing-a-bluetooth-adapter)
- [Installation and running it](#installation-and-running-it)
- [Roadmap](#roadmap)
- [License and safety](#license-and-safety)

## Overview

- **Local-first:** the dashboard listens on `127.0.0.1` only, and recordings stay in `~/.local/share/openobd` (or `$XDG_DATA_HOME/openobd`).
- **Read-only:** OpenOBD only sends standard read requests. It never clears codes and never writes to any control module.
- **Any standard OBD-II car:** it works with vehicles that support standard OBD-II over CAN, and starts with the profile **Automatic · standard OBD-II**.
- **Works offline:** capture does not need an internet connection or an account. The optional Assistant view uses an installed Claude Code CLI with your own login.

## Capabilities

- **Standard OBD-II over CAN.** SAE J1979 requests over ISO 15765-4 CAN, trying 29-bit (500 kbit/s) first and then 11-bit (500 kbit/s), through an ELM327 adapter on Bluetooth Classic (Serial Port Profile) or USB/serial.
- **Automatic session snapshots.** When a capture starts, OpenOBD saves:
  - confirmed, pending and permanent trouble codes, with 239 bundled generic SAE J2012 descriptions and general likely-cause lists for common codes;
  - the freeze frame;
  - readiness monitors;
  - Mode 06 on-board monitor test results;
  - VIN and ECU information, where the car reports them. An optional lookup sends only a masked VIN to NHTSA vPIC.
- **Live dashboard and trends.** Live sensor values with **Core** (faster) and **Wide** (more channels) polling scopes, plus a Fuel trends page with charts of fuel trims and other sensors over time.
- **Guided read-only tests.** The Tests tab has:
  - five read-only exercises: idle stability, misfire counter watch (Mode 06), fuel trims at idle vs 2500 rpm, oxygen sensor activity, and coolant warm-up;
  - the eight-step "Rich running / negative fuel trim" suite: baseline at idle, 2500 rpm and cruise; crankcase vapor; EVAP purge; rail pressure decay after shutoff; cold start; misfire counts per cylinder; oil check; and MAP steadiness.

  These tests only read data. You do any physical step yourself, and each result cites the values it measured.
- **Recording and export.** Sessions are stored in a local SQLite database and can be reopened later without the car. Each session can be exported in full as NDJSON, and fuel trends can be exported as CSV.
- **Optional Assistant.** A built-in terminal runs the Claude Code CLI in a sandbox so it can read saved evidence through read-only tools. A connection helper can read a connection status report and run a fixed list of Linux Bluetooth/rfcomm fixes (turn Bluetooth on, scan, pair and connect, rebind the rfcomm channel, free a stale port, reconnect, restart the connection worker). It cannot clear codes, run actuator tests, write to an ECU, or run arbitrary commands.
- **Vehicle profiles.** A profile loader reads JSON profiles from `openobd/vehicle_profiles/`. It ships with only **Automatic · standard OBD-II**; you can add your own profiles there (see [Vehicle profiles](#vehicle-profiles)).

## Gaps and limitations

- **Strictly read-only.** OpenOBD never sends Mode 04 (clear codes) and never writes to any ECU. Only read modes (01, 02, 03, 06, 07, 09, 0A) are allowed.
- **Standard OBD-II powertrain and emissions data only.** It does not read manufacturer-specific, non-emissions modules such as ABS, airbag/SRS, body or transmission modules, and it does not read proprietary Mode 22 data.
- **No bidirectional controls.** There are no actuator tests (such as injector balance, EVAP solenoid actuation or bleeding), no relearns, no coding, no immobilizer or key programming, and no ECU flashing.
- **No OEM security gateway unlocks.** OpenOBD cannot unlock manufacturer security gateways, such as AutoAuth or SFD on newer vehicles.
- **ELM327 polling limits.** The ELM327 answers one request at a time in text form, so polling is sequential and slower than listening directly on the CAN bus. Fast events cannot be resolved, and some readings arrive only a few times per second.
- **CAN only.** Vehicles that use older non-CAN OBD-II protocols (such as K-Line) are not supported yet.

## Choosing a Bluetooth adapter

Adapter quality has a big effect on how OpenOBD feels to use.

- **Cheap generic ELM327 clones** usually work for basic live data, but they often have problems:
  - dropped frames and timeouts;
  - unreliable Bluetooth rfcomm channels;
  - incomplete multi-frame (ISO-TP) replies, which matters for Mode 06, 07 and 09 data such as monitor results and the VIN.
- **Better STN/OBDLink-class adapters**, such as the OBDLink LX, MX+ or EX (USB), generally give faster polling, cleaner multi-frame reads and far fewer disconnects.

A better adapter improves speed and reliability only. It does not unlock manufacturer-locked features such as bidirectional controls or access to non-emissions modules; those depend on the car and on the diagnostic software, not on the adapter.

## Installation and running it

### Prerequisites

- Linux with **Python 3.10 or newer**. OpenOBD uses only the Python standard library.
- For **Bluetooth** adapters: **BlueZ** (including `bluetoothctl`, and `rfcomm` for manual serial links), plus the system **Python D-Bus binding** (often packaged as `python-dbus`) and `libbluetooth`.
- For **USB/serial** adapters: permission to open the serial device. That usually means membership in the `dialout` group on Debian/Ubuntu or `uucp` on Arch Linux.
- A current web browser. For the desktop app window, **Chromium** (`chromium` or `chromium-browser`).
- Optional, for the Assistant: an installed and signed-in **Claude Code** CLI. The embedded terminal is sandboxed with Linux Landlock and seccomp.
- Optional, only to rebuild the terminal assets: Node.js and npm.

### Quick start from a git clone

```sh
git clone https://github.com/ph4selabs/openobd.git openobd
cd openobd
./start-openobd --browser
```

The terminal assets are already included in the repository, so no build step is needed. `--browser` opens the dashboard in your default browser; otherwise open `http://127.0.0.1:8765` yourself. Press `Ctrl+C` to stop.

Options for `./start-openobd` (or `python3 -m openobd`):

| Option | Meaning |
|---|---|
| `--port PORT` | Loopback port, 1024–65535 (default `8765`; `0` picks a free port) |
| `--data-dir DIR` | Evidence directory (default `~/.local/share/openobd`) |
| `--browser` | Open the dashboard in the default browser |

For a desktop app window:

```sh
./start-openobd --port 8765 &
chromium --app=http://127.0.0.1:8765
```

`./start-openobd-desktop` also opens a Chromium app window, but it first runs `systemctl --user start openobd.service`, so it needs the user service described below.

### Release tarball

Build a portable archive and its SHA-256 file:

```sh
sh tools/package-linux.sh            # writes to ../packages
sh tools/package-linux.sh ~/releases # or choose an output directory
```

Then, on the target computer:

```sh
tar -xzf openobd-<version>-linux-r<timestamp>.tar.gz
cd openobd-<version>-linux-r<timestamp>
./start-openobd --browser
```

### Optional systemd user service

Create `~/.config/systemd/user/openobd.service`, adjusting the path to where you extracted or cloned OpenOBD:

```ini
[Unit]
Description=OpenOBD recorder

[Service]
Type=simple
WorkingDirectory=%h/.local/opt/openobd
ExecStart=%h/.local/opt/openobd/start-openobd
UMask=0077
Restart=on-failure
TimeoutStopSec=20

[Install]
WantedBy=default.target
```

Then run:

```sh
systemctl --user daemon-reload
systemctl --user enable --now openobd.service
```

With the service installed, `./start-openobd-desktop` starts it and opens the dashboard in a Chromium app window, and `./start-openobd-desktop --headless` starts only the background recorder.

### Connecting to the car

1. Park the car, plug in the adapter with the ignition off, then turn the ignition ON.
2. **Bluetooth:** select **Find Bluetooth ELM327**, choose your adapter by name, and select **Connect and record**. Enter the adapter PIN if BlueZ asks for it. OpenOBD checks that the adapter offers the Classic Serial Port before sending any OBD request.
3. **USB/serial:** select **Use USB ELM327**, choose the serial port (`/dev/ttyUSB*`, `/dev/ttyACM*`, `/dev/serial/by-id/*` or `/dev/rfcomm*`) and the baud rate (38400 by default).

**Bluetooth pairing and rfcomm channels.** Many ELM327 adapters use Bluetooth Classic rfcomm **channel 1**, but some use **channel 2**. OpenOBD's **Advanced · enter a known Bluetooth address** option defaults to channel 2 and accepts channels 1–30, and the connection helper can rebind channel 1 or 2. If a paired adapter connects but never answers, try the other channel. For a manual serial link you can bind a port yourself, for example `rfcomm bind /dev/rfcomm0 <adapter-address> 2`, and then use **Use USB ELM327**.

Close other programs that are using the adapter before connecting.

### Vehicle profiles

Add a JSON file to `openobd/vehicle_profiles/`. Each profile needs at least an `id` and a `label`; `make`, `model`, `year`, `liters`, `transmission` and a list of VIN prefixes (`wmi`) are optional. For example:

```json
{
  "id": "my-car",
  "label": "My car (operator-selected)",
  "make": "Example",
  "model": "Model",
  "year": 2015,
  "wmi": ["ZZ9"]
}
```

Restart OpenOBD after adding a profile. If a profile includes a `reference` field, it must name one of the bundled reference topics.

### Tests

```sh
python3 -m unittest discover -s tests -v
```

The tests use test-only fake adapters and need no hardware. One browser scroll test is skipped unless node, Chromium and puppeteer-core are available.

## Roadmap

- **Summer planned work:** exploring **VAG-KKL (K-Line / KWP2000) scanner support for Volkswagen / Audi Group (VAG) vehicles**, so older VAG cars that use K-Line instead of CAN can be read too.
- Native Linux **SocketCAN / ISO-TP** support for faster, direct CAN access.
- **Community vehicle definition profiles** that add vehicle-specific reference notes on top of standard OBD-II.

Plans may change, and nothing on this list is available yet.

## License and safety

OpenOBD is released under the [MIT License](LICENSE). Bundled third-party assets keep their own licenses: xterm.js and its fit add-on (MIT, see `openobd/site/vendor/`), and the Inter, JetBrains Mono and Space Grotesk fonts (SIL Open Font License 1.1, see `openobd/site/fonts/LICENSE.txt`).

**Safety:** OpenOBD is a diagnostic aid, not a substitute for a qualified technician or the manufacturer's service information. Never look at or operate the app while driving; have a passenger use it, or review recordings later while parked.
