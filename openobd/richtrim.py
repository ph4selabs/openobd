"""Guided "Rich running / negative fuel trim" test suite.

Read-only. The suite only schedules Mode 01 (live data) and Mode 06 (misfire monitors) reads that go
through elm.read_request's allowlist. It never actuates anything and never clears codes. The operator does
every physical action (pulling the oil cap, unplugging a purge valve, switching the engine off). For each
step the app records live data before, during and after the action, computes the change, and states a
verdict that cites the raw values it measured.

Thresholds below are heuristics chosen for this workstation. They are not manufacturer specifications
(makers generally do not publish decay-rate or trim limits) and every result says so.
"""

import statistics
from collections import deque

from .elm import ADAPTER_SETTINGS
from .exercises import Exercise, MisfireWatch, engine_values, stats, warm_idle_problem

SUITE_ID = "rich-trim"
TITLE = "Rich running / negative fuel trim"

# Number = the order used in the request and in the picker. RUN_ORDER = a practical order for a car that
# starts cold: oil check and cold start first, rail-pressure decay last because it ends with the engine off.
NUMBER = {"baseline": 1, "crankcase": 2, "purge": 3, "decay": 4, "coldstart": 5, "misfire": 6, "oil": 7, "map": 8}
RUN_ORDER = ("oil", "coldstart", "baseline", "map", "crankcase", "purge", "misfire", "decay")

HEURISTIC = {
    "rich_total_trim_pct": -10,        # STFT+LTFT at or below this counts as rich
    "idle_vs_load_improvement_pts": 10, # trims at load this many points less negative than idle = idle-only
    "stft_pegged_pct": -24.5,          # STFT at or below this is treated as sitting on its limit
    "vapor_rise_pts": 5,               # STFT rise that counts as a response (crankcase / purge tests)
    "vapor_strong_pts": 10,
    "lambda_rise": 0.03,               # measured lambda rise treated like a trim response when STFT is pegged
    "decay_fast_30s_pct": 50,          # rail pressure lost within 30 s of shutoff = fast drop
    "decay_elevated_30s_pct": 25,
    "decay_repeat_tolerance_pts": 15,
    "cold_coolant_c": 45,
    "ltft_near_limit_pct": -22,        # LTFT at or below this is treated as close to its own limit
    "map_steady_kpa": 2.0,             # 2-second MAP swing (90th percentile) at or below this = steady
    "map_unsteady_kpa": 4.0,           # at or above this = gross unsteadiness
    "map_loaded_kpa": 55,              # MAP at or above this (with rpm 1200+) counts as "under load"
}
CEL_WARNING = ("A flashing check-engine light means the engine is misfiring hard enough to damage the catalytic "
               "converter. Do not drive under load (no hills, no hard acceleration, no towing). Keep any driving "
               "short and gentle, and have it checked before further driving.")
SPEC_NOTE = ("These thresholds are this app's heuristics, not manufacturer specifications. Vehicle makers generally "
             "do not publish fuel-trim or rail-pressure decay limits.")

LINKS = []   # No bundled manufacturer bulletins; the report lists references only when present.

CAUSES = ("injector_leak", "oil_vapor", "purge_valve", "af_sensor", "high_pressure", "valvetrain")
CAUSE_LABEL = {
    "injector_leak": "Leaking or over-delivering injector",
    "oil_vapor": "Fuel vapor from oil dilution (crankcase / PCV)",
    "purge_valve": "EVAP purge valve stuck or leaking open",
    "af_sensor": "Air/fuel (wideband) sensor reading wrong",
    "high_pressure": "Fuel rail pressure too high",
    "valvetrain": "Worn camshaft lobe or rocker arm (valve train) on the misfiring cylinders",
}
CAUSE_NEXT = {
    "injector_leak": ("Have a shop confirm with a rail-pressure hold test on a gauge and an injector leak/balance "
                      "test, and look for fuel-wet spark plugs. Check your VIN for open recalls or service "
                      "campaigns."),
    "oil_vapor": ("Change the oil and filter soon (fuel in the oil thins it), then repeat the crankcase test and "
                  "watch whether the trims recover over the next drives. Ask for an oil fuel-dilution analysis "
                  "and check whether any engine software updates apply to your VIN."),
    "purge_valve": ("Replace or bench-test the EVAP purge solenoid and check its hoses. A purge valve that is stuck "
                    "open pulls fuel vapor into the intake at idle."),
    "af_sensor": ("Have the upstream air/fuel sensor, its wiring and connector, and any exhaust leak ahead of it "
                  "checked with a scan tool that shows the sensor signal. Compare MAF and MAP readings for sense."),
    "valvetrain": ("OBD data can only point at this, never prove it. Have a dealer or shop check your VIN for service "
                   "bulletin or warranty coverage, then inspect the cam lobes and rocker arms with the valve cover off and do a "
                   "compression or leak-down test on the misfiring cylinders. Do not drive under load while the "
                   "check-engine light is flashing."),
    "high_pressure": ("Check actual rail pressure with a gauge or enhanced scan tool against the manufacturer's "
                      "specification in the service manual, and inspect the pressure sensor and high-pressure pump."),
}

# ---------------------------------------------------------------- small helpers


def fmt(value, digits=1):
    if value is None:
        return "n/a"
    text = f"{value:.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def mean(values):
    return statistics.fmean(values) if values else None


def thin(points, limit):
    if len(points) <= limit:
        return [[round(t, 2), v] for t, v in points]
    step = len(points) / limit
    return [[round(points[int(i*step)][0], 2), points[int(i*step)][1]] for i in range(limit)]


def stat_text(label, st, unit="", digits=1):
    if not st:
        return f"{label}: not reported"
    return (f"{label} mean {fmt(st['mean'], digits)}{unit} (min {fmt(st['min'], digits)}, "
            f"max {fmt(st['max'], digits)}, n={st['n']})")


def numeric(points, start=None, end=None):
    return [v for t, v in points if isinstance(v, (int, float)) and (start is None or t >= start)
            and (end is None or t <= end)]


# ---------------------------------------------------------------- stages and steps


class Stage:
    def __init__(self, key, label, prompt, *, seconds=None, min_seconds=0, max_seconds=None, button=None,
                 gate=None, wait_for=None, wait_prompt="", wait_timeout=150, auto_end=None, rates="base",
                 optional=False):
        self.key, self.label, self.prompt = key, label, prompt
        self.seconds, self.min_seconds, self.max_seconds = seconds, min_seconds, max_seconds
        self.button, self.gate, self.wait_for, self.wait_prompt = button, gate, wait_for, wait_prompt
        self.wait_timeout, self.auto_end, self.rates, self.optional = wait_timeout, auto_end, rates, optional


class Step:
    id = ""
    title = ""
    blurb = ""
    safety = ""
    intro = ""
    needs = ()
    live_data = True   # needs a live ECU reading to work

    def __init__(self, suite, now):
        self.suite = suite
        self.status = "pending"       # pending, running, finished, skipped, cancelled, incomplete
        self.reason = ""
        self.state = "intro"          # intro, waiting, recording, question, done
        self.stages = self.build()
        self.index = -1
        self.entered = now            # when the current state began
        self.stage_t0 = {}
        self.stage_t1 = {}
        self.active = 0.0
        self.last_feed = now
        self.data = {}
        self.stage_notes = {}
        self.result = {}
        self.notice = ""
        missing = [pid for pid in self.needs if pid not in suite.advertised]
        if missing:
            self.finish("skipped", "The ECU does not advertise PID " + ", ".join(f"{p:02X}" for p in missing))

    # --- to override
    def build(self):
        return []

    def check_intro(self):
        """None when the step can start, ('wait', why) while data is missing, ('skip', why) when it cannot run."""
        return None

    def analyze(self):
        return {}

    # --- helpers
    @property
    def done(self):
        return self.state == "done"

    @property
    def spec(self):
        return self.stages[self.index] if 0 <= self.index < len(self.stages) else None

    def finish(self, status, reason=""):
        if self.state == "done":
            return
        self.state, self.status, self.reason = "done", status, reason

    def latest(self, key):
        return self.suite.latest.get(key)

    def points(self, stage, key):
        return self.data.get(stage, {}).get(key, [])

    def abs_time(self, now):
        return round(now - self.suite.started, 2)

    # --- state machine
    def tick(self, now):
        if self.state == "intro":
            verdict = self.check_intro()
            if verdict and verdict[0] == "skip":
                self.finish("skipped", verdict[1])
            self.notice = verdict[1] if verdict and verdict[0] == "wait" else ""
        elif self.state == "waiting":
            spec = self.spec
            if getattr(self, spec.wait_for)():
                self.begin(now)
            elif now - self.entered > spec.wait_timeout:
                self.end_stage(now, timed_out=True)
        elif self.state == "recording":
            spec = self.spec
            elapsed = now - self.stage_t0[spec.key]
            progress = self.active if spec.gate else elapsed
            end = False
            if spec.auto_end and elapsed >= spec.min_seconds and getattr(self, spec.auto_end)():
                end = True
            if spec.seconds is not None and progress >= spec.seconds:
                end = True
            if spec.max_seconds and elapsed >= spec.max_seconds:
                end = True
            if end:
                self.end_stage(now)

    def enter_stage(self, now, index):
        self.index = index
        self.entered = now
        spec = self.spec
        self.data.setdefault(spec.key, {})
        if spec.wait_for and not getattr(self, spec.wait_for)():
            self.state = "waiting"
        else:
            self.begin(now)

    def begin(self, now):
        spec = self.spec
        self.state = "recording"
        self.status = "running"
        self.stage_t0[spec.key] = now
        self.active = 0.0
        self.last_feed = now
        self.on_begin(spec, now)

    def on_begin(self, spec, now):
        pass

    def end_stage(self, now, timed_out=False):
        spec = self.spec
        self.stage_t1[spec.key] = now
        info = self.stage_notes.setdefault(spec.key, {})
        if spec.key in self.stage_t0:
            info["seconds"] = round(now - self.stage_t0[spec.key], 1)
            info["counted_seconds"] = round(self.active if spec.gate else info["seconds"], 1)
        if timed_out:
            info["skipped"] = f"Did not reach the required condition within {spec.wait_timeout:.0f} s"
            if not spec.optional:
                self.finish("incomplete", info["skipped"])
                self.result = self.safe_analyze()
                return
        self.on_end(spec, now)
        if self.index + 1 < len(self.stages):
            self.enter_stage(now, self.index + 1)
        else:
            self.complete()

    def on_end(self, spec, now):
        pass

    def complete(self):
        self.result = self.safe_analyze()
        self.finish("finished")

    def safe_analyze(self):
        try:
            return self.analyze()
        except (ArithmeticError, KeyError, ValueError, IndexError, TypeError, statistics.StatisticsError) as error:
            return {"verdict_code": "error", "verdict": f"This step's analysis could not be completed ({error}).",
                    "cite": []}

    def request(self, now):
        self.tick(now)
        if self.done or self.state == "question":
            return None
        spec = self.spec
        kind = spec.rates if spec and self.state in ("waiting", "recording") else "watch"
        return self.suite.schedule(kind, now)

    def feed(self, mode, pid, items, now):
        if self.state == "recording":
            spec = self.spec
            ok = True
            if spec.gate:
                ok = bool(getattr(self, spec.gate)())
                dt = min(max(now - self.last_feed, 0), 3)
                if ok:
                    self.active += dt
            if ok:
                bucket = self.data.setdefault(spec.key, {})
                t = self.abs_time(now)
                for key, value in engine_values(items, self.suite.engine).items():
                    if isinstance(value, (int, float, str)):
                        bucket.setdefault(key, []).append((t, value))
        self.last_feed = now
        self.tick(now)

    # --- operator actions
    def start_problem(self):
        verdict = self.check_intro()
        return verdict[1] if verdict else None

    def act(self, action, value, now):
        if self.done:
            return
        if action == "skip":
            spec = self.spec
            if spec and spec.optional and self.state in ("waiting", "recording"):
                self.stage_notes.setdefault(spec.key, {})["skipped"] = "Skipped by operator"
                self.stage_t1[spec.key] = now
                if self.index + 1 < len(self.stages):
                    self.enter_stage(now, self.index + 1)
                else:
                    self.complete()
            else:
                self.finish("skipped", "Skipped by operator")
            return
        if action == "go":
            if self.state == "intro":
                if self.start_problem():
                    return
                self.suite.mark(self, now)
                self.enter_stage(now, 0)
            elif self.state == "recording":
                spec = self.spec
                if spec.button and now - self.stage_t0[spec.key] >= spec.min_seconds:
                    self.end_stage(now)

    def abort(self, status, reason, now):
        if self.done:
            return
        spec = self.spec
        if spec and spec.key in self.stage_t0 and spec.key not in self.stage_t1:
            self.stage_t1[spec.key] = now
        had_data = any(self.data.values())
        self.result = self.safe_analyze() if had_data else {}
        self.finish(status, reason)

    # --- what the UI sees
    def prompt(self):
        spec = self.spec
        if self.state == "intro":
            note = f" {self.notice}" if self.notice else ""
            return self.intro + note
        if self.state == "waiting":
            return spec.wait_prompt or spec.prompt
        if self.state == "recording":
            return spec.prompt
        return self.reason

    def button(self, now):
        spec = self.spec
        if self.state == "intro":
            problem = self.start_problem()
            return {"label": "Start this step", "enabled": not problem, "why": problem or ""}
        if self.state == "recording" and spec.button:
            remaining = spec.min_seconds - (now - self.stage_t0[spec.key])
            return {"label": spec.button, "enabled": remaining <= 0,
                    "why": f"Available in {max(0, round(remaining))} s" if remaining > 0 else ""}
        return None

    def countdown(self, now):
        spec = self.spec
        if self.state == "recording":
            elapsed = now - self.stage_t0[spec.key]
            if spec.seconds is not None:
                counted = self.active if spec.gate else elapsed
                return {"total": spec.seconds, "remaining": round(max(0, spec.seconds - counted), 1),
                        "elapsed": round(elapsed, 1), "counting": True}
            return {"total": spec.max_seconds, "elapsed": round(elapsed, 1), "remaining": None, "counting": True}
        if self.state == "waiting":
            return {"total": spec.wait_timeout, "elapsed": round(now - self.entered, 1), "remaining": None,
                    "counting": False}
        return None

    def view(self, now):
        spec = self.spec
        return {"id": self.id, "num": NUMBER[self.id], "title": self.title, "blurb": self.blurb, "safety": self.safety,
                "state": self.state, "status": self.status, "prompt": self.prompt(), "reason": self.reason,
                "stage": ({"key": spec.key, "label": spec.label, "index": self.index + 1, "of": len(self.stages),
                           "optional": spec.optional} if spec else None),
                "countdown": self.countdown(now), "button": self.button(now),
                "can_skip": self.state in ("intro", "waiting", "recording", "question"),
                "skip_label": ("Skip this part" if spec and spec.optional and self.state in ("waiting", "recording")
                               else "Skip this step"),
                "notice": self.notice, "question": getattr(self, "question", None) if self.state == "question" else None}

    def record_for_result(self):
        return {"id": self.id, "num": NUMBER[self.id], "title": self.title, "status": self.status,
                "reason": self.reason, **self.result, "stages": self.stage_notes}


