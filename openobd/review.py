"""Full, read-only evidence bundle for the one-click Claude diagnostic review.

Everything here reads the evidence database through its read-only connection. Nothing is sent to an
adapter or vehicle. The bundle keeps every data type (identity, codes, freeze frame, readiness, Mode 06,
live signals, exercises, events, raw exchanges) and shrinks detail per section for large sessions instead
of dropping a section.
"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import math
import re

from .explain import DTC_STATUS, decoded_codes, ecu_role, explain_exchange, request_meaning, summarize_codes
from .protocol import SIGNALS
from .store import decode_row, raw_row
from .vehicles import PROFILES, applied_profile

LIMIT = 110_000          # characters; passed on stdin, well under pipe and context limits
BAD = ("incomplete", "unparsed", "link_error", "adapter_error", "negative", "partial")
def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if ts else "—"


def num(value, digits=2):
    if isinstance(value, float):
        return f"{value:.{digits}f}".rstrip("0").rstrip(".") if not value.is_integer() else str(int(value))
    return str(value)


def load_symptoms(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def symptoms_for(path, profile_id):
    saved = load_symptoms(path) if path else {}
    entry = saved.get(profile_id)
    if isinstance(entry, dict) and isinstance(entry.get("text"), str):
        return entry["text"], entry.get("updated")
    return "", None


def profile_by_label(label):
    return next((p for p in PROFILES.values() if p["label"] == label), PROFILES["auto"])


def case_profile_id(info):
    """Profile id the operator's complaint is filed under for this recording (None when unknown)."""
    profile = profile_by_label(info["profile"])
    matched = (info.get("vehicle") or {}).get("matched_profile")
    if profile["id"] != "auto":
        return profile["id"]
    return (matched or {}).get("id") or "auto"


def section_identity(info, symptoms_path):
    vehicle = info["vehicle"]
    profile = profile_by_label(info["profile"])
    roles = applied_profile(vehicle)
    lines = ["## 1. Vehicle identity and profile"]
    lines.append(f"- Selected profile: {info['profile']} (id `{profile['id']}`)")
    for obs in vehicle.get("observations", []):
        lines.append(f"- VIN reported by ECU {obs['ecu']} ({ecu_role(obs['ecu'], roles)}): `{obs['vin']}`")
    if not vehicle.get("observations"):
        lines.append("- No VIN was read in this session (Mode 09 PID 02 absent or failed).")
    lines.append(f"- VIN make hint (offline WMI): {vehicle.get('make_hint') or 'unknown'}")
    if vehicle.get("details"):
        lines.append(f"- Saved VIN lookup: {json.dumps(vehicle['details'], ensure_ascii=False)}")
    matched = vehicle.get("matched_profile")
    lines.append(f"- Profile matched by VIN: {matched['label'] if matched else 'none of the bundled profiles'}")
    lines.append(f"- Profile/VIN mismatch flagged by the app: {'YES' if vehicle.get('profile_mismatch') else 'no'}")
    lines.append(f"- Conflicting VINs between modules: {'YES' if vehicle.get('conflicting_vins') else 'no'}")
    for warning in vehicle.get("warnings", []):
        lines.append(f"- App warning: {warning}")
    discovery = info.get("discovery") or {}
    if discovery:
        lines.append(f"- Link: ISO 15765-4 CAN {discovery.get('can_bits')}-bit; dashboard engine ECU {discovery.get('engine_ecu')}")
        for ecu, pids in (discovery.get("responders") or {}).items():
            lines.append(f"  - Responder {ecu} ({ecu_role(ecu, roles)}): {len(pids)} Mode 01 PIDs advertised: "
                         + " ".join(f"{p:02X}" for p in pids))
    # Operator symptoms, filed per vehicle profile ("auto" = standard OBD-II).
    case_id = case_profile_id(info)
    vin_known = bool(vehicle.get("vin"))
    case_make = PROFILES.get(case_id, {}).get("make") if case_id else None
    vin_matches_case = bool(vin_known and case_id and not vehicle.get("profile_mismatch") and (
        (matched and matched.get("id") == case_id) or (case_make and vehicle.get("make_hint") == case_make)))
    lines.append("\n## 2. Reported symptoms (operator complaint)")
    if case_id:
        text, updated = symptoms_for(symptoms_path, case_id)
        label = PROFILES.get(case_id, {}).get("label", case_id)
        lines.append(f"- Complaint on file for profile '{label}'" + (f" (edited {utc(updated)})" if updated else "") + ":")
        lines.append(f"  > {text or '(no complaint entered)'}")
        if case_id == "auto":
            lines.append("- APPLICABILITY: operator-entered symptoms for this vehicle (standard OBD-II, no vehicle-specific profile).")
        elif vin_known and not vin_matches_case:
            lines.append("- **APPLICABILITY: DO NOT APPLY.** The VIN this car reported does not belong to the profile's vehicle. "
                         "These symptoms describe a different vehicle and must not be related to this session's data.")
        elif not vin_known:
            lines.append("- APPLICABILITY: UNVERIFIED. No VIN was read, so it is not confirmed this capture is the complaint vehicle.")
        else:
            lines.append("- APPLICABILITY: APPLIES. The reported VIN matches this profile's vehicle.")
    else:
        lines.append("- No complaint is on file for this vehicle.")
    return lines


