"""Fuel-trend analysis computed only from recorded samples (read-only).

Everything here is derived from real Mode 01 samples in the evidence database. Derived values
(total trim, bank split, drive phases, fuel economy) are labelled as derived/estimated by the UI.
Nothing is invented: when a needed PID was not recorded, the result says it is unavailable.
"""

from bisect import bisect_right
from statistics import median
import json
import time

from .store import PRIMARY_ECU

TREND_KEYS = ("stft", "ltft", "stft_b2", "ltft_b2", "rpm", "speed", "load", "maf", "throttle",
              "o2_narrow", "o2_downstream", "lambda_v", "lambda_i", "fuel_status", "coolant", "volts")
RPM_BINS = (0, 1000, 1500, 2000, 2500, 3000, 4000, 5000)       # lower edges, 8 columns
LOAD_BINS = (80, 65, 50, 35, 20, 0)                             # lower edges, 6 rows (top = high load)
HOLD = 5.0          # seconds a slower channel's last value is held when pairing samples
GASOLINE_G_PER_GAL = 2790.0   # ≈0.737 kg/L × 3.785 L; an assumption, stated in the UI
STOICH_AFR = 14.7             # assumption for gasoline; ignores ethanol content and trim


def _series(db, session, ecu, keys, lower=None, upper=None):
    rows = db.execute(
        f"SELECT key, ts, exchange, value FROM items WHERE session=? AND ecu=? AND kind='sample' "
        f"AND key IN ({','.join('?' for _ in keys)}) AND ts>=COALESCE(?, ts) AND ts<=COALESCE(?, ts) ORDER BY ts",
        (session, ecu, *keys, lower, upper)).fetchall()
    out = {key: [] for key in keys}
    for row in rows:
        try:
            value = json.loads(row["value"])
        except (TypeError, ValueError):
            continue
        out[row["key"]].append((row["ts"], value, row["exchange"]))
    return out


def _at(points, times, t, hold=HOLD):
    """Last value at or before t, within hold seconds."""
    i = bisect_right(times, t) - 1
    if i < 0 or t - times[i] > hold:
        return None
    return points[i][1]


class _Lookup:
    def __init__(self, points):
        self.points = [p for p in points if isinstance(p[1], (int, float))]
        self.times = [p[0] for p in self.points]

    def __call__(self, t, hold=HOLD):
        return _at(self.points, self.times, t, hold) if self.points else None

    def __bool__(self):
        return bool(self.points)


def rpm_column(rpm):
    """Index of the RPM column for a value (columns are [low, next low)); None for unusable values."""
    if not isinstance(rpm, (int, float)) or rpm != rpm or rpm < 0:
        return None
    return max(i for i, edge in enumerate(RPM_BINS) if rpm >= edge)


def load_row(load):
    """Index of the load row (row 0 is the highest load band); None for unusable values."""
    if not isinstance(load, (int, float)) or load != load or load < 0:
        return None
    return next(i for i, edge in enumerate(LOAD_BINS) if load >= edge)


def _phase(t, rpm, speed, has_speed):
    """Classify a moment from real RPM/speed samples. Returns None when RPM is unknown."""
    r = rpm(t)
    if r is None:
        return None
    if r < 300:
        return "off"
    r_before = rpm(t - 2.0, hold=3)
    rate = (r - r_before) / 2.0 if r_before is not None else 0.0
    if has_speed:
        v = speed(t)
        v_before = speed(t - 2.0, hold=3)
        dv = (v - v_before) / 2.0 if v is not None and v_before is not None else 0.0
        if v is None:
            return None
        if v < 3:
            return "idle" if r < 1100 else "high idle"
        if dv > 1.5 or rate > 250:
            return "accel"
        if dv < -1.5:
            return "decel"
        return "cruise"
    if rate > 250:
        return "accel"
    if rate < -250:
        return "decel"
    return "idle" if r < 1100 else "high idle"


def _bands(times, phases, minimum=3.0):
    bands = []
    for t, phase in zip(times, phases):
        if phase is None:
            continue
        if bands and bands[-1]["phase"] == phase:
            bands[-1]["end"] = t
        else:
            bands.append({"phase": phase, "start": t, "end": t})
    merged = []
    for band in bands:  # fold very short blips into the previous band
        if merged and band["end"] - band["start"] < minimum:
            merged[-1]["end"] = band["end"]
        elif merged and merged[-1]["phase"] == band["phase"]:
            merged[-1]["end"] = band["end"]
        else:
            merged.append(dict(band))
    return merged


def _stats(values):
    values = [v for v in values if isinstance(v, (int, float))]
    if not values:
        return None
    return {"n": len(values), "avg": sum(values)/len(values), "min": min(values), "max": max(values)}