def trim_stats(step, stage):
    out = {key: stats(numeric(step.points(stage, key)), 1) for key in ("stft", "ltft", "stft_b2", "ltft_b2")}
    return {k: v for k, v in out.items() if v}


# ---------------------------------------------------------------- 1) baseline


class Baseline(Step):
    id = "baseline"
    title = "Baseline: idle, 2500 rpm and cruise"
    blurb = ("Measures the trims and sensor readings at warm idle, at a steady 2500 rpm and (if you are driving) at "
             "a steady cruise. Rich only at idle points at purge, PCV or vapor; rich at every load points at an "
             "injector, a sensor or fuel pressure.")
    intro = ("Parked in Park with the parking brake on and the engine warm and idling. Press Start. The app records "
             "25 seconds at idle, then 25 seconds at 2500 rpm, then (optional) 25 seconds at a steady cruise.")
    needs = (0x06, 0x0C)
    safety = ("Stay clear of belts and the fan. Keep the car in Park with the parking brake on for the idle and "
              "2500 rpm parts. Do the cruise part only with a passenger operating the laptop, or skip it.")

    def build(self):
        return [
            Stage("idle", "Warm idle", "Warm idle in Park. Do not touch the pedal. Recording 25 seconds.", seconds=25,
                  wait_for="warm_idle", wait_prompt="Waiting for a warm, steady idle (engine 70 C or hotter, in Park).",
                  wait_timeout=240),
            Stage("hold2500", "2500 rpm hold",
                  "Hold the pedal steady at about 2500 rpm (2200 to 2800). The timer only counts while the rpm is in range.",
                  seconds=25, gate="in_2500", max_seconds=110, wait_for="in_2500",
                  wait_prompt="Raise the rpm to about 2500 and hold it steady. The timer starts when it is in range.",
                  wait_timeout=90, optional=True),
            Stage("cruise", "Steady cruise",
                  "Hold a steady speed between 40 and 100 km/h (25 to 60 mph) on a flat road. Recording 25 seconds.",
                  seconds=25, gate="cruising", max_seconds=120, wait_for="cruising",
                  wait_prompt=("Only with a passenger operating the laptop: reach a steady 40 to 100 km/h on a flat road. "
                               "Otherwise press Skip this part."),
                  wait_timeout=150, optional=True),
        ]

    def warm_idle(self):
        problem = warm_idle_problem({k: self.latest(k) for k in ("rpm", "coolant", "speed") if self.latest(k) is not None})
        return problem is False

    def in_2500(self):
        rpm = self.latest("rpm")
        return rpm is not None and 2200 <= rpm <= 2800

    def cruising(self):
        speed = self.latest("speed")
        return speed is not None and 40 <= speed <= 100

    def check_intro(self):
        problem = warm_idle_problem({k: self.latest(k) for k in ("rpm", "coolant", "speed") if self.latest(k) is not None})
        if problem is None:
            return ("wait", "Reading engine speed and coolant temperature...")
        return ("wait", problem) if problem else None

    def stage_row(self, stage):
        step = self
        row = trim_stats(step, stage)
        extra = {"map": "map", "maf": "maf", "coolant": "coolant", "oil_temp": "oil_temp", "rail_mpa": "rail",
                 "purge": "purge", "rpm": "rpm", "speed": "speed", "load": "load", "lambda_cmd": "lambda_cmd"}
        for name, key in extra.items():
            real = self.suite.rail_key if key == "rail" else key
            st = stats(numeric(step.points(stage, real)), 2 if key in ("rail", "lambda_cmd") else 1) if real else None
            if st:
                row[name] = st
        lam = self.suite.lambda_key
        if lam:
            st = stats(numeric(step.points(stage, lam)), 3)
            if st:
                row["lambda"] = st
        if "stft" in row and "ltft" in row:
            row["total_trim_pct"] = round(row["stft"]["mean"] + row["ltft"]["mean"], 1)
        pegged = [v for v in numeric(step.points(stage, "stft")) if v <= HEURISTIC["stft_pegged_pct"]]
        n = row.get("stft", {}).get("n", 0)
        if n:
            row["stft_pegged_readings"] = f"{len(pegged)} of {n}"
            row["stft_pegged"] = len(pegged) >= max(3, 0.6*n)
        row["counted_seconds"] = self.stage_notes.get(stage, {}).get("counted_seconds")
        return row

    def analyze(self):
        rows = {}
        for stage in ("idle", "hold2500", "cruise"):
            if self.points(stage, "stft") and not self.stage_notes.get(stage, {}).get("skipped"):
                rows[stage] = self.stage_row(stage)
        cite, code, verdict = [], "no_data", "No trim readings were recorded."
        names = {"idle": "Warm idle", "hold2500": "2500 rpm", "cruise": "Cruise"}
        for stage, row in rows.items():
            parts = []
            for key, label in (("stft", "STFT"), ("ltft", "LTFT")):
                if key in row:
                    parts.append(stat_text(label, row[key], " %"))
            if "total_trim_pct" in row:
                parts.append(f"total {fmt(row['total_trim_pct'])} %")
            if "lambda" in row:
                parts.append(stat_text("measured lambda", row["lambda"], "", 3))
            if "rail_mpa" in row:
                parts.append(stat_text("rail pressure PID", row["rail_mpa"], " MPa", 2))
            cite.append(f"{names[stage]}: " + "; ".join(parts))
        idle = rows.get("idle", {}).get("total_trim_pct")
        loads = [rows[s]["total_trim_pct"] for s in ("hold2500", "cruise") if s in rows and "total_trim_pct" in rows[s]]
        rich = HEURISTIC["rich_total_trim_pct"]
        need = HEURISTIC["idle_vs_load_improvement_pts"]
        if idle is None:
            pass
        elif idle > rich:
            code, verdict = "not_rich", f"Not rich at idle: total trim {fmt(idle)} % (rich is {rich} % or lower)."
        elif not loads:
            code = "idle_rich_load_untested"
            verdict = (f"Rich at idle (total trim {fmt(idle)} %). 2500 rpm and cruise were not recorded, so this "
                       "cannot yet separate vapor/purge from injector/sensor/pressure.")
        else:
            best = max(loads)
            gain = best - idle
            if best > rich and gain >= need:
                code = "idle_only"
                verdict = (f"Rich mostly at idle: total trim {fmt(idle)} % at idle but {fmt(best)} % under load "
                           f"(better by {fmt(gain)} points). That pattern points at purge, PCV or crankcase vapor.")
            elif best <= rich and gain < need:
                code = "all_loads"
                verdict = (f"Rich at every load tested: total trim {fmt(idle)} % at idle and {fmt(best)} % under load "
                           f"(only {fmt(gain)} points better). That points at an injector, a sensor or fuel pressure "
                           "rather than idle-only vapor or purge.")
            else:
                code = "mixed"
                verdict = (f"Rich at idle ({fmt(idle)} %) and improving under load ({fmt(best)} %, {fmt(gain)} points "
                           "better) but still rich. Several causes may overlap.")
        pegged_any = any(r.get("stft_pegged") for r in rows.values())
        notes = []
        if pegged_any:
            notes.append("STFT is sitting on its limit (about -25 %), so the ECU has run out of room and the real "
                         "correction it wants may be larger than the trims show.")
        if "cruise" not in rows:
            notes.append("Cruise was not tested, so a load-dependent cause cannot be fully ruled out.")
        return {"verdict_code": code, "verdict": verdict, "rows": rows, "cite": cite, "notes": notes,
                "pegged": pegged_any, "tested_loads": list(rows),
                "unavailable": self.suite.unavailable_signals(),
                "heuristic": SPEC_NOTE}


# ---------------------------------------------------------------- 2) crankcase and 3) purge pull tests


class PullTest(Step):
    """Before / during / after recording around one physical action; compares STFT before and during."""
    needs = (0x06, 0x0C)
    during_seconds = 15
    after_seconds = 12
    action_button = ""
    during_prompt = ""
    after_prompt = ""
    before_prompt = ""
    result_name = ""

    def build(self):
        return [
            Stage("before", "Before (baseline at idle)", self.before_prompt, min_seconds=10, max_seconds=180,
                  button=self.action_button, rates="pull"),
            Stage("during", "During", self.during_prompt, seconds=self.during_seconds, rates="pull"),
            Stage("after", "After (recovery)", self.after_prompt, seconds=self.after_seconds, rates="pull"),
        ]

    def check_intro(self):
        problem = warm_idle_problem({k: self.latest(k) for k in ("rpm", "coolant", "speed") if self.latest(k) is not None})
        if problem is None:
            return ("wait", "Reading engine speed and coolant temperature...")
        return ("wait", problem) if problem else None

    def window(self):
        before = self.points("before", "stft")
        t1 = self.stage_t1.get("before")
        end = (t1 - self.suite.started) if t1 else (before[-1][0] if before else 0)
        return end

    def analyze(self):
        end_before = self.window()
        base = numeric(self.points("before", "stft"), end_before - 8, end_before)
        during_all = self.points("during", "stft")
        d0 = (self.stage_t0.get("during", 0) - self.suite.started)
        d1 = (self.stage_t1.get("during", self.stage_t0.get("during", 0)) - self.suite.started)
        late = numeric(during_all, d1 - 8, d1)
        after_all = self.points("after", "stft")
        a1 = (self.stage_t1.get("after", self.stage_t0.get("after", 0)) - self.suite.started)
        recov = numeric(after_all, a1 - 6, a1)
        out = {"before_stft": stats(base), "during_stft_late": stats(late), "during_stft_all": stats(numeric(during_all)),
               "after_stft_late": stats(recov), "during_seconds": round(d1-d0, 1),
               "what_was_done": self.result_name}
        lam = self.suite.lambda_key
        lam_before = lam and numeric(self.points("before", lam), end_before - 8, end_before)
        lam_during = lam and numeric(self.points("during", lam), d1 - 8, d1)
        lam_rise = None
        if lam_before and lam_during:
            lam_rise = round(mean(lam_during) - mean(lam_before), 3)
            out["lambda_before"] = stats(lam_before, 3)
            out["lambda_during_late"] = stats(lam_during, 3)
            out["lambda_rise"] = lam_rise
        ltft = numeric(self.points("before", "ltft"), end_before - 8, end_before)
        if ltft:
            out["ltft_before"] = stats(ltft)
        self.extra(out, end_before, d1)
        if not base or not late:
            out.update(verdict_code="no_data", verdict="Not enough trim readings were recorded to compare.",
                       cite=[], rise_pts=None)
            return out
        rise = round(mean(late) - mean(base), 1)
        pegged = mean(base) <= HEURISTIC["stft_pegged_pct"] and mean(late) <= HEURISTIC["stft_pegged_pct"]
        out["rise_pts"] = rise
        out["pegged_throughout"] = pegged
        out["peak_stft_during"] = round(max(numeric(during_all)), 1)
        returned = None
        if recov:
            returned = abs(mean(recov) - mean(base)) <= 3
            out["returned_after_restore"] = returned
        cite = [f"Before ({self.result_name}), last 8 s: " + stat_text("STFT", out["before_stft"], " %"),
                f"During, last 8 s: " + stat_text("STFT", out["during_stft_late"], " %"),
                f"STFT change {fmt(rise)} points (peak during {fmt(out['peak_stft_during'])} %)."]
        if recov:
            cite.append("After restoring, last 6 s: " + stat_text("STFT", out["after_stft_late"], " %"))
        if lam_rise is not None:
            cite.append(f"Measured lambda {fmt(mean(lam_before), 3)} before, {fmt(mean(lam_during), 3)} during "
                        f"(change {fmt(lam_rise, 3)}).")
        out["cite"] = cite
        code, verdict = self.judge(out, rise, pegged, lam_rise)
        out.update(verdict_code=code, verdict=verdict, heuristic=SPEC_NOTE)
        return out

    def extra(self, out, end_before, d1):
        pass

    def judge(self, out, rise, pegged, lam_rise):
        raise NotImplementedError


