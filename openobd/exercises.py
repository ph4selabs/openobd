"""Guided, read-only observation exercises.

Each exercise only schedules standard OBD-II reads (modes 01 and 06 here) that
go through elm.read_request's allowlist. None of them actuates anything, clears
codes, or opens a diagnostic session. The operator does any physical action
(for example holding 2500 rpm with the pedal while parked).
"""

import math
import statistics


def engine_values(items, engine):
    return {key: value for kind, key, ecu, value in items if ecu == engine and kind == "sample"}


class Exercise:
    id = ""
    title = ""
    purpose = ""
    duration = 30
    needs = ()           # Mode 01 PIDs that must be advertised
    instructions = ""

    def __init__(self, advertised, engine, started):
        self.advertised = set(advertised)
        self.engine = engine
        self.started = started
        self.status = "running"
        self.reason = ""
        self.prompt = self.instructions
        self.due = {}
        self.samples = {}
        self.result = {}
        self.deadline = started + self.duration
        missing = [pid for pid in self.needs if pid not in self.advertised]
        if missing:
            self.block("The ECU does not advertise PID " + ", ".join(f"{p:02X}" for p in missing))

    def block(self, reason):
        self.status, self.reason = "blocked", reason

    def finish(self, reason="Completed"):
        if self.status == "running":
            self.status, self.reason = "finished", reason

    @property
    def done(self):
        return self.status != "running"

    def schedule(self, rates, now):
        """Return the most overdue (mode, pid) among {(mode, pid): interval}."""
        best = None
        for request, interval in rates.items():
            due = self.due.get(request, 0)
            if due <= now and (best is None or due < self.due.get(best, 0)):
                best = request
        if best is not None:
            self.due[best] = now + rates[best]
        return best

    def record(self, key, value, now):
        if isinstance(value, (int, float)) or isinstance(value, str):
            self.samples.setdefault(key, []).append((round(now-self.started, 2), value))

    def values(self, key):
        return [v for _, v in self.samples.get(key, []) if isinstance(v, (int, float))]

    def next_request(self, now):
        if self.done:
            return None
        if now >= self.deadline:
            self.finish()
            return None
        return self.schedule(self.rates(), now)

    def rates(self):
        return {}

    def feed(self, mode, pid, items, now):
        for key, value in engine_values(items, self.engine).items():
            self.record(key, value, now)
        self.check(now)

    def check(self, now):
        pass

    def public(self, now):
        return {"id": self.id, "title": self.title, "status": self.status, "prompt": self.prompt,
                "elapsed": round(now-self.started, 1), "duration": self.duration, "reason": self.reason}

    def summary(self):
        return {}

    def drain_events(self):
        return []

    def final_events(self, now):
        return [("exercise_result", self.public(now) | {
            "result": self.summary(), "samples": {k: v[-400:] for k, v in self.samples.items()},
            "source": "vehicle · read-only OBD-II"})]


def stats(values, digits=1):
    if not values:
        return None
    result = {"n": len(values), "mean": round(statistics.fmean(values), digits),
              "min": round(min(values), digits), "max": round(max(values), digits)}
    if len(values) > 1:
        result["stdev"] = round(statistics.stdev(values), digits)
    return result


def warm_idle_problem(latest):
    rpm, coolant, speed = latest.get("rpm"), latest.get("coolant"), latest.get("speed")
    if rpm is None or coolant is None:
        return None
    if speed not in (None, 0):
        return "Vehicle speed is not zero. Park the vehicle."
    if not 450 <= rpm <= 1300:
        return "Engine is not at idle (450–1300 rpm)."
    if coolant < 70:
        return f"Engine is not warm yet (coolant {coolant:.0f} °C; needs 70 °C or more)."
    return False