def scan_items(db, scan_id):
    return [decode_row(r, "value") for r in db.execute(
        "SELECT i.id,i.exchange,i.ts,i.kind,i.key,i.ecu,i.value FROM exchanges e JOIN items i ON i.exchange=e.id "
        "WHERE e.scan=? ORDER BY i.id", (scan_id,))]


def describe_scan(scan, items, full, profile=None):
    lines = [f"### Snapshot #{scan['id']} · {utc(scan['started'])} · status {scan['status']}"]
    codes = decoded_codes(items, profile)
    summary = summarize_codes(codes)
    if summary["kind"] == "no_response":
        lines.append(summary["headline"])
    elif summary["kind"] == "all_clear":
        lines.append(summary["headline"] + ".")
        lines.append("Raw empty replies: " + "; ".join(
            f"{item['status']} `{item['reply']}` #{', #'.join(map(str, item['exchanges']))} ({', '.join(item['ecus'])})"
            for item in summary["details"]))
    else:
        lines.append("Trouble codes (only statuses that have an actual code):")
        for row in summary["codes"]:
            meaning = row.get("meaning") or row.get("note") or "meaning unknown"
            lines.append(f"- {row['code']} · {row['status']} ({DTC_STATUS.get(row['status'], '')}) · {meaning} · "
                         f"{row['ecu']} {row['ecu_role']} · exchange #{row['exchange']}")
        if summary["empty_note"]:
            lines.append(summary["empty_note"] + ".")
            lines.append("Raw empty replies: " + "; ".join(
                f"{item['status']} `{item['reply']}` #{', #'.join(map(str, item['exchanges']))} ({', '.join(item['ecus'])})"
                for item in summary["details"]))
    freeze = [i for i in items if i["kind"] == "freeze"]
    lines.append("Freeze frame (record 0):" if freeze else "Freeze frame: no decoded data.")
    for item in freeze if full else freeze[:6]:
        if item["key"] == "trigger" and not item["value"]:
            lines.append(f"- {item['ecu']}: trigger code 0000 = no freeze frame stored · #{item['exchange']}")
            continue
        signal = SIGNALS.get(item["key"])
        lines.append(f"- {signal.title if signal else item['key']}: {item['value']} {signal.unit if signal else ''} · {item['ecu']} · #{item['exchange']}")
    for item in [i for i in items if i["kind"] == "readiness"]:
        monitors = item["value"].get("monitors", {})
        if item["key"] == "since_clear":
            lines.append(f"Readiness since codes cleared (PID 01) · {item['ecu']} · #{item['exchange']}: MIL "
                         f"{'ON' if item['value'].get('mil') else 'OFF'}, {item['value'].get('dtc_count')} confirmed emission DTC(s); "
                         + "; ".join(f"{('EGR and/or VVT' if k == 'EGR/VVT' else k)}={v}" for k, v in monitors.items()))
        else:
            lines.append(f"Readiness this drive cycle (PID 41) · {item['ecu']} · #{item['exchange']}: "
                         + "; ".join(f"{('EGR and/or VVT' if k == 'EGR/VVT' else k)}="
                                     f"{'not enabled' if not v.get('enabled') else 'complete' if v.get('complete') else 'not complete'}"
                                     for k, v in monitors.items()))
    mode06 = [i for i in items if i["kind"] == "mode06"]
    misfire = defaultdict(dict)
    others = []
    for item in mode06:
        value = dict(item["value"])
        mid = int(value["mid"], 16)
        if "cylinder" not in value and 0xA1 <= mid <= 0xAD and value.get("tid") in ("0B", "0C"):
            # Captured by 0.1.7, which did not label MID A1; same J1979 meaning.
            value["cylinder"] = "all" if mid == 0xA1 else mid-0xA1
            value.setdefault("value", value.get("value_raw"))
            value.setdefault("max", value.get("max_raw"))
            value.setdefault("min", value.get("min_raw"))
        if "cylinder" in value:
            misfire[(item["ecu"], value["mid"], value["cylinder"])][value["tid"]] = (value, item["exchange"])
        else:
            others.append(item)
    if misfire:
        lines.append("Mode 06 misfire (MID A1 = all cylinders, A2.. = cylinder 1..; TID 0B = 10-cycle weighted average, 0C = current/last cycle):")
        for (ecu, mid, cyl), tids in sorted(misfire.items(), key=lambda kv: (kv[0][0], kv[0][1])):
            parts = []
            for tid, label in (("0B", "10-cycle avg"), ("0C", "current")):
                if tid in tids:
                    value, exchange = tids[tid]
                    limit = "no limit reported (placeholder 0xFFFF)" if value.get("limit_placeholder") or value.get("max") == 65535 \
                        else f"limit {value.get('min')}–{value.get('max')}"
                    parts.append(f"{label} {value.get('value', value.get('value_raw'))} ({limit}) #{exchange}")
            lines.append(f"- {ecu} MID {mid} {'all cylinders' if cyl == 'all' else f'cylinder {cyl}'}: " + "; ".join(parts))
    elif mode06:
        lines.append("Mode 06 misfire: no misfire MIDs (A1–AD) in this snapshot.")
    else:
        lines.append("Mode 06: no monitor results decoded in this snapshot.")
    shown = others if full else others[:25]
    for item in shown:
        v = item["value"]
        if "value" in v:
            limit = "no limit reported (placeholder)" if v.get("max") == 65535 else f"{v.get('min')}…{v.get('max')}"
            lines.append(f"- Mode 06 {item['ecu']} MID {v['mid']} TID {v['tid']}: {v['value']} {v.get('unit', '')} (limits {limit}) {v.get('status', '')} #{item['exchange']}")
        else:
            lines.append(f"- Mode 06 {item['ecu']} MID {v['mid']} TID {v['tid']}: raw {v['value_raw']} (raw limits {v['min_raw']}…{v['max_raw']}, scaling {v['scaling_id']} not decoded) #{item['exchange']}")
    if len(others) > len(shown):
        lines.append(f"- … {len(others)-len(shown)} more non-misfire Mode 06 results (all within the same snapshot; use get_scan kind mode06).")
    for item in [i for i in items if i["kind"] == "info"]:
        lines.append(f"Mode 09 {item['key']} · {item['ecu']} ({ecu_role(item['ecu'], profile)}): {', '.join(map(str, item['value']))} · #{item['exchange']}")
    return lines