class Crankcase(PullTest):
    id = "crankcase"
    title = "Crankcase vapor test (oil cap or PCV hose off)"
    blurb = ("Remove the oil filler cap, or pull the PCV hose, for about 15 seconds at idle. If the short-term trim "
             "rises toward 0 by about 5 points or more, fuel vapor from oil dilution is feeding the intake.")
    intro = ("Warm engine idling in Park with the parking brake on. Press Start. The app records the idle, then you "
             "remove the oil filler cap (or pull the PCV hose) and press the button; the app times 15 seconds.")
    safety = ("Hot engine: wear gloves and keep hands, hair and clothing away from the belt and fan. Oil mist and fuel "
              "vapor are flammable: no smoking, no sparks, work outdoors or well ventilated. Never take off the "
              "radiator cap. Keep the cap off for 15 seconds only, then put it back on until it clicks. Pulling the "
              "cap also lets in a little unmetered air, so only a rise of 5 points or more counts as a response.")
    before_prompt = ("Keep idling in Park. The app is recording the baseline (at least 10 seconds). When ready, remove "
                     "the oil filler cap (or pull the PCV hose off), then press the button.")
    action_button = "Cap is off: start the 15 s timer"
    during_prompt = "Cap or hose is OFF. Keep idling for 15 seconds. Do not rev the engine."
    after_prompt = "Time is up. Put the cap back on until it clicks (or reconnect the PCV hose). Recording recovery."
    during_seconds = 15
    result_name = "oil cap or PCV hose on"

    def judge(self, out, rise, pegged, lam_rise):
        need, strong = HEURISTIC["vapor_rise_pts"], HEURISTIC["vapor_strong_pts"]
        lam_need = HEURISTIC["lambda_rise"]
        if rise >= strong:
            return "strong", (f"STFT rose {fmt(rise)} points with the cap off. That is a strong sign that fuel vapor "
                              "from oil dilution is feeding the intake through the crankcase vent.")
        if rise >= need:
            return "positive", (f"STFT rose {fmt(rise)} points (5 or more) with the cap off. Fuel vapor from the "
                                "crankcase is a real part of the rich condition.")
        if pegged and (lam_rise or 0) >= lam_need:
            return "positive_lambda", (f"STFT stayed on its limit, but measured lambda rose {fmt(lam_rise, 3)}, so the "
                                       "mixture did lean out. Crankcase vapor is likely contributing.")
        if pegged:
            return "inconclusive_pegged", ("STFT was already on its limit (about -25 %) and did not move, so a smaller "
                                           "vapor contribution would not show. Inconclusive; repeat after an oil change "
                                           "or when the trims are not pegged.")
        if rise >= 2:
            return "slight", f"STFT rose only {fmt(rise)} points. That is within what the extra unmetered air alone can do."
        return "none", f"STFT changed only {fmt(rise)} points with the cap off. Crankcase vapor is not the main cause."


class Purge(PullTest):
    id = "purge"
    title = "EVAP purge test (valve unplugged or line pinched)"
    blurb = ("Disable the purge valve (unplug its connector or pinch its hose) for about 20 seconds and watch the trims "
             "recover. The app also logs the commanded purge percentage (PID 2E) if the ECU reports it.")
    intro = ("Warm engine idling in Park with the parking brake on. Press Start. Find the EVAP purge valve first (the "
             "app cannot find it for you). You will disconnect it or pinch its hose when prompted.")
    safety = ("Hot engine and moving belts: keep clear. Pinching the purge hose is the gentler method. Unplugging the "
              "connector may set an EVAP or purge-circuit trouble code and turn the MIL on; this app cannot clear codes "
              "(a scan tool or normal drive cycles clear it). Reconnect it when the app tells you to.")
    before_prompt = ("Keep idling in Park. The app is recording the baseline (at least 10 seconds). When ready, unplug "
                     "the purge valve connector or pinch its hose, then press the button.")
    action_button = "Purge valve is off: start the 20 s timer"
    during_prompt = "Purge valve is disabled. Keep idling for 20 seconds. Do not rev the engine."
    after_prompt = "Time is up. Reconnect the valve or release the pinch now. Recording recovery."
    during_seconds = 20
    after_seconds = 12
    result_name = "purge valve connected"

    def build(self):
        stages = super().build()
        stages[0].rates = "purge"
        stages[1].rates = "purge"
        stages[2].rates = "purge"
        return stages

    def extra(self, out, end_before, d1):
        key = "purge"
        before = numeric(self.points("before", key), end_before - 8, end_before)
        during = numeric(self.points("during", key))
        if before or during:
            out["commanded_purge_before_pct"] = stats(before)
            out["commanded_purge_during_pct"] = stats(during)
            out["purge_was_commanded"] = bool(before) and mean(before) > 1

    def judge(self, out, rise, pegged, lam_rise):
        need, strong = HEURISTIC["vapor_rise_pts"], HEURISTIC["vapor_strong_pts"]
        commanded = out.get("purge_was_commanded")
        if commanded is not None:
            out["cite"].append("Commanded purge before the test: "
                               + stat_text("PID 2E", out["commanded_purge_before_pct"], " %"))
        if rise >= need:
            return ("strong" if rise >= strong else "positive",
                    f"STFT rose {fmt(rise)} points with the purge valve disabled. The purge valve is passing vapor "
                    "into the intake and is a real part of the rich condition.")
        if pegged and (lam_rise or 0) >= HEURISTIC["lambda_rise"]:
            return "positive_lambda", (f"STFT stayed on its limit, but measured lambda rose {fmt(lam_rise, 3)} with the "
                                       "valve disabled, so purge is contributing.")
        if commanded is False:
            return "inconclusive_not_commanded", ("The ECU was not commanding purge at that moment (0 %), so disabling the "
                                                  "valve could not change much. This only argues against a valve that "
                                                  "leaks while closed if the trims also did not move; repeat once the ECU "
                                                  "is commanding purge, or test with the valve line pinched.")
        if pegged:
            return "inconclusive_pegged", ("STFT was already on its limit and did not move, so a smaller purge "
                                           "contribution would not show. Inconclusive.")
        if rise >= 2:
            return "slight", f"STFT rose {fmt(rise)} points. Small; purge is not the main cause."
        return "none", f"STFT changed only {fmt(rise)} points with the purge valve disabled. Purge is not the main cause."


# ---------------------------------------------------------------- 4) rail pressure decay


def interpolate(curve, t, gap=4.0):
    before = [(a, b) for a, b in curve if a <= t]
    after = [(a, b) for a, b in curve if a >= t]
    if not before or not after:
        return None
    (t0, v0), (t1, v1) = before[-1], after[0]
    if t1 - t0 > gap*2:
        return None
    return v0 if t1 == t0 else v0 + (v1 - v0) * (t - t0) / (t1 - t0)


def decay_metrics(curve, pre):
    """curve = [(seconds after shutoff, MPa)]; pre = mean reported rail pressure just before shutoff."""
    out = {"pre_shutoff_mpa": round(pre, 2), "points": {}, "readings": len(curve)}
    for t in (5, 10, 20, 30, 45, 60, 90, 120):
        value = interpolate(curve, t)
        if value is not None:
            out["points"][str(t)] = {"mpa": round(value, 2), "lost_pct": round((pre-value)/pre*100, 1)}
    early = [(t, v) for t, v in curve if t <= 10]
    if len(early) >= 4:
        mt, mv = mean([t for t, _ in early]), mean([v for _, v in early])
        denom = sum((t-mt)**2 for t, _ in early)
        if denom:
            out["initial_rate_mpa_per_s"] = round(sum((t-mt)*(v-mv) for t, v in early)/denom, 3)
    if len(curve) >= 4:
        mt, mv = mean([t for t, _ in curve]), mean([v for _, v in curve])
        denom = sum((t-mt)**2 for t, _ in curve)
        if denom:
            out["average_rate_mpa_per_min"] = round(sum((t-mt)*(v-mv) for t, v in curve)/denom*60, 2)
    for t, v in curve:
        if v <= pre/2:
            out["half_pressure_after_s"] = round(t, 1)
            break
    out["last_reading"] = {"after_s": round(curve[-1][0], 1), "mpa": round(curve[-1][1], 2)} if curve else None
    return out