class IdleStability(Exercise):
    id = "idle-stability"
    title = "Idle stability (RPM variation)"
    purpose = "Measures how steady the warm idle is. Misfires often show as short RPM dips."
    duration = 30
    needs = (0x0C, 0x05)
    instructions = "Parked, warm engine idling, accessories off. Do not touch the pedal for 30 seconds."

    def rates(self):
        rates = {(1, 0x0C): .25, (1, 0x05): 4}
        if 0x0D in self.advertised:
            rates[(1, 0x0D)] = 3
        if 0x04 in self.advertised:
            rates[(1, 0x04)] = 1.5
        return rates

    def check(self, now):
        latest = {k: self.values(k)[-1] for k in ("rpm", "coolant", "speed") if self.values(k)}
        problem = warm_idle_problem(latest)
        if problem:
            self.block(problem)

    def summary(self):
        rpm = self.values("rpm")
        drops = [a-b for a, b in zip(rpm, rpm[1:])]
        result = {"rpm": stats(rpm), "largest_drop_rpm": round(max(drops), 1) if drops else None,
                  "load_percent": stats(self.values("load")), "coolant_c": stats(self.values("coolant"))}
        s = result["rpm"]
        if s and "stdev" in s:
            unstable = s["stdev"] > 25 or (result["largest_drop_rpm"] or 0) > 100
            result["observation"] = (
                "Idle is unsteady (spread over 25 rpm or a single dip over 100 rpm). That fits a misfire, "
                "a vacuum leak or an air/fuel control problem; it does not say which."
                if unstable else "Idle looks steady at this sample rate (spread 25 rpm or less, no dip over 100 rpm).")
            result["guideline"] = "App guideline thresholds, not manufacturer limits."
        return result


class MisfireWatch(Exercise):
    id = "misfire-watch"
    title = "Misfire counter watch (Mode 06)"
    purpose = "Reads the ECU's per-cylinder misfire counters repeatedly to see which cylinder's count rises."
    duration = 75
    needs = (0x0C,)
    instructions = ("Parked, engine running. Leave it idling (or reproduce the condition safely while parked). "
                    "Counters are read every few seconds for about a minute.")

    def __init__(self, advertised, engine, started):
        super().__init__(advertised, engine, started)
        self.bases = [0x00]
        self.mids = None
        self.counts = {}

    def next_request(self, now):
        if self.done:
            return None
        if self.mids is None:
            return (6, self.bases[-1])
        return super().next_request(now)

    def rates(self):
        rates = {(1, 0x0C): 1.0}
        for mid in self.mids:
            rates[(6, mid)] = 5
        return rates

    def feed(self, mode, pid, items, now):
        if mode == 6 and self.mids is None:
            advertised = {m for kind, _, ecu, value in items if kind == "support" and ecu == self.engine
                          for m in value}
            self.found = getattr(self, "found", set()) | advertised
            nxt = pid + 0x20
            if nxt <= 0xA0 and nxt in advertised:
                self.bases.append(nxt)
                return
            self.mids = sorted(m for m in self.found if 0xA1 <= m <= 0xAD)
            if not any(m >= 0xA2 for m in self.mids):
                self.block("The ECU does not advertise Mode 06 misfire monitors (MID A2–AD).")
            self.started_counting = now
            self.deadline = now + self.duration
            return
        if mode == 6:
            for kind, _, ecu, value in items:
                if kind == "mode06" and ecu == self.engine and "cylinder" in value and "value" in value:
                    entry = self.counts.setdefault(value["cylinder"], {})
                    window = "current_cycle" if value["tid"] == "0C" else "ten_cycle_average"
                    series = entry.setdefault(window, [])
                    series.append(value["value"])
                    entry["limit"] = ("no limit reported (placeholder)" if value.get("limit_placeholder")
                                      else value.get("max"))
            return
        super().feed(mode, pid, items, now)

    def summary(self):
        cylinders = {}
        for cylinder, windows in sorted(self.counts.items(), key=lambda kv: (kv[0] != "all", str(kv[0]))):
            current = windows.get("current_cycle", [])
            cylinders[str(cylinder)] = {
                "current_cycle_first": current[0] if current else None,
                "current_cycle_last": current[-1] if current else None,
                "rise_during_watch": (current[-1]-current[0]) if len(current) > 1 else None,
                "ten_cycle_average_last": (windows.get("ten_cycle_average") or [None])[-1],
                "reads": len(current),
                "ecu_limit": windows.get("limit"),
            }
        rising = [c for c, v in cylinders.items() if c != "all" and (v["rise_during_watch"] or 0) > 0]
        result = {"cylinders": cylinders, "rpm": stats(self.values("rpm"))}
        result["observation"] = (
            f"Counts rose during the watch on cylinder(s) {', '.join(rising)}." if rising else
            "No cylinder's current-cycle count rose during the watch. Some ECUs update these counters only "
            "at the end of a drive cycle, so a flat count is not proof there were no misfires.")
        return result