def section_snapshots(db, session, level, profile=None):
    scans = [dict(r) for r in db.execute("SELECT * FROM scans WHERE session=? ORDER BY id", (session,))]
    lines = ["\n## 3. Diagnostic snapshots (codes, freeze frame, readiness, Mode 06, Mode 09)"]
    if not scans:
        return lines + ["No diagnostic snapshot was captured in this session."]
    lines.append(f"{len(scans)} snapshot(s). The latest is shown in full"
                 + ("; earlier ones are summarized." if len(scans) > 1 else "."))
    for index, scan in enumerate(reversed(scans)):
        items = scan_items(db, scan["id"])
        if index == 0:
            lines += describe_scan(scan, items, full=level < 2, profile=profile)
        elif index < (6 if level == 0 else 3 if level == 1 else 1):
            lines += describe_scan(scan, items, full=False, profile=profile)
        else:
            codes = [r for r in decoded_codes(items, profile) if r["code"]]
            lines.append(f"- Snapshot #{scan['id']} {utc(scan['started'])}: codes "
                         + (", ".join(f"{r['code']}({r['status']})" for r in codes) or "none reported"))
    return lines


def trend(points):
    if len(points) < 3:
        return None
    t0 = points[0][0]
    xs = [(t-t0)/60 for t, _ in points]
    ys = [v for _, v in points]
    mx, my = sum(xs)/len(xs), sum(ys)/len(ys)
    sxx = sum((x-mx)**2 for x in xs)
    return None if sxx == 0 else sum((x-mx)*(y-my) for x, y in zip(xs, ys))/sxx