class Decay(Step):
    id = "decay"
    title = "Rail pressure decay after shutoff"
    blurb = ("Records fuel rail pressure (PID 23) at warm idle, then every 0.5 s for up to two minutes after you turn the "
             "engine off with the ignition left ON. A fast fall suggests an injector leaking into a cylinder or a "
             "rail/pump check valve. There is no published general limit, so the app compares against your own repeat run.")
    intro = ("Warm engine idling in Park with the parking brake on. Press Start. When the app says so, turn the engine "
             "OFF and then bring the ignition back to ON (dash lit, engine not running). Do not press the brake or "
             "start the engine again until the app says it is finished.")
    safety = ("Parked, in Park with the parking brake on. Do not start the engine during the recording. The recording "
              "needs the ignition ON (not ACC or OFF) so the ECU keeps answering. If the car stays in ACC the ECU may "
              "not respond and the test will say so.")
    needs = (0x0C,)

    def build(self):
        return [
            Stage("idle", "Idle before shutoff",
                  ("Warm idle. The app is recording rail pressure at idle. When you are ready, turn the engine OFF and "
                   "then switch the ignition back to ON (dash lit, engine off). The app notices the engine stopping by itself."),
                  min_seconds=8, max_seconds=420, button="Engine is off, ignition is ON", auto_end="engine_stopped",
                  rates="decay_idle"),
            Stage("decay", "Decay after shutoff",
                  ("Engine off, ignition ON. Do not touch anything. Sampling rail pressure every 0.5 s for up to two "
                   "minutes."),
                  min_seconds=60, max_seconds=120, button="Stop recording now", auto_end="decay_done", rates="decay"),
        ]

    def check_intro(self):
        if not self.suite.rail_key:
            return ("skip", "The ECU does not advertise a fuel rail pressure PID (23, 59 or 6D), so a decay test cannot run.")
        problem = warm_idle_problem({k: self.latest(k) for k in ("rpm", "coolant", "speed") if self.latest(k) is not None})
        if problem is None:
            return ("wait", "Reading engine speed and coolant temperature...")
        return ("wait", problem) if problem else None

    t_off = None

    def on_begin(self, spec, now):
        if spec.key == "idle":
            self.t_off = None
        elif spec.key == "decay" and self.t_off is None:
            self.t_off = now

    def rpm_points(self):
        return self.points("idle", "rpm") + self.points("decay", "rpm")

    def engine_stopped(self):
        suite = self.suite
        started = self.stage_t0.get("idle")
        ran = suite.last_running_time is not None and started is not None and suite.last_running_time >= started - 1
        if not ran:
            return False
        rpm = self.latest("rpm")
        if (rpm is not None and rpm < 50 and suite.last_reply_time > suite.last_running_time) or \
                suite.clock - suite.last_reply_time >= 3:
            # The shutoff happened somewhere after the last reading that showed the engine running.
            self.t_off = self.t_off or suite.last_running_time
            return True
        return False

    def on_end(self, spec, now):
        if spec.key == "idle" and self.t_off is None:
            self.t_off = self.suite.last_running_time or now
            self.notes_manual = True

    def decay_done(self):
        suite = self.suite
        t0 = self.stage_t0.get("decay")
        if t0 is None or self.t_off is None:
            return False
        rail = self.points("decay", suite.rail_key)
        if not rail or suite.clock - t0 < 55:
            return False
        recent = [v for t, v in rail if t >= rail[-1][0] - 20]
        return len(recent) >= 10 and max(recent) - min(recent) <= 0.03

    def tick(self, now):
        self.suite.clock = now
        super().tick(now)
        if self.state == "recording" and self.spec.key == "decay":
            gap = now - (self.suite.last_reply_time or now)
            self.notice = (f"No reply from the ECU for {gap:.0f} s. Check the ignition is ON (dash lit), not ACC or OFF."
                           if gap >= 20 else "")

    def finish(self, status, reason=""):
        super().finish(status, reason)
        if status == "finished" and not self.notice:
            self.reason = "Finished. You can start the engine again."

    def analyze(self):
        suite = self.suite
        key = suite.rail_key
        origin = suite.started
        pre_points = [(t, v) for t, v in self.points("idle", key) if isinstance(v, (int, float))]
        t_off = (self.t_off - origin) if self.t_off is not None else None
        out = {"rail_pid": suite.rail_pid_text, "t_shutoff_estimated": t_off is not None,
               "link_events": list(suite.link_log), "heuristic": SPEC_NOTE}
        if t_off is None or not pre_points:
            out.update(verdict_code="insufficient", cite=[],
                       verdict="No usable idle reading before shutoff was recorded, so a decay curve cannot be computed.")
            return out
        before = [v for t, v in pre_points if t <= t_off and t >= t_off - 8]
        if not before:
            before = [v for t, v in pre_points if t <= t_off][-5:]
        pre = mean(before) if before else None
        curve_all = sorted((t, v) for t, v in (self.points("idle", key) + self.points("decay", key))
                           if isinstance(v, (int, float)) and t >= t_off)
        curve = [(round(t - t_off, 2), v) for t, v in curve_all]
        if not pre or not curve:
            out.update(verdict_code="insufficient", cite=[],
                       verdict=("The ECU did not return rail pressure readings after shutoff. Check that the ignition "
                                "was ON (not ACC or OFF) and repeat."))
            return out
        metrics = decay_metrics(curve, pre)
        out.update(metrics)
        out["first_reading_after_s"] = round(curve[0][0], 1)
        out["curve"] = thin(curve, 260)
        out["engine_stop_detected"] = not getattr(self, "notes_manual", False)
        cite = [f"Idle just before shutoff: {fmt(pre, 2)} MPa (PID {suite.rail_pid_text}, mean of {len(before)} readings in the last 8 s).",
                f"First reading after shutoff: {fmt(curve[0][1], 2)} MPa at +{fmt(curve[0][0])} s; last: "
                f"{fmt(curve[-1][1], 2)} MPa at +{fmt(curve[-1][0])} s ({len(curve)} readings)."]
        for t in ("10", "30", "60"):
            if t in metrics["points"]:
                point = metrics["points"][t]
                cite.append(f"+{t} s: {fmt(point['mpa'], 2)} MPa ({fmt(point['lost_pct'])} % lost).")
        if "initial_rate_mpa_per_s" in metrics:
            cite.append(f"Initial fall (first 10 s): {fmt(metrics['initial_rate_mpa_per_s'], 3)} MPa/s.")
        if "half_pressure_after_s" in metrics:
            cite.append(f"Pressure fell below half of idle after {fmt(metrics['half_pressure_after_s'])} s.")
        out["cite"] = cite
        p30 = metrics["points"].get("30")
        fast, elevated = HEURISTIC["decay_fast_30s_pct"], HEURISTIC["decay_elevated_30s_pct"]
        half = metrics.get("half_pressure_after_s")
        if p30 is None and half is not None and half <= 30:
            code, verdict = "fast", (f"Rail pressure fell below half of its idle value {fmt(half)} s after shutoff. That is a fast drop.")
        elif p30 is None:
            code, verdict = "insufficient", ("The recording did not reach 30 seconds after shutoff with usable readings, so "
                                             "the drop rate cannot be classified.")
        elif p30["lost_pct"] >= fast:
            code, verdict = "fast", (f"Rail pressure fell {fmt(p30['lost_pct'])} % within 30 s of shutoff "
                                     f"({fmt(pre, 2)} to {fmt(p30['mpa'], 2)} MPa). That is a fast drop: consistent with an "
                                     "injector leaking into a cylinder, or a rail or pump check valve not holding.")
        elif p30["lost_pct"] >= elevated:
            code, verdict = "elevated", (f"Rail pressure fell {fmt(p30['lost_pct'])} % within 30 s of shutoff. Faster than "
                                         "ideal; repeat the test to see if it is consistent before drawing a conclusion.")
        else:
            code, verdict = "holds", (f"Rail pressure held: only {fmt(p30['lost_pct'])} % lost within 30 s of shutoff. "
                                      "That argues against a leaking injector or failed check valve.")
        out.update(verdict_code=code, verdict=verdict)
        out["lost_by_time_pct"] = {t: p["lost_pct"] for t, p in metrics["points"].items()}
        history = suite.history
        compared = False
        if history:
            last = history[0]
            before = last.get("lost_by_time_pct") or ({"30": last["lost_30s_pct"]} if last.get("lost_30s_pct") is not None else {})
            common = [t for t in out["lost_by_time_pct"] if t in before]
            if common:
                t = max(common, key=int)
                now_lost, then_lost = out["lost_by_time_pct"][t], before[t]
                delta = abs(now_lost - then_lost)
                compare = {"compared_at_s": int(t), "previous_lost_pct": then_lost, "this_lost_pct": now_lost,
                           "previous_time": last.get("time"), "previous_session": last.get("session"),
                           "difference_pts": round(delta, 1),
                           "repeatable": delta <= HEURISTIC["decay_repeat_tolerance_pts"]}
                out["compare_previous_run"] = compare
                out["cite"].append(f"Previous run: {fmt(then_lost)} % lost at {t} s; this run {fmt(now_lost)} % "
                                   f"({'consistent' if compare['repeatable'] else 'different'}; within "
                                   f"{HEURISTIC['decay_repeat_tolerance_pts']} points counts as consistent).")
                compared = True
        if not compared:
            out["compare_previous_run"] = None
            out["notes"] = ["No earlier decay run to compare. Run it a second time (the pressure should fall the same way)."]
        out["lost_30s_pct"] = p30["lost_pct"] if p30 else None
        return out

    def prompt(self):
        base = super().prompt()
        if self.state == "recording" and self.spec.key == "decay" and self.notice:
            return f"{base} {self.notice}"
        return base


# ---------------------------------------------------------------- 5) cold start


class ColdStart(Step):
    id = "coldstart"
    title = "Cold-start richness"
    blurb = ("Marks a cold start and compares the trims over the warm-up. Rich right at the start that eases as it warms "
             "suggests fuel left in the cylinders; trims that turn rich as the oil warms suggest vapor from the oil.")
    intro = ("Start with the car cold (it has sat for hours), ignition ON, engine OFF. Press Start, then start the engine and "
             "let it idle without touching the pedal until the coolant reaches 80 C.")
    safety = ("Parked in Park with the parking brake on, in a ventilated area. Do not rev the cold engine.")
    needs = (0x05, 0x0C)

    def build(self):
        return [
            Stage("pre", "Waiting for the engine start",
                  "Ignition ON, engine OFF. Start the engine now and let it idle. The app marks the cold start by itself.",
                  auto_end="engine_started", max_seconds=300, rates="cold"),
            Stage("warm", "Warm-up",
                  "Engine running. Let it idle until the coolant reaches 80 C. Do not touch the pedal.",
                  min_seconds=120, max_seconds=780, button="Finish early", auto_end="warm_reached", rates="cold"),
        ]

    def check_intro(self):
        coolant = self.latest("coolant")
        if coolant is None:
            return ("wait", "Reading coolant temperature...")
        if coolant > HEURISTIC["cold_coolant_c"]:
            return ("skip", f"The engine is not cold (coolant {fmt(coolant, 0)} C; this step needs {HEURISTIC['cold_coolant_c']} C "
                            "or less). Run it after the car has sat for several hours.")
        rpm = self.latest("rpm")
        if rpm is not None and rpm > 400:
            return ("skip", "The engine is already running. This step must start with the ignition ON and the engine OFF.")
        return None

    def engine_started(self):
        rpm = self.latest("rpm")
        return rpm is not None and rpm >= 400

    def warm_reached(self):
        coolant = self.latest("coolant")
        return coolant is not None and coolant >= 80

    def on_end(self, spec, now):
        if spec.key == "pre" and self.engine_started():
            self.t_start = now
            self.suite.queue_event("note", {"label": "Cold start", "text": (
                f"Engine start detected during the rich-trim cold-start test. Coolant {fmt(self.latest('coolant'), 0)} C.")})

    def analyze(self):
        suite = self.suite
        origin = suite.started
        t_start = getattr(self, "t_start", None)
        if t_start is None:
            return {"verdict_code": "insufficient", "cite": [],
                    "verdict": "The engine start was not seen, so the warm-up cannot be compared."}
        ts = t_start - origin
        warm = {k: [(t - ts, v) for t, v in self.points("warm", k)] for k in self.data.get("warm", {})}
        closed_at = None
        for t, v in warm.get("fuel_status", []):
            if isinstance(v, str) and v.startswith("Closed loop"):
                closed_at = t
                break

        def window(a, b, key):
            return [v for t, v in warm.get(key, []) if a <= t <= b and isinstance(v, (int, float))]

        coolant = [(t, v) for t, v in warm.get("coolant", []) if isinstance(v, (int, float))]
        end_t = coolant[-1][0] if coolant else 0
        early_a = (closed_at if closed_at is not None else 30)
        windows = {"early": (early_a, early_a + 60)}
        mid = [t for t, v in coolant if 55 <= v <= 72]
        if mid:
            windows["mid"] = (mid[0], mid[-1])
        hot = [t for t, v in coolant if v >= 76]
        if hot:
            windows["warm"] = (max(hot[0], end_t - 90), end_t)
        elif end_t > 120:
            windows["late"] = (end_t - 90, end_t)
        rows = {}
        for name, (a, b) in windows.items():
            stft, ltft = window(a, b, "stft"), window(a, b, "ltft")
            row = {"from_s": round(a, 1), "to_s": round(b, 1), "stft": stats(stft), "ltft": stats(ltft),
                   "coolant": stats(window(a, b, "coolant"), 0)}
            if suite.lambda_key:
                row["lambda"] = stats(window(a, b, suite.lambda_key), 3)
            if stft and ltft:
                row["total_trim_pct"] = round(mean(stft) + mean(ltft), 1)
            elif stft:
                row["total_trim_pct"] = round(mean(stft), 1)
            rows[name] = row
        out = {"windows": rows, "coolant_at_start_c": coolant[0][1] if coolant else None,
               "closed_loop_after_s": round(closed_at, 1) if closed_at is not None else None,
               "coolant_end_c": coolant[-1][1] if coolant else None, "warmup_seconds": round(end_t, 1),
               "oil_temp_start_c": (numeric(warm.get("oil_temp", []))[:1] or [None])[0], "heuristic": SPEC_NOTE}
        series = []
        for t, v in warm.get("stft", []):
            series.append((t, v))
        out["stft_series"] = thin(series, 200)
        out["coolant_series"] = thin(coolant, 200)
        cite = []
        for name, row in rows.items():
            if row.get("stft"):
                cite.append(f"{name.title()} window (+{fmt(row['from_s'], 0)} to +{fmt(row['to_s'], 0)} s after start, coolant "
                            f"about {fmt(row['coolant']['mean'], 0) if row.get('coolant') else 'n/a'} C): "
                            + stat_text("STFT", row["stft"], " %") + (f"; LTFT {fmt(row['ltft']['mean'])} %" if row.get("ltft") else "")
                            + (f"; total {fmt(row['total_trim_pct'])} %" if "total_trim_pct" in row else ""))
        out["cite"] = cite
        rich = HEURISTIC["rich_total_trim_pct"]
        early = rows.get("early", {}).get("total_trim_pct")
        later = [rows[n]["total_trim_pct"] for n in ("warm", "late") if n in rows and "total_trim_pct" in rows[n]]
        later = later[0] if later else None
        if early is None or later is None:
            out.update(verdict_code="insufficient",
                       verdict="The recording did not cover both the first minute after closed loop and a warm window, so the "
                               "warm-up pattern cannot be classified.")
        elif early <= rich and later >= early + 8:
            out.update(verdict_code="rich_early_recovers",
                       verdict=(f"Rich right after the cold start (total {fmt(early)} %) and easing as it warmed ({fmt(later)} %). "
                                "Fuel left in the cylinders or cold-start enrichment is more likely than oil vapor."))
        elif early > rich and later <= rich:
            out.update(verdict_code="normal_early_rich_warm",
                       verdict=(f"Trims were near normal right after the cold start (total {fmt(early)} %) and turned rich as the "
                                f"engine warmed ({fmt(later)} %). That fits fuel vapor boiling out of warming oil, and also a "
                                "purge valve that only opens when warm."))
        elif early <= rich and later <= rich:
            out.update(verdict_code="rich_throughout",
                       verdict=(f"Rich through the whole warm-up (total {fmt(early)} % early, {fmt(later)} % warm). The cause is not "
                                "tied to engine temperature, which fits an injector, sensor or pressure problem."))
        else:
            out.update(verdict_code="normal", verdict=f"Trims stayed near normal during the warm-up (total {fmt(early)} % early, {fmt(later)} % warm).")
        return out