class FuelTrimIdle2500(Exercise):
    id = "fuel-trim-idle-2500"
    title = "Fuel trims: idle vs 2500 rpm"
    purpose = ("Compares short- and long-term fuel trims at warm idle and at a steady 2500 rpm. "
               "The pattern helps separate an air leak from a fuel delivery or air metering problem.")
    duration = 150
    needs = (0x06, 0x07, 0x0C)
    instructions = "Step 1 of 2: parked, warm engine idling. Hold still for 20 seconds."

    def __init__(self, advertised, engine, started):
        super().__init__(advertised, engine, started)
        self.phase = "idle"
        self.phase_started = started
        self.phases = {"idle": {}, "2500": {}}

    def rates(self):
        rates = {(1, 0x06): .6, (1, 0x07): 1.2, (1, 0x0C): .4, (1, 0x05): 5}
        for pid in (0x08, 0x09, 0x03):
            if pid in self.advertised:
                rates[(1, pid)] = 1.2 if pid != 0x03 else 3
        return rates

    def feed(self, mode, pid, items, now):
        values = engine_values(items, self.engine)
        for key, value in values.items():
            self.record(key, value, now)
        rpm = (self.values("rpm") or [None])[-1]
        status = (self.samples.get("fuel_status") or [(0, None)])[-1][1]
        coolant = (self.values("coolant") or [None])[-1]
        if self.phase == "idle":
            if coolant is not None and coolant < 70:
                return self.block(f"Engine is not warm (coolant {coolant:.0f} °C).")
            if status and not str(status).startswith("Closed loop"):
                return self.block(f"Fuel system is not in closed loop ({status}).")
            if rpm is not None and not 450 <= rpm <= 1300:
                return self.block("Start from a steady idle (450–1300 rpm).")
            self.collect("idle", values)
            if now - self.phase_started >= 20:
                self.phase, self.phase_started = "raise", now
                self.prompt = ("Step 2 of 2: with the vehicle in Park and the parking brake on, slowly raise the "
                               "engine to about 2500 rpm with the pedal and hold it steady.")
        elif self.phase == "raise":
            if rpm is not None and 2200 <= rpm <= 2800:
                self.phase, self.phase_started = "2500", now
                self.prompt = "Hold about 2500 rpm steady for 20 seconds."
            elif now - self.phase_started > 60:
                self.finish("2500 rpm was not reached within a minute; only the idle part was recorded.")
        elif self.phase == "2500":
            if rpm is not None and 2200 <= rpm <= 2800:
                self.collect("2500", values)
            if now - self.phase_started >= 20:
                self.prompt = "Done. Let the engine return to idle."
                self.finish()

    def collect(self, phase, values):
        for key in ("stft", "ltft", "stft_b2", "ltft_b2", "rpm"):
            if isinstance(values.get(key), (int, float)):
                self.phases[phase].setdefault(key, []).append(values[key])

    def summary(self):
        result = {}
        for phase, data in self.phases.items():
            entry = {key: stats(vals) for key, vals in data.items()}
            if data.get("stft") and data.get("ltft"):
                entry["total_bank1_percent"] = round(statistics.fmean(data["stft"]) + statistics.fmean(data["ltft"]), 1)
            if data.get("stft_b2") and data.get("ltft_b2"):
                entry["total_bank2_percent"] = round(statistics.fmean(data["stft_b2"]) + statistics.fmean(data["ltft_b2"]), 1)
            result[phase] = entry
        idle, high = result["idle"].get("total_bank1_percent"), result["2500"].get("total_bank1_percent")
        if idle is not None and high is not None:
            if idle > 10 and high < idle - 5:
                note = ("Lean at idle that improves at 2500 rpm. That pattern is commonly linked to unmetered air "
                        "(a vacuum or intake leak), which matters most at idle.")
            elif idle > 10 and high > 10:
                note = ("Lean at both idle and 2500 rpm. That pattern is commonly linked to low fuel delivery or "
                        "under-reported airflow rather than a small air leak.")
            elif idle < -10 and high < -10:
                note = "Rich at both speeds: commonly linked to excess fuel (leaking injector, purge, pressure) or over-reported airflow."
            elif abs(idle) <= 10 and abs(high) <= 10:
                note = "Total trims within ±10% at both speeds; no strong lean or rich pattern."
            else:
                note = "Mixed pattern; compare with other evidence."
            result["observation"] = note
            result["guideline"] = "Common diagnostic rule of thumb, not a manufacturer specification."
        return result