def _decimate(points, limit=700):
    if len(points) <= limit:
        return points
    step = len(points) / limit
    return [points[int(i*step)] for i in range(limit)]


def analyze(store, sessions, segment=None):
    """Fuel-trend analysis over one session (optionally one segment) or several sessions."""
    single = len(sessions) == 1
    result = {"sessions": sessions, "single": single, "channels": {}, "phases": [], "stats": {},
              "map": {}, "kpis": {}, "closed_loop": None, "duration": 0, "start": None, "end": None}
    total = {"b1": [], "b2": []}
    phase_samples = {}
    trims = {key: [] for key in ("stft", "ltft", "stft_b2", "ltft_b2", "total_b1", "total_b2")}
    map_cells = {"b1": {}, "b2": {}}
    unmapped = {"b1": 0, "b2": 0}
    split_pairs = []          # per-moment B2 total minus B1 total, only where both banks have a value
    loop_total = loop_closed = 0
    fuel_grams = distance_km = 0.0
    with store.read() as db:
        for session in sessions:
            info = db.execute("SELECT started, ended FROM sessions WHERE id=?", (session,)).fetchone()
            if info is None:
                raise ValueError("No such session")
            ecu = store.engine(db, session, segment) or PRIMARY_ECU
            lower = upper = None
            if segment is not None and single:
                part = db.execute("SELECT started, ended FROM segments WHERE id=? AND session=?",
                                  (segment, session)).fetchone()
                if part is None:
                    raise ValueError("Segment does not belong to the session")
                lower, upper = part["started"], part["ended"]
            data = _series(db, session, ecu, TREND_KEYS, lower, upper)
            look = {key: _Lookup(points) for key, points in data.items()}
            stamps = sorted({p[0] for key in ("stft", "stft_b2", "rpm") for p in data[key]})
            if not stamps:
                continue
            start = stamps[0]
            result["start"] = start if result["start"] is None else min(result["start"], start)
            result["end"] = stamps[-1] if result["end"] is None else max(result["end"], stamps[-1])
            result["duration"] += stamps[-1] - stamps[0]
            has_speed = bool(look["speed"])
            phase_of = {}
            if look["rpm"]:
                phase_times = [p[0] for p in look["rpm"].points]
                phases = [_phase(t, look["rpm"], look["speed"], has_speed) for t in phase_times]
                phase_of = dict(zip(phase_times, phases))
                if single:
                    result["phases"] = [band | {"start": band["start"]-start, "end": band["end"]-start}
                                        for band in _bands(phase_times, phases)]
            rpm_times = sorted(phase_of)

            def phase_at(t):
                i = bisect_right(rpm_times, t) - 1
                if i < 0 or t - rpm_times[i] > HOLD:
                    return None
                return phase_of[rpm_times[i]]

            # Total trim per bank at each STFT sample (STFT + LTFT held within HOLD seconds).
            for bank, (s_key, l_key) in (("b1", ("stft", "ltft")), ("b2", ("stft_b2", "ltft_b2"))):
                for t, s, _ in look[s_key].points:
                    phase = phase_at(t)
                    trims[s_key].append((phase, s))
                    l = look[l_key](t)
                    if l is None:
                        continue
                    value = s + l
                    total[bank].append((t - start, value))
                    trims[f"total_{bank}"].append((phase, value))
                    col, row = rpm_column(look["rpm"](t)), load_row(look["load"](t))
                    if col is not None and row is not None:
                        map_cells[bank].setdefault((row, col), []).append(value)
                    else:
                        unmapped[bank] += 1
                    if bank == "b2":
                        s1, l1 = look["stft"](t), look["ltft"](t)
                        if s1 is not None and l1 is not None:
                            split_pairs.append(value - (s1 + l1))
                for t, l, _ in look[l_key].points:
                    trims[l_key].append((phase_at(t), l))
            for _, value, _ in data["fuel_status"]:
                if isinstance(value, str):
                    loop_total += 1
                    loop_closed += value.startswith("Closed loop")
            # Fuel used (MAF, assumed stoichiometric gasoline) and distance (speed), only between paired samples.
            if look["maf"] and has_speed:
                points = look["maf"].points
                for (t0, maf, _), (t1, _, _) in zip(points, points[1:]):
                    dt = t1 - t0
                    v = look["speed"](t0)
                    if dt <= 0 or dt > HOLD or v is None:
                        continue
                    fuel_grams += maf / STOICH_AFR * dt
                    distance_km += v * dt / 3600
            if single:
                for key in ("stft", "ltft", "stft_b2", "ltft_b2", "o2_narrow", "o2_downstream", "lambda_v",
                            "rpm", "speed", "load"):
                    points = [(round(t - start, 2), v, x) for t, v, x in look[key].points]
                    if points:
                        result["channels"][key] = _decimate(points)
                for bank in ("b1", "b2"):
                    if total[bank]:
                        result["channels"][f"total_{bank}"] = _decimate([(round(t, 2), v, None) for t, v in total[bank]])
    for key, rows in trims.items():
        if not rows:
            continue
        values = [v for _, v in rows]
        entry = _stats(values)
        for phase in ("idle", "high idle", "cruise", "accel", "decel"):
            part = _stats([v for p, v in rows if p == phase])
            if part:
                entry[phase] = part["avg"]
                phase_samples[phase] = phase_samples.get(phase, 0) + part["n"]
        result["stats"][key] = entry
    result["map_info"] = {}
    for bank, cells in map_cells.items():
        if cells:
            result["map"][bank] = [[None if len(cells.get((r, c), [])) < 3 else
                                    {"avg": sum(cells[(r, c)])/len(cells[(r, c)]), "n": len(cells[(r, c)])}
                                    for c in range(len(RPM_BINS))] for r in range(len(LOAD_BINS))]
            result["map_info"][bank] = {
                "samples": sum(len(v) for v in cells.values()),
                "hidden": sum(len(v) for v in cells.values() if len(v) < 3),
                "unmapped": unmapped[bank]}
    tops = [100] + [edge for edge in LOAD_BINS[:-1]]
    result["map_axes"] = {"rpm": list(RPM_BINS), "load": list(LOAD_BINS),
                          "load_ranges": [[low, None if i == 0 else tops[i]] for i, low in enumerate(LOAD_BINS)]}
    result["closed_loop"] = (loop_closed / loop_total) if loop_total else None
    b1, b2 = result["stats"].get("total_b1"), result["stats"].get("total_b2")
    kpis = {}
    if b1:
        kpis["total_b1"] = {"value": b1["avg"], "n": b1["n"], "idle": b1.get("idle")}
    if b2:
        kpis["total_b2"] = {"value": b2["avg"], "n": b2["n"], "idle": b2.get("idle")}
    if b1 and b2:
        # Paired: B2 minus B1 at the same moments. The difference of two averages taken over
        # different sample sets would mix in when each bank happened to be polled.
        if split_pairs:
            kpis["bank_split"] = {"value": sum(split_pairs)/len(split_pairs), "n": len(split_pairs),
                                  "unpaired": b2["avg"] - b1["avg"]}
    miles = distance_km * 0.621371
    gallons = fuel_grams / GASOLINE_G_PER_GAL
    kpis["economy"] = ({"value": miles / gallons, "miles": miles, "gallons": gallons}
                       if miles >= 0.5 and gallons > 0 else
                       {"value": None, "miles": miles, "gallons": gallons,
                        "reason": "needs MAF and vehicle speed" if not fuel_grams and not distance_km else
                        "not enough distance driven (under 0.5 mi)"})
    result["kpis"] = kpis
    return result


