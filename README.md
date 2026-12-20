# OpenOBD

OpenOBD is a local, read-only OBD-II diagnostic workstation for Linux. It talks to an
ELM327 adapter over Bluetooth Classic (Serial Port Profile) or USB serial, records
every exchange in a local SQLite database, and shows live data, trouble codes,
freeze frames, readiness monitors, Mode 06 results and fuel-trim trends in a
browser-based dashboard. Recorded sessions can be reopened and reviewed without
the car. An optional embedded Claude Code terminal can read the saved evidence
through read-only tools.

It works with any vehicle that supports standard OBD-II over ISO 15765-4 CAN
(29-bit or 11-bit). It never clears codes, never actuates anything, and has no
generic command input, reset, relearn, reprogramming or tuning path.

## Requirements

- Linux with Python 3.10 or newer.
- An ELM327-compatible adapter: Bluetooth Classic SPP (Bluetooth setup uses BlueZ,
  the system Python D-Bus binding and libbluetooth) or USB serial.
- A current browser. The desktop launcher opens a dedicated Chromium app window.
- Optional: an installed and signed-in Claude Code CLI for the Assistant view.
  Capture works offline without any AI account. The embedded CLI uses Linux
  Landlock and seccomp confinement, with no unrestricted fallback.

## Quick start

From a release archive, extract it and run:

```sh
./start-openobd --browser
```

The dashboard is at `http://127.0.0.1:8765`. `Ctrl+C` ends the console and closes
any active capture. Use `--port` to change the port and `--data-dir` to choose an
evidence directory (default `~/.local/share/openobd`).

`./start-openobd-desktop` opens the dashboard in a dedicated Chromium window and
starts the `openobd.service` systemd user unit if it is installed.
`./start-openobd-desktop --headless` starts only the background recorder.

From source:

```sh
npm ci --ignore-scripts --no-audit --no-fund
npm run build
python3 -m openobd --browser
```

`sh tools/package-linux.sh` builds a portable archive and its SHA-256 file.
Run the tests with `python3 -m unittest discover -s tests -v`.

### Optional systemd user service

Create `~/.config/systemd/user/openobd.service`:

```ini
[Unit]
Description=OpenOBD recorder

[Service]
ExecStart=%h/.local/opt/openobd/start-openobd
Restart=on-failure

[Install]
WantedBy=default.target
```

Adjust `ExecStart` to where you extracted the release, then run
`systemctl --user daemon-reload && systemctl --user enable --now openobd.service`.

## First vehicle capture

1. **Bluetooth:** park the car, plug in the adapter with the ignition off, then
   switch to ON without starting the engine. Select **Find Bluetooth ELM327**,
   choose your adapter by name, and select **Connect and record**. Enter the
   adapter PIN if BlueZ asks. The app checks that the adapter advertises the
   Classic Serial Port before sending any OBD request. Close other programs that
   use the adapter. **Advanced** is for an already paired Classic adapter with a
   known channel. BLE-only adapters are identified but need a model-specific
   transport that is not included.
2. **USB serial or an existing RFCOMM port:** choose **Use USB ELM327** and select a
   detected `/dev/ttyUSB*`, `/dev/ttyACM*`, `/dev/serial/by-id/*` or `/dev/rfcomm*`.
   Use the adapter's baud rate (often 38400 or 9600 on older units). Serial access
   usually needs membership in the `dialout` group (Debian/Ubuntu) or `uucp`
   (Arch Linux).
3. **Recording:** **Core** is the faster polling scope; **Wide** adds more supported
   channels. The vehicle profile defaults to **Automatic · standard OBD-II**.
   The identity panel shows the responding ECUs and the VIN the car reports; an
   optional lookup sends only a masked VIN to NHTSA vPIC. If you add your own
   profiles, the app warns when the selected profile disagrees with the VIN.
   An initial snapshot (codes, freeze frame, readiness, Mode 06, VIN) is saved
   automatically; use **Codes** to take another while connected.
4. **Notes and segments:** add timestamped observations and mark **New ignition
   segment** to compare periods with and without the symptom. Use **Sessions** to
   review, align and export recordings.

If the check-engine light is flashing, do not drive under load; a flashing light
means a misfire severe enough to damage the catalytic converter.

## Features

- Live dashboard for supported Mode 01 PIDs, with raw bytes kept for every exchange.
- Codes view with generic SAE J2012 descriptions, general likely-cause lists for
  common codes, and a "worth a look" summary from the snapshot.
- Fuel trends page with trims, phases and a heatmap.
- Read-only observation exercises: idle stability, misfire counter watch, fuel
  trims at idle vs 2500 rpm, oxygen sensor switching, and warm-up.
- Guided "Rich running / negative fuel trim" suite: eight read-only steps
  (baseline by load, crankcase vapor, EVAP purge, rail-pressure decay, cold start,
  misfire counts per cylinder, oil check, MAP steadiness). Each step records Mode
  01/06 readings before, during and after what you do and states a verdict that
  cites the raw values; the summary ranks likely causes. Thresholds are this
  app's heuristics, not manufacturer specifications.
- Connection repair: the Assistant can read a connection status report and run a
  fixed list of Bluetooth and handshake fixes. It cannot clear codes, run
  actuator tests, write to an ECU, or run arbitrary commands.
- NDJSON and CSV exports of recorded data.

## Data and privacy

Recordings live in `$XDG_DATA_HOME/openobd/data/` (normally
`~/.local/share/openobd/data/`). Exports can contain the VIN and your notes.
The dashboard listens on loopback only. Capture never calls Claude Code; when you
use the Assistant, the evidence you ask about is sent to its service under your
own login.

## Vehicle profiles

`openobd/vehicle_profiles/` holds optional JSON profiles that associate a label
and VIN attributes (make, model, year, engine, transmission) with reference
notes. No profiles are bundled; the default is **Automatic · standard OBD-II**.
Add a profile file there without changing acquisition.

## Extending

`openobd/elm.py` handles adapter framing and read allowlists; `openobd/protocol.py`
defines the signal decoders. `openobd/capture.py` owns request scheduling and
segment/snapshot state. `openobd/store.py` is the append-oriented evidence
ledger; `openobd/mcp.py` exposes its bounded read views.

## License

MIT. See [LICENSE](LICENSE). Bundled third-party assets keep their own licenses:
xterm.js and its fit add-on (MIT, see `openobd/site/vendor/`), and the Inter,
JetBrains Mono and Space Grotesk fonts (SIL Open Font License 1.1, see
`openobd/site/fonts/LICENSE.txt`).