class OxygenSwitching(Exercise):
    id = "o2-activity"
    title = "Oxygen sensor activity"
    purpose = ("Watches the upstream sensor (narrowband switching or wideband lambda) and the downstream "
               "sensor at a warm idle in closed loop.")
    duration = 30
    needs = (0x0C,)
    instructions = "Parked, warm engine idling in closed loop. Hold still for 30 seconds."

    def __init__(self, advertised, engine, started):
        super().__init__(advertised, engine, started)
        if not self.done and not ({0x14, 0x24, 0x34} & self.advertised):
            self.block("The ECU does not advertise an upstream oxygen sensor PID (14, 24 or 34).")

    def rates(self):
        rates = {(1, 0x0C): 1.0}
        for pid, rate in ((0x14, .2), (0x34, .3), (0x24, .3), (0x15, .5), (0x03, 3)):
            if pid in self.advertised:
                rates[(1, pid)] = rate
        if 0x34 in self.advertised:
            rates.pop((1, 0x24), None)
        return rates

    def check(self, now):
        status = (self.samples.get("fuel_status") or [(0, None)])[-1][1]
        if status and not str(status).startswith("Closed loop"):
            self.block(f"Fuel system is not in closed loop ({status}).")

    def summary(self):
        result = {}
        narrow = self.values("o2_narrow")
        if narrow:
            crossings = sum(1 for a, b in zip(narrow, narrow[1:]) if (a-.45)*(b-.45) < 0)
            seconds = (self.samples["o2_narrow"][-1][0]-self.samples["o2_narrow"][0][0]) or 1
            result["upstream_narrowband_v"] = stats(narrow, 3) | {"crossings_of_0_45v": crossings,
                                                                    "crossings_per_10s": round(crossings*10/seconds, 1)}
        lam = self.values("lambda_i") or self.values("lambda_v")
        if lam:
            result["upstream_wideband_lambda"] = stats(lam, 3)
        down = self.values("o2_downstream")
        if down:
            result["downstream_b1s2_v"] = stats(down, 3)
        result["note"] = ("A healthy narrowband upstream sensor in closed loop usually crosses 0.45 V several times "
                          "every 10 seconds; a wideband sensor stays close to λ 1.00. A downstream sensor behind a "
                          "working catalyst is usually steadier than the upstream one. App guideline, not manufacturer limits.")
        return result


class WarmUp(Exercise):
    id = "warm-up"
    title = "Coolant warm-up and closed-loop entry"
    purpose = "Times how long the engine takes to warm up and enter closed loop from a cold start."
    duration = 20*60
    needs = (0x05, 0x0C)
    instructions = ("Start from a cold engine, parked, idling. The app reads coolant temperature and fuel "
                    "status every 3 seconds for up to 20 minutes.")

    def rates(self):
        rates = {(1, 0x05): 3, (1, 0x0C): 3}
        if 0x03 in self.advertised:
            rates[(1, 0x03)] = 3
        return rates

    def check(self, now):
        coolant = self.values("coolant")
        if not coolant:
            return
        status = (self.samples.get("fuel_status") or [(0, None)])[-1][1]
        closed = status and str(status).startswith("Closed loop")
        if closed and not hasattr(self, "closed_at"):
            self.closed_at = (round(now-self.started, 1), coolant[-1])
        if coolant[-1] >= 80 and (closed or 0x03 not in self.advertised):
            self.finish("Engine reached 80 °C" + (" in closed loop" if closed else ""))

    def summary(self):
        coolant = self.samples.get("coolant", [])
        if not coolant:
            return {}
        (t0, c0), (t1, c1) = coolant[0], coolant[-1]
        minutes = max((t1-t0)/60, 1/60)
        result = {"start_c": c0, "end_c": c1, "minutes": round(minutes, 1),
                  "rate_c_per_min": round((c1-c0)/minutes, 1)}
        if hasattr(self, "closed_at"):
            result["closed_loop_after_s"], result["closed_loop_coolant_c"] = self.closed_at
        result["note"] = ("A very slow rise, or a temperature that levels off well below normal operating "
                          "temperature, is consistent with a thermostat stuck open (generic code P0128).")
        return result


EXERCISES = {cls.id: cls for cls in (IdleStability, MisfireWatch, FuelTrimIdle2500, OxygenSwitching, WarmUp)}
ALLOWED_MODES = {0x01, 0x06}


def catalog():
    return [{"id": cls.id, "title": cls.title, "purpose": cls.purpose, "instructions": cls.instructions,
             "duration": cls.duration, "needs": [f"{p:02X}" for p in cls.needs]} for cls in EXERCISES.values()]