def link_stats(store, session):
    """Adapter / link facts for the status strip, read from the recorded exchanges."""
    with store.read() as db:
        banner = db.execute("SELECT raw FROM exchanges WHERE session=? AND command='ATZ' AND status!='link_error' "
                            "ORDER BY id DESC LIMIT 1", (session,)).fetchone()
        rows = db.execute("SELECT sent, duration_ms FROM exchanges WHERE session=? AND command LIKE '01%' "
                          "AND status IN ('ok','partial') ORDER BY id DESC LIMIT 200", (session,)).fetchall()
        volts = db.execute("SELECT value FROM items WHERE session=? AND key='volts' AND kind='sample' "
                           "ORDER BY id DESC LIMIT 1", (session,)).fetchone()
    adapter = None
    if banner:
        text = bytes(banner["raw"]).decode("ascii", "replace").replace(">", " ").replace("\r", " ")
        words = text.removeprefix("OK").split()
        for i, word in enumerate(words):
            if word.upper().startswith(("ELM327", "STN", "OBDLINK")):
                adapter = " ".join(words[i:i+2])
                break
    rate = latency = None
    if len(rows) >= 2:
        span = rows[0]["sent"] - rows[-1]["sent"]
        rate = (len(rows) - 1) / span if span > 0 else None
        latency = median(r["duration_ms"] for r in rows)
    return {"adapter": adapter, "rate": rate, "latency": latency,
            "volts": json.loads(volts["value"]) if volts else None, "now": time.time()}
