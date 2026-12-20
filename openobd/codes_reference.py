"""Likely causes and first checks for stored trouble codes, plus a short "worth a look" summary.

Everything comes from reference/dtc_causes.json, which cites its sources. Nothing is invented here:
* a vehicle-specific list is used only when the VIN-matched profile has an entry for that code;
* otherwise the general list is used and labelled as general;
* otherwise the code is reported as having no cause data.
Causes are shown in the order the source lists or tests them. That is not a failure-rate ranking.
"""
import json
from pathlib import Path

REFERENCE = Path(__file__).with_name("reference") / "dtc_causes.json"
_cache = None
NEAR = 0.10  # within 10% of an effective Mode 06 bound counts as "near the limit"
MONITOR_NAMES = {"Misfire": "Misfire", "Fuel system": "Fuel system", "Components": "Comprehensive components",
                 "Catalyst": "Catalyst", "EVAP": "EVAP", "Oxygen sensor": "Oxygen sensor",
                 "Oxygen sensor heater": "Oxygen sensor heater", "EGR/VVT": "EGR and/or VVT"}


def data():
    global _cache
    if _cache is None:
        _cache = json.loads(REFERENCE.read_text(encoding="utf-8"))
    return _cache


def _sources(ids):
    sources = data()["sources"]
    return [{"id": i, **sources[i]} for i in ids if i in sources]


def likely(code, profile=None):
    """Return {'tier': 'vehicle'|'generic'|'none', ...} for one code. `profile` must be the VIN-matched profile."""
    ref = data()
    profile_id = profile.get("id") if isinstance(profile, dict) else None
    vehicle = ref["vehicles"].get(profile_id) if profile_id else None
    entry = vehicle["codes"].get(code) if vehicle else None
    if entry:
        tier, label = "vehicle", vehicle["label"]
    else:
        entry = ref["generic"].get(code)
        tier, label = ("generic", None) if entry else ("none", None)
    if not entry:
        return {"tier": "none", "note": "No likely-cause list is bundled for this code. The meaning above comes from the "
                "code definition only; look up the manufacturer's procedure for it."}
    ids = list(entry["sources"]) + [c["src"] for c in entry["causes"] if c["src"] not in entry["sources"]]
    result = {"tier": tier, "causes": entry["causes"], "check": entry["check"], "note": entry.get("note"),
              "sources": _sources(dict.fromkeys(ids))}
    if tier == "vehicle":
        result["vehicle"] = label
        result["headline"] = f"Likely causes for a {label}"
    else:
        result["headline"] = "General likely causes (not specific to your vehicle)"
        if vehicle is not None:
            result["generic_reason"] = f"No {vehicle['label']} entry exists for this code, so the general list is shown."
        elif profile_id is None:
            result["generic_reason"] = "The car's VIN has not been matched to a vehicle profile, so only general causes are shown."
    return result


def with_causes(rows, profile=None):
    """Add a 'likely' block to every row that carries a real code."""
    return [r | {"likely": likely(r["code"], profile)} if r.get("code") else r for r in rows]


def _near(value, low, high):
    """True when value is outside, or within NEAR of, a real bound. 0 minimum and 0xFFFF maximum are placeholders.
    "Within NEAR" is 10% of the span between two real bounds, or 10% of the bound itself when only one is real."""
    if value is None:
        return False
    low = None if low in (None, 0) else low
    high = None if high in (None, 0xFFFF) else high
    span = high - low if low is not None and high is not None else None
    if high is not None and (value > high or value >= high - (span if span else abs(high)) * NEAR):
        return True
    if low is not None and (value < low or value <= low + (span if span else abs(low)) * NEAR):
        return True
    return False


def attention(items, codes, problems=(), profile=None, symptoms=None):
    """A short, factual 'nothing stored, but worth a look' list built only from this snapshot's real data."""
    present = [c for c in codes if c.get("code")]
    notes = []
    readiness = {}
    for item in items:
        if item["kind"] == "readiness":
            readiness.setdefault(item["ecu"], {})[item["key"]] = item
    for ecu, pair in readiness.items():
        since, cycle = pair.get("since_clear"), pair.get("this_cycle")
        if since:
            late = [MONITOR_NAMES.get(k, k) for k, v in since["value"].get("monitors", {}).items() if v != "Complete"]
            if late:
                notes.append({"level": "watch", "title": f"Monitors not complete since codes were cleared ({ecu})",
                              "detail": ", ".join(late) + ". This usually means the codes or battery were cleared recently, "
                              "or the car has not been driven enough since. Emissions checks may not be ready."})
        if cycle:
            todo = [MONITOR_NAMES.get(k, k) for k, v in cycle["value"].get("monitors", {}).items() if v.get("enabled") and not v.get("complete")]
            if todo:
                notes.append({"level": "info", "title": f"Monitors still to run this drive cycle ({ecu})",
                              "detail": ", ".join(todo) + ". Expected after a short drive or idle only; catalyst, EVAP, oxygen "
                              "sensor and EGR/VVT monitors need a longer drive. Not a fault by itself."})
        if since and since["value"].get("mil"):
            notes.append({"level": "watch", "title": f"Check-engine light is commanded ON ({ecu})",
                          "detail": "Yet no code was returned in this snapshot. Read the codes again."})
    near = []
    for item in items:
        if item["kind"] != "mode06":
            continue
        v = item["value"]
        raw = "value" not in v
        value = v.get("value_raw") if raw else v.get("value")
        low, high = (v.get("min_raw"), v.get("max_raw")) if raw else (v.get("min"), v.get("max"))
        if v.get("limit_placeholder"):
            high = None if high == 0xFFFF else high
        if isinstance(value, (int, float)) and _near(value, low, high):
            near.append(f"MID {v.get('mid')} TID {v.get('tid')} on {item['ecu']}: {value} against {low} to {high}")
    if near:
        notes.append({"level": "watch", "title": "Mode 06 results at or near their limits",
                      "detail": "; ".join(near[:6]) + ". These are the ECU's own limits; a value near one can be an early warning."})
    if problems:
        notes.append({"level": "watch", "title": f"{len(problems)} incomplete or unreadable replies in this snapshot",
                      "detail": "Commands: " + ", ".join(sorted({p['command'] for p in problems})[:10]) +
                      ". A missing reply is not a normal result; those items were not checked."})
    if symptoms and not present:
        notes.append({"level": "info", "title": "Reported symptoms",
                      "detail": "You reported: " + symptoms.strip()[:240] + ". A clean code scan does not rule these out; "
                      "intermittent faults often do not store a code."})
    return notes