# ---------------------------------------------------------------- 6) misfire per cylinder


class Misfire(Step):
    id = "misfire"
    title = "Misfire counts per cylinder (Mode 06)"
    blurb = ("Reads the ECU's per-cylinder misfire counters (Mode 06, MIDs A1 to AD) for about 40 seconds at idle. "
             "One cylinder standing out is the pattern of a leaking or stuck injector or a bad plug/coil on that cylinder.")
    intro = "Engine idling in Park. Press Start. The app reads the misfire counters for about 40 seconds. Do not touch the pedal."
    safety = "Parked in Park with the parking brake on."
    needs = (0x0C,)
    inner = None

    def build(self):
        return [Stage("watch", "Reading misfire counters",
                      "Idling. Reading the ECU's Mode 06 misfire counters. Do not touch the pedal.",
                      auto_end="inner_done", max_seconds=150, rates="mode06")]

    def check_intro(self):
        rpm = self.latest("rpm")
        if rpm is None:
            return ("wait", "Reading engine speed...")
        if rpm < 400:
            return ("wait", "The engine is not running. Start it and let it idle.")
        return None

    def on_begin(self, spec, now):
        self.inner = MisfireWatch(self.suite.advertised, self.suite.engine, now)
        self.inner.duration = 40

    def inner_done(self):
        return bool(self.inner and self.inner.done)

    def complete(self):
        if self.inner and self.inner.status == "blocked":
            self.stage_notes["watch"] = {"skipped": self.inner.reason}
            self.finish("skipped", self.inner.reason)
            return
        super().complete()

    def request(self, now):
        if self.state == "recording" and self.inner:
            self.tick(now)
            if self.done or self.inner.done:
                return None
            return self.inner.next_request(now)
        return super().request(now)

    def feed(self, mode, pid, items, now):
        if self.state == "recording" and self.inner:
            self.inner.feed(mode, pid, items, now)
        self.last_feed = now
        self.tick(now)

    def analyze(self):
        inner = self.inner
        if not inner:
            return {"verdict_code": "insufficient", "verdict": "No misfire counters were read.", "cite": []}
        summary = inner.summary()
        cyl = {c: v for c, v in summary.get("cylinders", {}).items() if c != "all"}
        cite = []
        for c, v in summary.get("cylinders", {}).items():
            name = "All cylinders (A1)" if c == "all" else f"Cylinder {c}"
            cite.append(f"{name}: current cycle {v['current_cycle_first']} to {v['current_cycle_last']} "
                        f"(rise {v['rise_during_watch']}), 10-cycle average {v['ten_cycle_average_last']}, "
                        f"ECU limit {v['ecu_limit']}, {v['reads']} reads.")
        counts = {c: (v["current_cycle_last"] or 0, v["ten_cycle_average_last"] or 0, v["rise_during_watch"] or 0)
                  for c, v in cyl.items()}
        code, verdict, which = "none", "No cylinder reported misfire counts during the watch.", None
        if not cyl:
            code, verdict = "insufficient", "The ECU did not report per-cylinder misfire counts."
        else:
            hot = {c: max(cur, avg) for c, (cur, avg, rise) in counts.items() if max(cur, avg, rise) > 0}
            if len(hot) == 1:
                which = next(iter(hot))
                code = "one_cylinder"
                verdict = f"Only cylinder {which} reported misfires (count {hot[which]}). A single cylinder is the pattern of an injector, plug or coil on that cylinder."
            elif hot:
                top = max(hot, key=hot.get)
                others = sorted(v for c, v in hot.items() if c != top)
                if hot[top] >= 3 * max(others) and hot[top] >= 3:
                    which, code = top, "one_dominant"
                    verdict = (f"Cylinder {top} stands out (count {hot[top]} against {others}). A leaking or stuck injector, or a "
                               "plug or coil, on that cylinder is more likely than a general fuel-supply problem.")
                elif len(hot) == 2:
                    which, code = " and ".join(sorted(hot)), "pair"
                    verdict = (f"Cylinders {which} reported misfires ({', '.join(f'{c}: {v}' for c, v in sorted(hot.items()))}). "
                               "Two named cylinders point at something local to those cylinders (injectors, plugs or coils, "
                               "or valve train) more than at a general fuel-supply problem.")
                else:
                    code = "several"
                    verdict = f"Several cylinders reported misfires ({', '.join(f'{c}: {v}' for c, v in sorted(hot.items()))}). That fits a general cause more than one bad cylinder."
            else:
                verdict = "No cylinder reported misfire counts (all zero). Some ECUs update these counters only at the end of a drive cycle, so zero is not proof there were none."
        return {"verdict_code": code, "verdict": verdict, "cite": cite, "cylinder_flagged": which,
                "cylinders": summary.get("cylinders"), "rpm": summary.get("rpm"), "observation": summary.get("observation")}


# ---------------------------------------------------------------- 7) oil check


class OilCheck(Step):
    id = "oil"
    title = "Oil check: level and gas smell"
    blurb = "You check the dipstick: is the oil above the FULL mark, and does it smell like gasoline? Your answers are saved as symptoms."
    intro = ("Best with the engine off for 10 minutes or more, on level ground. Pull the dipstick, wipe it, push it fully in, "
             "pull it again. Is the oil above the FULL mark? Does it smell like gasoline?")
    safety = "Hot engine and exhaust: keep clear. Wipe the dipstick with a rag, not bare fingers."
    live_data = False
    question = {"fields": [
        {"key": "level", "label": "Is the oil level above the FULL mark?",
         "options": [["above_full", "Yes, above FULL"], ["not_above", "No, at or below FULL"], ["not_checked", "Not checked"]]},
        {"key": "smell", "label": "Does the oil smell like gasoline?",
         "options": [["yes", "Yes"], ["no", "No"], ["unsure", "Not sure"]]}]}

    def build(self):
        return [Stage("ask", "Dipstick", self.intro)]

    def act(self, action, value, now):
        if self.done:
            return
        if action == "go" and self.state == "intro":
            self.suite.mark(self, now)
            self.state, self.status, self.index = "question", "running", 0
        elif action == "answer" and self.state == "question":
            level, smell = (value or {}).get("level"), (value or {}).get("smell")
            if level in ("above_full", "not_above", "not_checked") and smell in ("yes", "no", "unsure"):
                self.answers = {"level": level, "smell": smell}
                self.complete()
        else:
            super().act(action, value, now)

    def prompt(self):
        return self.intro if self.state in ("intro", "question") else self.reason

    def analyze(self):
        a = getattr(self, "answers", {})
        level, smell = a.get("level"), a.get("smell")
        words = {"above_full": "above the FULL mark", "not_above": "at or below FULL", "not_checked": "not checked"}
        smell_words = {"yes": "smells like gasoline", "no": "does not smell like gasoline", "unsure": "smell not sure"}
        cite = [f"Dipstick: oil {words.get(level, 'unknown')}; {smell_words.get(smell, 'unknown')}."]
        if level == "above_full" and smell == "yes":
            code, verdict = "dilution_likely", "Oil above FULL and a gasoline smell: fuel in the oil (dilution) is very likely. Change the oil soon."
        elif level == "above_full" or smell == "yes":
            code, verdict = "dilution_possible", ("Either the oil is above FULL or it smells of gasoline: fuel dilution is possible. "
                                                  "A lab oil analysis (viscosity and fuel percentage) would confirm it.")
        elif level == "not_above" and smell == "no":
            code, verdict = "no_dilution_signs", "Oil level is not high and there is no gas smell: no sign of fuel dilution by this check."
        else:
            code, verdict = "unclear", "The oil check was not conclusive (level not checked or smell not sure)."
        return {"verdict_code": code, "verdict": verdict, "answers": a, "cite": cite,
                "stored_as_symptom": True}


# ---------------------------------------------------------------- 8) MAP steadiness (fast MAP-only polling)


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def rate_hz(times):
    """Achieved reply rate from a list of reply times. None until there are enough replies."""
    if len(times) < 3 or times[-1] <= times[0]:
        return None
    return round((len(times) - 1) / (times[-1] - times[0]), 1)


def rolling_swing(points, window=2.0):
    """Peak-to-peak MAP inside each sliding window (needs 3+ readings in the window)."""
    swings, start = [], 0
    for i, (t, _) in enumerate(points):
        while points[start][0] < t - window:
            start += 1
        chunk = [v for _, v in points[start:i + 1]]
        if len(chunk) >= 3:
            swings.append(max(chunk) - min(chunk))
    return swings


def map_stage_stats(points):
    """Statistics of one MAP series [(t, kpa)]. Spread is also computed over sliding 2-second windows."""
    values = [v for _, v in points]
    if len(values) < 3:
        return None
    st = stats(values, 1)
    swings = rolling_swing(points)
    return {"n": len(values), "mean": st["mean"], "min": st["min"], "max": st["max"],
            "peak_to_peak": round(max(values) - min(values), 1), "stdev": st.get("stdev", 0.0),
            "swing_median": round(statistics.median(swings), 1) if swings else None,
            "swing_p90": round(percentile(swings, 0.9), 1) if swings else None,
            "swing_max": round(max(swings), 1) if swings else None,
            "hz": rate_hz([t for t, _ in points])}


