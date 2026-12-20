"""Test-only scenario ECU for the rich-trim suite. Lives under tests/ and is never shipped.

The values come from saved JSON fixtures (tests/fixtures/richtrim/*.json) shaped like a generic direct-injection gasoline engine,
plus a handful of operator actions (oil cap off, purge disabled, engine off or on) that the tests
or the screenshot harness switch, the way a person at the car would. There is no simulator in the app.
"""

import json
import math
import time
from pathlib import Path

from fake_ecu import FakeECU, buffer, frames, support_payload
from openobd.elm import Reply
from openobd.protocol import BASES, FUEL_STATUS, PID_SIGNALS

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "richtrim"


def load(name):
    return json.loads((FIXTURES/f"{name}.json").read_text())


def jitter(t, amplitude):
    return amplitude * (math.sin(t*7.3) * .6 + math.sin(t*13.1 + 1) * .4)


class ScenarioECU(FakeECU):
    def __init__(self, fixture, *, cold=False, clock=time.monotonic):
        super().__init__()
        self.fx = load(fixture) if isinstance(fixture, str) else fixture
        self.clock = clock
        self.cold = cold
        self.mode = "idle"            # idle, hold, cruise
        self.cap_off = False
        self.purge_off = False
        self.engine_on = not cold
        self.engine_started_at = clock() if not cold else None
        self.engine_stopped_at = None
        self.drop_next = 0            # number of upcoming non-AT exchanges to answer with a dropped link
        self.drop_on_shutoff = False
        self.commands = []
        self.misfire_started = clock()

    # --- operator actions
    def start_engine(self, now=None):
        self.engine_on = True
        self.engine_started_at = now if now is not None else self.clock()
        self.engine_stopped_at = None

    def stop_engine(self, now=None):
        self.engine_on = False
        self.engine_stopped_at = now if now is not None else self.clock()
        if self.drop_on_shutoff:
            self.drop_next = 1

    # --- physical values
    def region(self):
        return {"idle": "idle", "hold": "hold2500", "cruise": "cruise", "load": "loaded"}[self.mode]

    def row_for(self, region):
        if region == "loaded":
            return self.fx.get("loaded") or dict(self.fx["cruise"], map=62, rpm=1800, speed=25, load=55)
        return self.fx[region]

    def signal_values(self, now=None):
        now = self.clock() if now is None else now
        fx = self.fx
        region = self.region()
        row = self.row_for(region)
        running = self.engine_on
        since = (now - self.engine_started_at) if (running and self.engine_started_at is not None) else 0
        cold = self.cold and fx.get("cold") and (not running or since < fx["cold"]["ramp_s"])
        if cold:
            ramp = fx["cold"]["ramp_s"]
            coolant = fx["cold"]["start_coolant"] + (fx["coolant"] - fx["cold"]["start_coolant"]) * min(1, since/ramp) if running else fx["cold"]["start_coolant"]
            stft = fx["cold"]["stft_early"] if since < ramp*.55 else fx["cold"]["stft_warm"]
            ltft = fx["cold"]["ltft"]
        else:
            coolant, stft, ltft = fx["coolant"], row["stft"], row["ltft"]
        if running and self.cap_off:
            stft += fx["crankcase_effect_stft"]
        if running and self.purge_off:
            stft += fx["purge_effect_stft"]
        stft = max(-25.0, min(25.0, stft + (jitter(now, .25) if running else 0)))
        rpm = (row["rpm"] + jitter(now, 12)) if running else 0
        lam = row["lambda"] + jitter(now, .004)
        out = {"rpm": rpm, "speed": row["speed"] if running else 0, "coolant": coolant, "oil_temp": min(fx["oil_temp"], coolant + 3),
               "stft": stft if running else 0.0, "ltft": ltft, "lambda_i": lam, "lambda_v": lam, "wideband_i": 0.0, "wideband_v": 1.0,
               "map": row["map"] + (jitter(now*1.7, fx.get("map_swing_kpa", {}).get(region, .4)) if running else 0),
               "maf": row["maf"] if running else 0, "load": row["load"] if running else 0,
               "purge": 0 if self.purge_off or not running else row["purge"], "iat": 30, "barometer": 100, "volts": 14.0 if running else 12.4}
        if running or self.engine_stopped_at is None:
            out["rail_gauge"] = row["rail"] + jitter(now, .03)
        else:
            dt = now - self.engine_stopped_at
            pre = fx["idle"]["rail"]
            floor = fx["decay"]["floor_mpa"]
            out["rail_gauge"] = floor + (pre-floor) * math.exp(-dt/fx["decay"]["tau_s"]) + jitter(now, .01)
        out["fuel_status"] = 2 if coolant >= 25 else 1
        return out

    def parameters(self):
        v = self.signal_values()
        return {
            0x03: bytes([v["fuel_status"], 0]), 0x04: buffer(v["load"]*255/100), 0x05: buffer(v["coolant"]+40),
            0x06: buffer(128+v["stft"]*1.28), 0x07: buffer(128+v["ltft"]*1.28), 0x0B: buffer(v["map"]),
            0x0C: buffer(v["rpm"]*4, 2), 0x0D: buffer(v["speed"]), 0x0F: buffer(v["iat"]+40),
            0x10: buffer(v["maf"]*100, 2), 0x1F: buffer(10, 2), 0x23: buffer(v["rail_gauge"]*100, 2),
            0x2E: buffer(v["purge"]*255/100), 0x33: buffer(100),
            0x34: buffer(v["lambda_i"]*32768, 2) + b"\x80\x00", 0x42: buffer(v["volts"]*1000, 2),
            0x44: b"\x80\x00", 0x5C: buffer(v["oil_temp"]+40),
        }

    def exchange(self, command, timeout):
        if self.drop_next and not command.startswith("AT"):
            self.drop_next -= 1
            return Reply(command, time.time(), time.time(), 1, b"", "Adapter closed the connection")
        self.commands.append(command)
        if len(command) == 5 and command.startswith("01") and command[4] in "123456789":
            command = command[:4]          # single-reply count suffix: same answer, returned sooner
        return super().exchange(command, timeout)

    def response(self, mode, pid):
        if mode == 6 and 0xA2 <= (pid or 0) <= 0xA5:
            key = f"A{pid-0xA0:X}"
            base = self.fx["misfire"].get(key, 0)
            rise = self.fx.get("misfire_rise_per_10s", {}).get(key, 0)
            count = base + int((self.clock()-self.misfire_started) / 10 * rise)
            return (bytes([pid]) + b"\x0B\x24" + buffer(count//4, 2) + b"\x00\x00\xFF\xFF" +
                    bytes([pid]) + b"\x0C\x24" + buffer(count, 2) + b"\x00\x00\xFF\xFF")
        return super().response(mode, pid)

    # --- direct (virtual-time) items for unit tests that bypass the wire
    def items(self, pid, now):
        values = self.signal_values(now)
        keys = [s.key for s in PID_SIGNALS.get(pid, ())]
        if pid == 0x34:
            keys = ["lambda_i"]
        out = []
        for key in keys:
            if key in values:
                value = values[key]
                if key == "fuel_status":
                    value = FUEL_STATUS[value]
                if key == "map":
                    value = round(value)       # OBD reports MAP in whole kPa
                out.append(("sample", key, "7E8", value))
        return out