def section_signals(db, info, level):
    session, start = info["id"], info["started"]
    rows = db.execute("SELECT ecu,key,ts,value,exchange,segment FROM items WHERE session=? AND kind='sample' ORDER BY ecu,key,ts",
                      (session,)).fetchall()
    lines = ["\n## 4. Live data (every recorded signal, per responder)",
             "Columns: n · min · mean · max · first→last · trend per minute (linear) · stdev · "
             "downsampled bucket means across the session (time in seconds from session start). Exchange IDs are for min and max."]
    series = defaultdict(list)
    text_values = defaultdict(Counter)
    for row in rows:
        value = json.loads(row["value"])
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            series[(row["ecu"], row["key"])].append((row["ts"], float(value), row["exchange"]))
        else:
            text_values[(row["ecu"], row["key"])][str(value)] += 1
    if not series and not text_values:
        return lines + ["No live samples were recorded."]
    buckets = (12, 8, 5, 0)[min(level, 3)]
    priority = ("stft", "ltft", "stft_b2", "ltft_b2", "rpm", "coolant", "volts", "rail_gauge", "rail_abs", "load", "maf",
                "map", "spark", "o2_b1s1", "o2_b1s2", "throttle", "iat", "lambda_cmd", "lambda_i")
    ordered = sorted(series, key=lambda k: (k[0], priority.index(k[1]) if k[1] in priority else 99, k[1]))
    for key in ordered:
        points = series[key]
        values = [v for _, v, _ in points]
        lo = min(points, key=lambda p: p[1])
        hi = max(points, key=lambda p: p[1])
        mean = sum(values)/len(values)
        sd = math.sqrt(sum((v-mean)**2 for v in values)/(len(values)-1)) if len(values) > 1 else 0
        slope = trend([(t, v) for t, v, _ in points])
        signal = SIGNALS.get(key[1])
        unit = signal.unit if signal else ""
        title = signal.title if signal else key[1]
        line = (f"- {key[0]} {title} [{key[1]}] ({unit}): n={len(values)} · min {num(lo[1])} (#{lo[2]}, +{lo[0]-start:.0f}s) · "
                f"mean {num(mean)} · max {num(hi[1])} (#{hi[2]}, +{hi[0]-start:.0f}s) · {num(values[0])}→{num(values[-1])} · "
                f"trend {num(slope, 3) if slope is not None else 'n/a'}/min · sd {num(sd)}")
        if buckets and len(points) > buckets:
            size = len(points)/buckets
            means = []
            for b in range(buckets):
                chunk = points[int(b*size):int((b+1)*size)] or points[-1:]
                means.append(f"+{chunk[0][0]-start:.0f}s:{num(sum(p[1] for p in chunk)/len(chunk))}")
            line += " · " + " ".join(means)
        lines.append(line)
    for key, counts in sorted(text_values.items()):
        signal = SIGNALS.get(key[1])
        lines.append(f"- {key[0]} {signal.title if signal else key[1]}: " + "; ".join(f"'{v}' ×{n}" for v, n in counts.most_common(6)))
    return lines