class MapSteadiness(Step):
    id = "map"
    title = "MAP steadiness (fast MAP-only polling)"
    blurb = ("Reads only the manifold pressure (MAP, PID 0B) as fast as the adapter allows and shows how steady it is "
             "at idle, 2500 rpm and under load, next to baro, rpm and misfire counts. It can show gross unsteadiness "
             "only; it cannot resolve individual valve events and cannot prove a cam lobe problem.")
    intro = ("Warm engine idling in Park with the parking brake on. Press Start. The app first tests how fast the "
             "adapter can read MAP (9 seconds), then records 25 seconds at idle, 20 seconds at about 2500 rpm, and "
             "(optional, only if the check-engine light is NOT flashing) 20 seconds under light load.")
    needs = (0x0B, 0x0C)
    safety = ("Parked in Park with the parking brake on for the idle and 2500 rpm parts. If the check-engine light is "
              "FLASHING the engine is misfiring hard: skip the load part, and do not drive under load because it can "
              "destroy the catalytic converter. Stay clear of belts and the fan.")
    HONESTY = ("OBD reports MAP in kPa only, a few to roughly 20 readings a second at best. A valve event repeats "
               "dozens of times a second at idle, so this cannot resolve individual valve events, and there is no "
               "sensor voltage in OBD. A fluctuation test in volts (such as 'more than 0.4 V') needs an oscilloscope "
               "or a back-probed MAP signal wire. This view can only show gross unsteadiness, such as MAP swinging "
               "several kPa in rhythm with misfires, and that is suggestive, never proof of a cam lobe problem.")
    count, at2 = None, False

    def __init__(self, suite, now):
        self.probe_times = {0: [], 1: [], 2: []}
        self.phase = -1
        self.count_ok = None
        self.at2_ok = None
        self.chosen = "plain"
        self.probe_hz = {}
        self.inner = None
        self.mids_cycle = 0
        self.mf_next = 0.0
        self.mf_last = {}
        self.mf_events = []
        self.mf_seen = False
        super().__init__(suite, now)

    def build(self):
        return [
            Stage("probe", "Finding the fastest MAP polling mode",
                  "Idle in Park and do not touch the pedal. Testing how fast the adapter can read MAP (three 3-second trials).",
                  seconds=9, rates="mapfast", wait_for="running_ok", wait_prompt="Waiting for the engine to be running.",
                  wait_timeout=120),
            Stage("idle", "Warm idle",
                  "Warm idle in Park. Do not touch the pedal. Recording 25 seconds of fast MAP.", seconds=25,
                  rates="mapfast", wait_for="warm_idle", wait_timeout=240,
                  wait_prompt="Waiting for a warm, steady idle (engine 70 C or hotter, in Park)."),
            Stage("hold2500", "2500 rpm hold",
                  "Hold the pedal steady at about 2500 rpm (2200 to 2800). The timer only counts while the rpm is in range.",
                  seconds=20, gate="in_2500", max_seconds=90, rates="mapfast", wait_for="in_2500", wait_timeout=90,
                  wait_prompt="Raise the rpm to about 2500 and hold it steady. The timer starts when it is in range.",
                  optional=True),
            Stage("load", "Under load",
                  ("Hold steady light load: MAP above 55 kPa at 1200 rpm or more. If the check-engine light starts "
                   "flashing, release the pedal and press Skip this part."),
                  seconds=20, gate="loaded", max_seconds=90, rates="mapfast", wait_for="loaded", wait_timeout=120,
                  wait_prompt=("Only if the check-engine light is NOT flashing and a passenger operates the laptop: "
                               "hold light load (MAP above 55 kPa, 1200 rpm or more). Otherwise press Skip this part. "
                               "A flashing light means do not drive under load."),
                  optional=True),
        ]

    # --- gates
    def running_ok(self):
        rpm = self.latest("rpm")
        return rpm is not None and rpm >= 400

    warm_idle = Baseline.warm_idle
    in_2500 = Baseline.in_2500

    def loaded(self):
        kpa, rpm = self.latest("map"), self.latest("rpm")
        return kpa is not None and rpm is not None and kpa >= HEURISTIC["map_loaded_kpa"] and rpm >= 1200

    def check_intro(self):
        rpm = self.latest("rpm")
        if rpm is None:
            return ("wait", "Reading engine speed...")
        if rpm < 400:
            return ("wait", "The engine is not running. Start it and let it idle.")
        return None

    # --- fast polling
    def request(self, now):
        self.tick(now)
        if self.done or self.state == "question":
            return None
        spec = self.spec
        if self.state == "recording" and spec.key == "probe":
            phase = min(2, int((now - self.stage_t0["probe"]) / (spec.seconds / 3)))
            if phase != self.phase:
                self.phase = phase
                if phase == 1:
                    self.count = 1
                elif phase == 2:
                    self.count_ok = rate_hz(self.probe_times[1]) is not None
                    self.count = 1 if self.count_ok else None
                    if "ATAT2" in ADAPTER_SETTINGS:
                        self.suite.adapter_queue.append(("adapter", "ATAT2"))
            return self.map_request(now)
        if self.state in ("recording", "waiting") and spec.key != "probe":
            overlay = self.misfire_request(now)
            if overlay:
                return overlay
            return self.map_request(now)
        return self.suite.schedule("watch", now)

    def map_request(self, now):
        request = self.suite.schedule("mapfast", now)
        if request == (1, 0x0B) and self.count:
            return (1, 0x0B, self.count)
        return request

    def misfire_request(self, now):
        """Mode 06 counters are read only now and then, so they do not slow the MAP polling."""
        if 0x0C not in self.suite.advertised or self.mf_seen is None:
            return None
        inner = self.inner
        if inner is None:
            inner = self.inner = MisfireWatch(self.suite.advertised, self.suite.engine, now)
        if inner.done:
            self.mf_seen = None
            return None
        if inner.mids is None:
            return inner.next_request(now)
        if now < self.mf_next or not inner.mids:
            return None
        mid = inner.mids[self.mids_cycle % len(inner.mids)]
        self.mids_cycle += 1
        self.mf_next = now + 1.5
        return (6, mid)

    def feed(self, mode, pid, items, now):
        spec = self.spec
        if mode == 6 and self.inner is not None:
            self.inner.feed(mode, pid, items, now)
            for kind, _, ecu, value in items:
                if kind == "mode06" and ecu == self.suite.engine and "cylinder" in value and value.get("tid") == "0C" \
                        and isinstance(value.get("value"), (int, float)):
                    cyl, count = value["cylinder"], value["value"]
                    last = self.mf_last.get(cyl)
                    self.mf_last[cyl] = count
                    self.mf_seen = True if self.mf_seen is not None else None
                    if last is not None and count > last and self.state == "recording" and spec and spec.key != "probe":
                        self.mf_events.append({"t": self.abs_time(now), "cylinder": cyl, "count": count,
                                               "rise": count - last, "stage": spec.key})
                        self.suite.mf_marks.append((now, cyl, count - last))
            self.tick(now)
            return
        if mode == "adapter":
            for kind, key, _, value in items:
                if kind == "adapter_ack" and key == "ATAT2":
                    self.at2_ok = bool(value)
                    self.suite.adapter_at2 = bool(value)
            self.last_feed = now
            return
        if self.state == "recording" and spec and spec.key == "probe" and mode == 1 and pid == 0x0B:
            if any(kind == "sample" and key == "map" for kind, key, ecu, _ in items):
                self.probe_times[max(self.phase, 0)].append(now)
        super().feed(mode, pid, items, now)

    def on_end(self, spec, now):
        if spec.key != "probe":
            return
        hz = {name: rate_hz(self.probe_times[i]) for i, name in enumerate(("plain", "count", "count_at2"))}
        self.probe_hz = hz
        self.count_ok = hz["count"] is not None
        best, best_hz = "plain", hz["plain"] or 0
        for name in ("count", "count_at2"):
            if hz[name] is not None and hz[name] > best_hz * 1.05:
                best, best_hz = name, hz[name]
        self.chosen = best
        self.count = 1 if best in ("count", "count_at2") else None
        if best != "count_at2" and self.suite.adapter_at2:
            self.suite.adapter_queue.append(("adapter", "ATAT1"))
            self.suite.adapter_at2 = False

    def complete(self):
        super().complete()
        if self.suite.adapter_at2:
            self.suite.adapter_queue.append(("adapter", "ATAT1"))
            self.suite.adapter_at2 = False

    def finish(self, status, reason=""):
        if self.state != "done" and self.suite.adapter_at2:
            self.suite.adapter_queue.append(("adapter", "ATAT1"))
            self.suite.adapter_at2 = False
        super().finish(status, reason)

    def abort(self, status, reason, now):
        super().abort(status, reason, now)

    # --- analysis
    def stage_summary(self, stage):
        points = [(t, v) for t, v in self.points(stage, "map") if isinstance(v, (int, float))]
        st = map_stage_stats(points)
        if not st:
            return None
        rpm = stats(numeric(self.points(stage, "rpm")), 0)
        baro = numeric(self.points(stage, "barometer")) or ([self.latest("barometer")] if self.latest("barometer") else [])
        baro_kpa = round(statistics.fmean(baro), 1) if baro else None
        rises = [e for e in self.mf_events if e["stage"] == stage]
        row = {"map": st, "points": thin(points, 240), "rpm": rpm, "baro_kpa": baro_kpa,
               "vs_baro_kpa": round(st["mean"] - baro_kpa, 1) if baro_kpa is not None else None,
               "misfire_rises": rises}
        rpm_series = [(t, v) for t, v in self.points(stage, "rpm") if isinstance(v, (int, float))]
        row["rpm_points"] = thin(rpm_series, 120)
        if rpm and rpm["mean"] > 0:
            row["valve_events_per_s"] = round(rpm["mean"] / 60 * 2, 1)   # 4-cylinder, 4-stroke: 2 intake events per turn
        return row

    def analyze(self):
        rows = {key: self.stage_summary(key) for key in ("idle", "hold2500", "load")}
        rows = {k: v for k, v in rows.items() if v}
        names = {"idle": "idle", "hold2500": "2500 rpm", "load": "under load"}
        probe = {"plain_hz": self.probe_hz.get("plain"), "count_hz": self.probe_hz.get("count"),
                 "count_at2_hz": self.probe_hz.get("count_at2"), "chosen": self.chosen,
                 "count_suffix_worked": bool(self.count_ok), "at2_acknowledged": self.at2_ok}
        modes = {"plain": "plain requests", "count": "requests with the single-reply count suffix",
                 "count_at2": "single-reply count suffix plus aggressive adaptive timing (ATAT2)"}
        achieved = max((r["map"]["hz"] or 0 for r in rows.values()), default=0) or None
        cite = []
        if self.probe_hz:
            parts = [f"{modes[k]} {v} Hz" for k, v in self.probe_hz.items() if v]
            cite.append("Polling trial (MAP only): " + "; ".join(parts) + f". Used: {modes[self.chosen]}.")
        for key, row in rows.items():
            st = row["map"]
            line = (f"MAP at {names[key]}: mean {fmt(st['mean'])} kPa (min {fmt(st['min'])}, max {fmt(st['max'])}, "
                    f"swing {fmt(st['peak_to_peak'])} kPa, std-dev {fmt(st['stdev'])}), 2-second swing median "
                    f"{fmt(st['swing_median'])} / 90th percentile {fmt(st['swing_p90'])} kPa, "
                    f"{st['n']} readings at {fmt(st['hz'])} Hz")
            if row["baro_kpa"] is not None:
                vac = row["vs_baro_kpa"]
                line += f"; baro {fmt(row['baro_kpa'])} kPa, MAP minus baro {vac:+.1f} kPa ({'vacuum' if vac < 0 else 'boost'})"
            if row["rpm"]:
                line += f"; rpm mean {fmt(row['rpm']['mean'], 0)} (swing {fmt(row['rpm']['max'] - row['rpm']['min'], 0)})"
            line += "."
            cite.append(line)
        if self.mf_seen:
            cite.append("Misfire-count rises seen during the recording: " + (
                ", ".join(f"cylinder {e['cylinder']} +{e['rise']} at {e['t']} s ({names.get(e['stage'], e['stage'])})"
                          for e in self.mf_events[:12]) or "none (counters did not move)") + ".")
        else:
            cite.append("Misfire-count overlay: not available (the ECU did not report Mode 06 misfire counters).")
        idle = rows.get("idle")
        steady, unsteady = HEURISTIC["map_steady_kpa"], HEURISTIC["map_unsteady_kpa"]
        idle_mf = bool(idle and idle["misfire_rises"])
        if not idle or idle["map"]["n"] < 20 or (idle["map"]["hz"] or 0) < 2:
            code = "insufficient"
            verdict = ("Not enough MAP readings at idle to judge steadiness (fewer than 20 readings or under 2 per second). "
                       "Run the step again with the engine at a warm steady idle.")
        else:
            swing = idle["map"]["swing_p90"] if idle["map"]["swing_p90"] is not None else idle["map"]["peak_to_peak"]
            hz = idle["map"]["hz"]
            events = idle.get("valve_events_per_s")
            if swing >= unsteady or idle["map"]["stdev"] >= 1.5:
                code = "unsteady_with_misfire" if idle_mf else "unsteady"
                verdict = (f"Idle MAP is unsteady: it swung {fmt(swing)} kPa inside 2-second windows "
                           f"(this app's heuristic for 'unsteady' is {fmt(unsteady)} kPa or more, not a manufacturer spec).")
                if idle_mf:
                    verdict += (" Misfire counters also rose while it was recording, so the MAP swings and the misfires "
                                "happened in the same recording. That is suggestive of misfire-driven or valve-train-related pulsing, not proof "
                                "of a cam lobe problem.")
                else:
                    verdict += (" No misfire counter moved during the recording (some ECUs only update them at the end of a "
                                "drive cycle), so this is not tied to a particular cylinder. A vacuum leak, a rough idle from "
                                "any cause or a misfire can all do this.")
            elif swing <= steady:
                code = "steady_with_misfire" if idle_mf else "steady"
                verdict = (f"Idle MAP is steady: its 2-second swing was {fmt(swing)} kPa (this app's heuristic for "
                           f"'steady' is {fmt(steady)} kPa or less).")
                if idle_mf:
                    verdict += (" Misfire counts still rose, so the misfires are not producing big MAP pulses at this "
                                "sampling rate. That does not clear the valve train.")
                else:
                    verdict += (" With the trims rich this points away from a gross vacuum leak or severe intake pulsation, "
                                "but it does not clear the valve train.")
            else:
                code = "mild_with_misfire" if idle_mf else "mild"
                verdict = (f"Idle MAP shows a modest swing of {fmt(swing)} kPa in 2 seconds, between this app's 'steady' "
                           f"({fmt(steady)}) and 'unsteady' ({fmt(unsteady)}) limits. Not conclusive.")
            speed = f" Readings arrived at {fmt(hz)} Hz" + (f" while the engine saw about {fmt(events, 0)} intake events a second" if events else "")
            verdict += speed + ". " + self.HONESTY
            if self.suite.latest.get("fuel_status") is not None:
                pass
        load = rows.get("load")
        if load and idle:
            d = load["map"]["swing_p90"] if load["map"]["swing_p90"] is not None else load["map"]["peak_to_peak"]
            if d is not None and idle["map"]["swing_p90"] is not None and d >= max(unsteady, 2 * (idle["map"]["swing_p90"] or 0) + 1):
                cite.append(f"MAP is much less steady under load (swing {fmt(d)} kPa) than at idle "
                            f"({fmt(idle['map']['swing_p90'])} kPa).")
        return {"verdict_code": code, "verdict": verdict, "cite": cite, "rows": rows, "probe": probe,
                "achieved_hz": achieved, "misfire_overlay": bool(self.mf_seen), "misfire_events": self.mf_events[:40],
                "honesty": self.HONESTY, "idle_map_kpa": idle["map"]["mean"] if idle else None,
                "idle_swing_kpa": (idle["map"]["swing_p90"] if idle else None)}


STEPS = {cls.id: cls for cls in (Baseline, Crankcase, Purge, Decay, ColdStart, Misfire, OilCheck, MapSteadiness)}