def section_events(db, session, level):
    events = [decode_row(r, "body") for r in db.execute("SELECT * FROM events WHERE session=? ORDER BY id", (session,))]
    lines = ["\n## 5. Operator notes, exercises and events"]
    if not events:
        return lines + ["No events."]
    counts = Counter(e["kind"] for e in events)
    lines.append("Event counts: " + ", ".join(f"{k} {n}" for k, n in counts.items()))
    cap = (120, 60, 30, 15)[min(level, 3)]
    shown = 0
    for event in events:
        body, kind = event["body"], event["kind"]
        if kind == "pid_discovery":
            continue
        if kind == "exercise_result":
            result = dict(body.get("result") or {})
            text = f"exercise '{body.get('title')}' {body.get('status')} ({body.get('source')}): {json.dumps(result, ensure_ascii=False)[:1500]}"
        elif kind == "richtrim_step":
            text = (f"rich-trim step {body.get('num')} '{body.get('title')}' {body.get('status')}: "
                    f"{(body.get('result') or {}).get('verdict_code')} (details in section 5b)")
        elif kind == "richtrim_result":
            text = f"rich-trim suite {body.get('status')} (full results and ranked causes in section 5b)"
        elif kind in ("note", "external_result"):
            text = f"{kind}: {json.dumps(body, ensure_ascii=False)[:1200]}"
        else:
            text = f"{kind}: {json.dumps(body, ensure_ascii=False)[:300]}"
        if shown < cap or kind in ("note", "external_result", "exercise_result", "richtrim_step", "richtrim_result"):
            lines.append(f"- #{event['id']} {utc(event['ts'])} seg {event['segment']}: {text}")
            shown += 1
    if shown < len(events) - counts.get("pid_discovery", 0):
        lines.append(f"- … {len(events) - counts.get('pid_discovery', 0) - shown} routine events omitted (counts above; use get_events).")
    return lines


def section_rich_trim(db, session):
    rows = [decode_row(r, "body") for r in db.execute(
        "SELECT * FROM events WHERE session=? AND kind='richtrim_result' ORDER BY id DESC LIMIT 6", (session,))]
    lines = ["\n## 5b. Rich running / negative fuel trim guided tests"]
    if not rows:
        return lines + ["No rich-trim guided test has been run in this session."]
    latest = rows[0]
    lines.append(f"Latest run finished {utc(latest['ts'])}; {len(rows)} run(s) recorded in this session. Read-only Mode 01/06 "
                 "readings taken by the app while the operator did each physical step. Cite these values; thresholds are the "
                 "app's heuristics, not manufacturer limits.")
    lines.append(latest["body"].get("markdown") or "(no summary text)")
    return lines