def catalog():
    steps = []
    for step_id in sorted(STEPS, key=lambda s: NUMBER[s]):
        cls = STEPS[step_id]
        steps.append({"id": cls.id, "num": NUMBER[cls.id], "title": cls.title, "blurb": cls.blurb, "intro": cls.intro,
                      "safety": cls.safety, "needs": [f"{p:02X}" for p in cls.needs], "live_data": cls.live_data})
    return {"id": SUITE_ID, "title": TITLE, "steps": steps, "run_order": list(RUN_ORDER),
            "links": LINKS, "thresholds": HEURISTIC, "thresholds_note": SPEC_NOTE}


# ---------------------------------------------------------------- ranking and summary


def confidence(score, evidence):
    if not evidence:
        return "No evidence yet"
    if score >= 5:
        return "Most likely"
    if score >= 3:
        return "Likely"
    if score >= 1:
        return "Possible"
    if score > -1:
        return "Not established"
    return "Unlikely"


def rank_causes(steps):
    score = {c: 0.0 for c in CAUSES}
    notes = {c: {"for": [], "against": [], "neutral": []} for c in CAUSES}

    def add(cause, points, text):
        score[cause] += points
        notes[cause]["for" if points > 0 else "against" if points < 0 else "neutral"].append(text)

    def done(step_id):
        step = steps.get(step_id)
        return step if step and step.get("status") in ("finished", "incomplete") and step.get("verdict_code") not in (None, "error") else None

    def cite(step, limit=2):
        return " ".join(step.get("cite", [])[:limit])

    base = done("baseline")
    if base:
        code, text = base["verdict_code"], f"Baseline: {base['verdict']} [{cite(base, 3)}]"
        if code == "idle_only":
            add("purge_valve", 2, text)
            add("oil_vapor", 1, text)
            for cause in ("injector_leak", "high_pressure", "af_sensor"):
                add(cause, -1, text)
        elif code == "all_loads":
            for cause in ("injector_leak", "high_pressure", "af_sensor"):
                add(cause, 1, text)
            add("purge_valve", -2, text)
            add("oil_vapor", -1, text)
        elif code in ("mixed", "idle_rich_load_untested", "not_rich"):
            for cause in CAUSES:
                add(cause, 0, text)
        idle = base.get("rows", {}).get("idle", {})
        lam = idle.get("lambda")
        if lam and idle.get("total_trim_pct") is not None and idle["total_trim_pct"] <= HEURISTIC["rich_total_trim_pct"]:
            if lam["mean"] < 0.95:
                add("af_sensor", -1, f"Measured lambda at idle is {fmt(lam['mean'], 3)} (rich) while the ECU is trimming "
                                     f"{fmt(idle['total_trim_pct'])} %: the sensor agrees the mixture is rich, so a "
                                     "sensor reading falsely rich is less likely.")
            elif 0.97 <= lam["mean"] <= 1.03:
                add("af_sensor", 0, f"Measured lambda at idle is {fmt(lam['mean'], 3)} with total trim {fmt(idle['total_trim_pct'])} %: "
                                    "the loop is holding stoichiometric by removing fuel, which cannot tell a true over-fuel "
                                    "from a biased sensor.")
        rail = idle.get("rail_mpa")
        if rail:
            add("high_pressure", 0, f"Reported rail pressure at idle {fmt(rail['mean'], 2)} MPa (PID 23). No manufacturer spec is "
                                    "available to the app and no commanded value was compared, so this neither confirms nor rules out high pressure.")
    crank = done("crankcase")
    if crank:
        code, text = crank["verdict_code"], f"Crankcase test: {crank['verdict']} [{cite(crank, 3)}]"
        pts = {"strong": 4, "positive": 3, "positive_lambda": 2, "none": -2}.get(code, 0)
        add("oil_vapor", pts, text)
        if pts > 0:
            add("injector_leak", 0, "Vapor in the crankcase does not rule out an injector: a leaking injector can be the "
                                    "source of the fuel in the oil.")
    purge = done("purge")
    if purge:
        code, text = purge["verdict_code"], f"Purge test: {purge['verdict']} [{cite(purge, 3)}]"
        add("purge_valve", {"strong": 4, "positive": 3, "positive_lambda": 2, "none": -2}.get(code, 0), text)
    decay = done("decay")
    if decay:
        code, text = decay["verdict_code"], f"Rail pressure decay: {decay['verdict']} [{cite(decay, 4)}]"
        add("injector_leak", {"fast": 3, "elevated": 1, "holds": -2}.get(code, 0), text)
        cmp = decay.get("compare_previous_run")
        if cmp and cmp.get("repeatable") is False:
            add("injector_leak", 0, "The repeat decay run differed from the earlier one; run it again before trusting either.")
    cold = done("coldstart")
    if cold:
        code, text = cold["verdict_code"], f"Cold start: {cold['verdict']} [{cite(cold, 3)}]"
        table = {"rich_early_recovers": {"injector_leak": 2, "oil_vapor": -1, "purge_valve": -1},
                 "normal_early_rich_warm": {"oil_vapor": 2, "purge_valve": 1, "injector_leak": -1},
                 "rich_throughout": {"injector_leak": 1, "af_sensor": 1, "high_pressure": 1, "oil_vapor": -1, "purge_valve": -1}}
        for cause, pts in table.get(code, {}).items():
            add(cause, pts, text)
        if code not in table:
            add("injector_leak", 0, text)
    mis = done("misfire")
    if mis:
        code, text = mis["verdict_code"], f"Misfire counts: {mis['verdict']} [{cite(mis, 3)}]"
        add("injector_leak", {"one_cylinder": 2, "one_dominant": 2, "pair": 1}.get(code, 0), text)
        if code in ("one_cylinder", "one_dominant", "pair"):
            add("valvetrain", 1, text + " Misfires confined to named cylinders fit a worn cam lobe or rocker on those "
                                        "cylinders as well as a bad injector, plug or coil.")
    mp = done("map")
    if mp:
        code, text = mp["verdict_code"], f"MAP steadiness: {mp['verdict']} [{cite(mp, 3)}]"
        short = (f"Idle MAP {fmt(mp.get('idle_map_kpa'))} kPa, 2-second swing {fmt(mp.get('idle_swing_kpa'))} kPa "
                 f"at {fmt(mp.get('achieved_hz'))} Hz.")
        if code == "unsteady_with_misfire":
            add("valvetrain", 1, short + " Idle MAP is unsteady and misfire counts rose in the same recording: suggestive of valve-train "
                                         "or misfire-driven pulsing, not proof of a cam lobe problem.")
        elif code == "unsteady":
            add("valvetrain", 0.5, short + " Unsteady idle MAP with no misfire counter moving: weakly suggestive only.")
        elif code in ("steady", "steady_with_misfire"):
            add("valvetrain", -0.5, short + " MAP is steady at this sampling rate; this cannot clear the valve train "
                                            "because OBD cannot resolve individual valve events.")
        else:
            add("valvetrain", 0, short + " Not conclusive.")
        if code in ("steady", "steady_with_misfire"):
            add("af_sensor", 0, short + " A steady MAP also says the air metering input to the ECU looks sane at idle.")
    oil = done("oil")
    if oil:
        code, text = oil["verdict_code"], f"Oil check: {oil['verdict']} [{cite(oil)}]"
        add("oil_vapor", {"dilution_likely": 3, "dilution_possible": 1.5, "no_dilution_signs": -2}.get(code, 0), text)
        if code in ("dilution_likely", "dilution_possible"):
            add("injector_leak", 0, "Fuel in the oil can come from a leaking injector, so this evidence supports both causes.")
            add("valvetrain", 0.5, "Fuel-diluted oil thins the oil film and can speed wear of the camshaft and rocker arms, "
                                   "so fuel-diluted oil is a reason to inspect the valve train.")
    others_clean = all(score[c] <= 0 for c in CAUSES if c != "af_sensor")
    if base and base["verdict_code"] == "all_loads" and others_clean and all(done(s) for s in ("crankcase", "purge", "decay")):
        add("af_sensor", 2, "Every physical cause tested clean (no crankcase or purge response, rail pressure holds) and the "
                            "mixture is rich at every load, so a skewed air/fuel sensor or its wiring is next by elimination. "
                            "OBD data alone cannot prove it.")
    tested = len([s for s in steps.values() if s.get("status") in ("finished", "incomplete")])
    ranked = []
    for cause in sorted(CAUSES, key=lambda c: (-score[c], CAUSES.index(c))):
        n = notes[cause]
        has = bool(n["for"] or n["against"])
        ranked.append({"cause": cause, "label": CAUSE_LABEL[cause], "score": round(score[cause], 1),
                       "confidence": confidence(score[cause], has), "for": n["for"], "against": n["against"],
                       "neutral": n["neutral"], "next": CAUSE_NEXT[cause]})
    return ranked, tested


def build_summary(steps):
    ranked, tested = rank_causes(steps)
    missing = [{"id": sid, "num": NUMBER[sid], "title": STEPS[sid].title}
               for sid in sorted(STEPS, key=lambda s: NUMBER[s]) if not (steps.get(sid) and steps[sid].get("status") in ("finished", "incomplete"))]
    flags = []
    base = steps.get("baseline", {})
    if base.get("pegged"):
        flags.append("Short-term fuel trim is on its limit (about -25 %). The ECU has no more room to remove fuel.")
    if steps.get("oil", {}).get("verdict_code") == "dilution_likely":
        flags.append("Oil above FULL and a gasoline smell: change the oil soon. Fuel dilution thins the oil.")
    if steps.get("crankcase", {}).get("verdict_code") in ("strong", "positive", "positive_lambda"):
        flags.append("Crankcase vapor is feeding the intake, which also means fuel is getting into the oil.")
    if steps.get("decay", {}).get("verdict_code") == "fast":
        flags.append("Fast rail-pressure drop after shutoff: an injector may be leaking into a cylinder.")
    mis = steps.get("misfire", {})
    if mis.get("verdict_code") in ("one_cylinder", "one_dominant", "pair", "several"):
        flags.append("The ECU is counting misfires. If the check-engine light is flashing, do not drive under load (catalytic converter damage risk); see the safety warning at the top.")
    base_rows = base.get("rows", {}).get("idle", {})
    ltft = (base_rows.get("ltft") or {}).get("mean")
    if ltft is not None and ltft <= HEURISTIC["ltft_near_limit_pct"]:
        flags.append(f"Long-term fuel trim is {fmt(ltft)} %, close to its own limit (this app's heuristic: {HEURISTIC['ltft_near_limit_pct']} % or lower). "
                     "Together with a pegged short-term trim the ECU has almost no room left to remove fuel.")
    mp = steps.get("map", {})
    idle_map = None
    if mp.get("rows", {}).get("idle"):
        st = mp["rows"]["idle"]["map"]
        idle_map = {"source": "MAP steadiness step", "mean_kpa": st["mean"], "swing_p90_kpa": st["swing_p90"],
                    "stdev": st["stdev"], "hz": st["hz"], "verdict_code": mp["verdict_code"],
                    "misfire_rises": len(mp["rows"]["idle"]["misfire_rises"])}
    elif (base_rows.get("map") or {}).get("mean") is not None:
        st = base_rows["map"]
        idle_map = {"source": "baseline step (one reading every ~1.5 s, no steadiness test)", "mean_kpa": st["mean"],
                    "min_kpa": st["min"], "max_kpa": st["max"], "stdev": st.get("stdev"), "verdict_code": None}
    severity = "check soon" if flags else "note"
    top = ranked[0]
    headline = (f"Most likely so far: {top['label']} ({top['confidence'].lower()}, score {top['score']:+.1f})."
                if top["score"] >= 3 and tested >= 2 else
                "No single cause is established yet. " + (f"{tested} of {len(STEPS)} steps have results." if tested else "No step has results yet."))
    return {"headline": headline, "severity": severity, "flags": flags, "ranked": ranked, "tested_steps": tested,
            "safety_warning": CEL_WARNING, "idle_map": idle_map,
            "not_run": missing, "links": LINKS, "heuristic": SPEC_NOTE,
            "read_only": "Everything here was read from the car with Mode 01 and Mode 06 requests; nothing was sent that changes the car."}


def to_markdown(body):
    summary = body.get("summary") or {}
    lines = [f"# {TITLE}: guided test results",
             f"Status: {body.get('status')} ({body.get('reason') or 'no note'}). Source: {body.get('source')}.",
             f"Severity: **{summary.get('severity', 'note').title()}**. {summary.get('headline', '')}"]
    lines.append(f"\n**Safety:** {summary.get('safety_warning', CEL_WARNING)}\n")
    for flag in summary.get("flags", []):
        lines.append(f"- **Check soon:** {flag}")
    im = summary.get("idle_map")
    if im:
        text = f"Idle MAP: mean {fmt(im['mean_kpa'])} kPa ({im['source']})"
        if im.get("swing_p90_kpa") is not None:
            text += (f", 2-second swing {fmt(im['swing_p90_kpa'])} kPa (90th percentile), std-dev {fmt(im['stdev'])}, "
                     f"{fmt(im['hz'])} readings/s, {im['misfire_rises']} misfire-count rise(s) while recording")
        lines.append(f"- {text}. Gross unsteadiness only: OBD cannot resolve valve events or show sensor voltage.")
    lines.append("\n## Ranked likely causes")
    for i, item in enumerate(summary.get("ranked", []), 1):
        lines.append(f"{i}. **{item['label']}**: {item['confidence']} (score {item['score']:+.1f})")
        for key, name in (("for", "Evidence for"), ("against", "Evidence against"), ("neutral", "Not conclusive")):
            for text in item[key]:
                lines.append(f"   - {name}: {text}")
        lines.append(f"   - Next: {item['next']}")
    lines.append("\n## Step results")
    for sid in sorted(body.get("steps", {}), key=lambda s: NUMBER.get(s, 99)):
        step = body["steps"][sid]
        lines.append(f"### {step.get('num')}. {step.get('title')} ({step.get('status')})")
        lines.append(step.get("verdict") or step.get("reason") or "No result.")
        for text in step.get("cite", []):
            lines.append(f"- {text}")
        for text in step.get("notes", []):
            lines.append(f"- Note: {text}")
        if step.get("recorded_at"):
            lines.append(f"- (From an earlier run in this recording.)")
    not_run = summary.get("not_run", [])
    if not_run:
        lines.append("\n## Not run or without results")
        lines.append(", ".join(f"{s['num']}. {s['title']}" for s in not_run))
    if LINKS:
        lines.append("\n## References")
    for link in LINKS:
        lines.append(f"- [{link['title']}]({link['url']})")
    lines.append(f"\n{SPEC_NOTE} {summary.get('read_only', '')}")
    return "\n".join(lines)


# ---------------------------------------------------------------- the suite


RATES = {
    "watch": {0x0C: 1.0, 0x05: 2.5, 0x0D: 2.5, 0x06: 1.2, 0x07: 3, 0x03: 4, "rail": 3, "lam": 3, 0x5C: 6, 0x2E: 4, 0x0F: 8},
    "base": {0x06: .6, 0x07: 1.5, 0x0C: .8, 0x0D: 2.5, 0x0B: 1.5, 0x10: 1.5, 0x05: 3.5, 0x04: 3, "rail": .9, "lam": 1.2,
             0x44: 4, 0x2E: 3, 0x5C: 5, 0x0F: 6, 0x03: 4, 0x08: 3, 0x09: 3},
    "pull": {0x06: .3, "lam": .6, 0x0C: 1.2, 0x2E: 3, 0x07: 3, 0x05: 6, 0x03: 4},
    "purge": {0x06: .3, "lam": .6, 0x0C: 1.2, 0x2E: 1.0, 0x07: 3, 0x05: 6, 0x03: 4},
    "decay_idle": {"rail": .5, 0x0C: 1.0, 0x05: 5, 0x06: 2.5, 0x0D: 3},
    "decay": {"rail": .5, 0x0C: 2.0, 0x42: 5},
    "cold": {0x06: 2.2, 0x07: 3, 0x05: 2.5, 0x0C: 2, 0x03: 3, "lam": 3, 0x5C: 5, 0x0F: 8, 0x10: 3, 0x0B: 3, 0x04: 5,
             0x0D: 5, 0x2E: 5},
    "mapfast": {0x0B: 0, 0x0C: 1.0, 0x0D: 4, 0x33: 12, 0x05: 8},
    "mode06": {},
}


class RichTrimSuite(Exercise):
    id = SUITE_ID
    title = TITLE
    purpose = ("Guided, read-only tests that separate the causes of rich running: baseline by load, crankcase vapor, "
               "purge, rail-pressure decay, cold start, misfire counts and an oil check.")
    duration = 4*3600
    needs = (0x06, 0x0C)
    instructions = "Pick the steps to run."
    survives_link_loss = True

    def __init__(self, advertised, engine, started, steps=None, prior=None, history=None):
        super().__init__(advertised, engine, started)
        self.plan = [s for s in RUN_ORDER if steps is None or s in steps]
        self.prior = {k: dict(v) for k, v in (prior or {}).items() if k in STEPS}
        self.history = list(history or [])
        self.results, self.latest, self.events, self.link_log = {}, {}, [], []
        self.adapter_queue, self.adapter_at2 = [], False
        self.map_buf, self.rpm_buf, self.mf_marks = deque(maxlen=2400), deque(maxlen=400), deque(maxlen=60)
        self.clock = started
        self.last_reply_time = started
        self.last_running_time = None
        self.i = -1
        self.step = None
        adv = self.advertised
        self.lambda_key = "lambda_i" if 0x34 in adv else "lambda_v" if 0x24 in adv else None
        self.rail_pid, self.rail_key = next(((p, k) for p, k in ((0x23, "rail_gauge"), (0x59, "rail_abs"),
                                                                 (0x6D, "rail_a_actual")) if p in adv), (None, None))
        self.rail_pid_text = f"{self.rail_pid:02X}" if self.rail_pid else None
        self.tables = {kind: self.build_rates(kind) for kind in RATES}
        if not self.done:
            self.advance(started)
            self.settle(started)

    def build_rates(self, kind):
        table = {}
        for pid, interval in RATES[kind].items():
            if pid == "rail":
                pid = self.rail_pid
            elif pid == "lam":
                pid = 0x34 if 0x34 in self.advertised else 0x24 if 0x24 in self.advertised else None
            if pid is not None and pid in self.advertised:
                table[(1, pid)] = interval
        return table

    def schedule_kind(self, kind, now):
        return self.schedule(self.tables.get(kind, {}), now)

    def schedule(self, rates, now):
        if isinstance(rates, str):
            rates = self.tables.get(rates, {})
        return super().schedule(rates, now)

    def unavailable_signals(self):
        names = []
        if not self.lambda_key:
            names.append("air/fuel equivalence ratio (PID 24 or 34)")
        for pid, label in ((0x5C, "oil temperature (PID 5C)"), (0x2E, "commanded purge (PID 2E)"), (0x0B, "MAP (PID 0B)"),
                           (0x10, "MAF (PID 10)")):
            if pid not in self.advertised:
                names.append(label)
        if not self.rail_pid:
            names.append("fuel rail pressure (PID 23, 59 or 6D)")
        return names

    # --- flow
    def advance(self, now):
        self.i += 1
        if self.i >= len(self.plan):
            self.step = None
            self.finish("Completed")
            return
        self.step = STEPS[self.plan[self.i]](self, now)

    def settle(self, now):
        while self.step is not None and self.step.done:
            step = self.step
            record = step.record_for_result()
            self.results[step.id] = record
            self.events.append(("richtrim_step", {"step": step.id, "num": NUMBER[step.id], "title": step.title,
                                                  "status": step.status, "reason": step.reason, "result": record,
                                                  "source": "vehicle · read-only OBD-II"}))
            self.advance(now)

    def mark(self, step, now):
        self.events.append(("richtrim_step_started", {"step": step.id, "title": step.title}))

    def queue_event(self, kind, body):
        self.events.append((kind, body))

    def drain_events(self):
        events, self.events = self.events, []
        return events

    def link_lost(self, now, reason):
        self.link_log.append({"event": "adapter session dropped", "at_s": round(now - self.started, 1), "reason": str(reason)[:140]})

    def link_restored(self, now):
        self.link_log.append({"event": "adapter reconnected automatically", "at_s": round(now - self.started, 1)})
        self.adapter_queue, self.adapter_at2 = [], False   # ATZ puts adaptive timing back to the default
        self.last_reply_time = now

    # --- Exercise protocol
    def next_request(self, now):
        self.clock = now
        if self.adapter_queue:
            return self.adapter_queue.pop(0)
        if self.done:
            return None
        if now >= self.deadline:
            self.finish("Time limit reached")
            return None
        if self.step is None:
            self.finish()
            return None
        request = self.step.request(now)
        self.settle(now)
        return None if self.done else request

    def feed(self, mode, pid, items, now):
        self.clock = now
        values = engine_values(items, self.engine)
        if values:
            self.latest.update(values)
            self.last_reply_time = now
            rpm = values.get("rpm")
            if isinstance(rpm, (int, float)) and rpm > 400:
                self.last_running_time = now
            if isinstance(rpm, (int, float)):
                self.rpm_buf.append((now, rpm))
            if isinstance(values.get("map"), (int, float)):
                self.map_buf.append((now, values["map"]))
        if self.step is not None:
            self.step.feed(mode, pid, items, now)
        self.settle(now)

    def act(self, action, value, now):
        self.clock = now
        if self.step is not None and not self.done:
            self.step.act(action, value, now)
            self.settle(now)

    # --- views
    def live_view(self):
        g = self.latest.get
        stft, ltft = g("stft"), g("ltft")
        return {"stft": stft, "ltft": ltft, "total": (stft + ltft) if stft is not None and ltft is not None else None,
                "rpm": g("rpm"), "speed": g("speed"), "coolant": g("coolant"), "oil_temp": g("oil_temp"),
                "lambda": g(self.lambda_key) if self.lambda_key else None,
                "rail": g(self.rail_key) if self.rail_key else None, "map": g("map"), "maf": g("maf"),
                "purge": g("purge"), "fuel_status": g("fuel_status"), "map_view": self.map_view()}

    def map_view(self):
        """Last 60 seconds of MAP (with rpm and misfire marks) and rolling statistics, for the live chart."""
        if not self.map_buf:
            return None
        end = self.map_buf[-1][0]
        pts = [(t, v) for t, v in self.map_buf if t >= end - 60]
        recent = [v for t, v in pts if t >= end - 5]
        keep = max(1, -(-len(pts) // 600))                      # at most ~600 chart points, statistics use all of them
        out = {"series": [[round(t - end, 2), v] for t, v in pts[::keep]],
               "rpm": [[round(t - end, 2), v] for t, v in self.rpm_buf if t >= end - 60][-120:],
               "hz": rate_hz([t for t, _ in pts if t >= end - 4]), "baro": self.latest.get("barometer"),
               "map": pts[-1][1], "marks": [[round(t - end, 2), c, r] for t, c, r in self.mf_marks if t >= end - 60],
               "mode": None}
        if self.latest.get("barometer") is not None:
            out["vs_baro"] = round(pts[-1][1] - self.latest["barometer"], 1)
        if len(recent) >= 3:
            out.update({"win_min": min(recent), "win_max": max(recent), "win_p2p": max(recent) - min(recent),
                        "win_std": round(statistics.stdev(recent), 2), "win_n": len(recent)})
        step = self.step
        if step is not None and step.id == "map":
            out["probing"] = bool(step.state == "recording" and step.spec and step.spec.key == "probe")
            key = ("plain", "count", "count_at2")[max(step.phase, 0)] if out["probing"] else step.chosen
            out["mode"] = {"plain": "plain requests", "count": "single-reply count suffix",
                           "count_at2": "count suffix + ATAT2"}[key]
            out["stage"] = step.spec.key if step.spec else None
        return out

    def plan_view(self):
        out = []
        for sid in self.plan:
            result = self.results.get(sid)
            if result:
                state = {"finished": "done", "skipped": "skipped"}.get(result["status"], result["status"])
            elif self.step is not None and self.step.id == sid:
                state = "current"
            else:
                state = "pending"
            out.append({"id": sid, "num": NUMBER[sid], "title": STEPS[sid].title, "state": state,
                        "verdict": (result or {}).get("verdict_code")})
        return out

    def public(self, now):
        step = self.step
        base = {"id": self.id, "title": self.title, "status": self.status, "elapsed": round(now - self.started, 1),
                "duration": self.duration, "reason": self.reason,
                "prompt": step.prompt() if step else self.reason}
        base["suite"] = {"plan": self.plan_view(), "step": step.view(now) if step else None, "live": self.live_view(),
                         "link": self.link_log[-3:]}
        return base

    # --- results
    def merged_steps(self):
        merged = {}
        for sid, record in self.prior.items():
            merged[sid] = dict(record, from_earlier_run=True)
        for sid, record in self.results.items():
            if record["status"] in ("finished", "incomplete") or sid not in merged:
                merged[sid] = record
        return merged

    def final_events(self, now):
        step = self.step
        if step is not None and not step.done:
            step.abort("cancelled" if self.status == "cancelled" else "incomplete", self.reason or "Stopped", now)
            self.settle(now)
            self.step = None
        steps = self.merged_steps()
        body = {"id": self.id, "title": self.title, "status": self.status, "reason": self.reason,
                "source": "vehicle · read-only OBD-II", "plan": self.plan,
                "this_run": {sid: r["status"] for sid, r in self.results.items()},
                "steps": steps, "summary": build_summary(steps), "link_events": self.link_log,
                "thresholds": HEURISTIC, "version": 1}
        body["markdown"] = to_markdown(body)
        return self.drain_events() + [("richtrim_result", body)]