def section_exchanges(db, session, level, profile=None):
    stats = db.execute("SELECT command,status,count(*) n,avg(duration_ms) ms,min(id) first,max(id) last FROM exchanges "
                       "WHERE session=? GROUP BY command,status ORDER BY command,status", (session,)).fetchall()
    lines = ["\n## 6. Raw exchanges (decoded)"]
    total = sum(r["n"] for r in stats)
    if not total:
        return lines + ["No exchanges recorded."]
    lines.append(f"{total} exchanges. Per request and result: command · meaning · status ×count · avg ms · exchange id range")
    for row in stats:
        lines.append(f"- `{row['command']}` · {request_meaning(row['command'])} · {row['status']} ×{row['n']} · "
                     f"{row['ms']:.0f} ms · #{row['first']}–#{row['last']}")
    placeholders = ",".join("?" for _ in BAD)
    bad = db.execute(f"SELECT * FROM exchanges WHERE session=? AND status IN ({placeholders}) ORDER BY id",
                     (session, *BAD)).fetchall()
    lines.append(f"\nProblem replies (incomplete / garbled / refused / link errors): {len(bad)}")
    cap = (80, 40, 20, 10)[min(level, 3)]
    per = Counter()
    for row in bad:
        key = (row["command"], row["status"])
        per[key] += 1
        if per[key] > max(2, cap // 10) or sum(per.values()) > cap:
            continue
        entry = raw_row(row)
        text = re.sub(r"\s+", " ", entry["raw_text"].replace(">", " ")).strip()[:400]
        lines.append(f"- #{row['id']} {utc(row['received'])} `{row['command']}` {row['status']}: {row['detail'] or ''} · raw `{text}`")
    if len(bad) > sum(min(n, max(2, cap // 10)) for n in per.values()):
        lines.append("- … more problem replies of the same kinds (see the counts table above).")
    # One fully decoded example per distinct OBD request (latest good reply), so the raw bytes are visible.
    examples = db.execute("SELECT max(id) id FROM exchanges WHERE session=? AND status='ok' AND command NOT LIKE 'AT%' "
                          "GROUP BY command ORDER BY command", (session,)).fetchall()
    cap = (80, 45, 25, 12)[min(level, 3)]
    lines.append(f"\nDecoded examples, one per distinct request ({min(cap, len(examples))} of {len(examples)}):")
    for row in examples[:cap]:
        entry = db.execute("SELECT * FROM exchanges WHERE id=?", (row["id"],)).fetchone()
        exchange = raw_row(entry)
        exchange["items"] = [decode_row(r, "value") for r in db.execute("SELECT * FROM items WHERE exchange=? ORDER BY id", (row["id"],))]
        explain = explain_exchange(exchange, profile)
        parts = [f"- #{row['id']} `{exchange['command']}` · {explain['request']}"]
        for responder in explain.get("responders", []):
            decoded = "; ".join(responder["decoded"])[:500]
            parts.append(f"  - {responder['ecu']} ({responder['role']}): `{responder['payload_hex'][:120]}` → {decoded or 'nothing decoded'}")
        if explain.get("issues"):
            parts.append(f"  - ISO-TP issues: {'; '.join(explain['issues'])}")
        lines += parts
    adapter = db.execute("SELECT id,command,status,raw FROM exchanges WHERE session=? AND command LIKE 'AT%' ORDER BY id LIMIT 12",
                         (session,)).fetchall()
    if adapter:
        lines.append("\nAdapter setup:")
        for row in adapter:
            reply = re.sub(r"\s+", " ", bytes(row["raw"]).decode("ascii", "replace").replace(">", " ")).strip()[:120]
            lines.append(f"- #{row['id']} `{row['command']}` → `{reply}` ({row['status']})")
    return lines


def bundle(store, session, symptoms_path=None):
    info = store.session(session)
    head = [f"# OpenOBD evidence bundle · session #{session}",
            f"Name: {info['name']} · mode: {info['mode']}"
            + f" · source: {info['source']} · recorded {utc(info['started'])} to {utc(info['ended']) if info['ended'] else 'still running'}",
            "Segments: " + "; ".join(f"#{s['id']} {s['name']} {utc(s['started'])}" for s in info["segments"]),
            "Every value below comes from the read-only evidence database. Exchange IDs (#n) identify the raw request/reply."]
    for level in range(4):
        with store.read() as db:
            profile = applied_profile(info.get("vehicle"))
            parts = head + section_identity(info, symptoms_path) + section_snapshots(db, session, level, profile) \
                + section_signals(db, info, level) + section_events(db, session, level) + section_rich_trim(db, session) \
                + section_exchanges(db, session, level, profile)
        text = "\n".join(parts)
        if len(text) <= LIMIT:
            return text
    # Last resort: keep every section header by trimming each section proportionally.
    sections = text.split("\n## ")
    share = LIMIT // len(sections)
    return "\n## ".join(s if len(s) <= share else s[:share] + "\n… (section shortened for size; use the evidence tools for the rest)"
                        for s in sections)
