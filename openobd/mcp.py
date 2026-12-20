"""A narrow Model Context Protocol stdio server for diagnostic evidence."""

from pathlib import Path
import importlib.util
import json
import os
import sys
import time

if __package__ in (None, ""):
    # The outer CLI sandbox can read this package but cannot list its parent.
    package = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location("openobd", package/"__init__.py",
                                                  submodule_search_locations=[str(package)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["openobd"] = module
    spec.loader.exec_module(module)

from openobd import VERSION
from openobd.protocol import SIGNALS
from openobd.sandbox import confine
from openobd.store import Evidence, encode
from openobd.explain import decoded_codes, dtc_meaning, ecu_role, explain_exchange, request_meaning
from openobd.vehicles import applied_profile


REFERENCE = Path(__file__).with_name("reference")
REFERENCES = {
    "coverage": "Protocol coverage and limitations",
    "workflow": "Capture and component verification",
}


def schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


ID = {"type": "integer", "minimum": 1}
TOOLS = {
    "list_sessions": ("List local sessions: ELM327 vehicle capture or external notes.",
                      schema({})),
    "get_session": ("Get one session, ignition segments, ECU identity (if reported), latest readings, "
                    "scan inventory, VIN/profile warnings, and recent logged evidence. Times are Unix UTC seconds.",
                    schema({"session": ID}, ("session",))),
    "get_scan": ("Read DTCs, freeze frame, readiness, vehicle info or Mode 06 monitor results per ECU. "
                 "An absent result is not a zero or pass. Page using next_after.",
                 schema({"session": ID, "scan": ID, "kind": {"enum": [
                     "dtc", "freeze", "readiness", "info", "mode06", "support"]},
                     "after": {"type": "integer", "minimum": 0}}, ("session",))),
    "get_series": ("Read an extremum-preserving sample trend for an ECU and time window. "
                   "Choose a segment to align elapsed seconds across ignition cycles; each sample provides its "
                   "raw exchange ID. Requests are sequential, not synchronized.",
                   schema({"session": ID, "segment": ID,
                           "keys": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 6},
                           "seconds": {"type": "integer", "minimum": 1, "maximum": 3600},
                           "start": {"type": "number", "minimum": 0}, "end": {"type": "number", "minimum": 0},
                           "ecu": {"type": "string", "pattern": "^(7E[8-F]|18DAF1[0-9A-F]{2})$"}}, ("session", "keys"))),
    "get_exchange": ("Inspect an individual recorded request with its raw adapter bytes, decode and timestamps.",
                     schema({"exchange": ID}, ("exchange",))),
    "list_frames": ("Page through raw requests/replies and error statuses. Use after=0 for forward paging or "
                    "omit after for latest first; get_exchange for decoded values.",
                    schema({"session": ID, "after": {"type": "integer", "minimum": 0}}, ("session",))),
    "get_events": ("Read ignition markers, test authorizations/results, operator observations, and adapter errors.",
                    schema({"session": ID, "after": {"type": "integer", "minimum": 0}}, ("session",))),
    "get_codes": ("Decoded trouble codes for a snapshot: one row per code with its generic SAE meaning "
                  "(or 'unknown'/manufacturer-specific), status meaning (confirmed/pending/permanent), "
                  "responding ECU and its usual role, and the raw exchange ID. Explicit 'no codes' rows per module.",
                  schema({"session": ID, "scan": ID}, ("session",))),
    "lookup_code": ("Look up the bundled generic SAE J2012 description for one DTC such as P0302.",
                    schema({"code": {"type": "string", "pattern": "^[PCBU][0-3][0-9A-F]{3}$"}}, ("code",))),
    "explain_exchange": ("Plain-language decode of one recorded exchange: what was asked, each responder's "
                         "bytes and role, the formula and decoded values, and ISO-TP problems.",
                         schema({"exchange": ID}, ("exchange",))),
    "signal_summary": ("Count, min, max and mean of up to 12 catalog signals for one ECU across a session or "
                       "segment. Use before get_series to find what is worth trending.",
                       schema({"session": ID, "segment": ID,
                               "keys": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 12},
                               "ecu": {"type": "string", "pattern": "^(7E[8-F]|18DAF1[0-9A-F]{2})$"}},
                              ("session", "keys"))),
    "get_exercise_results": ("Results of guided read-only exercises (idle stability, misfire counter watch, "
                             "fuel trims idle vs 2500 rpm, oxygen sensor activity, warm-up) with their samples.",
                             schema({"session": ID}, ("session",))),
    "get_rich_trim_results": ("Results of the guided 'Rich running / negative fuel trim' test suite for a session: per-step "
                              "verdicts with cited raw values (baseline by load, crankcase vapor, purge, rail-pressure decay "
                              "curve, cold start, misfire counts, oil check, MAP steadiness with its achieved polling rate), the ranked likely causes with evidence for and "
                              "against each, and the list of steps that were not run. Read-only; the app runs the tests, not this tool.",
                              schema({"session": ID}, ("session",))),
    "get_reference": ("Read the bundled reference notes (coverage, workflow) or the signal catalog.",
                      schema({"topic": {"enum": [*REFERENCES, "signals"]}}, ("topic",))),
    "connection_diag": ("Collect a redacted Bluetooth/ELM327 connection diagnostic bundle. Read-only. "
                        "Does not send vehicle commands or change the adapter.",
                        schema({})),
    "connection_fix": ("Run one allowlisted ELM327/Bluetooth connection repair. Allowed actions: "
                       "bt_power_on, bt_scan, bt_pair_connect, rfcomm_rebind, free_stale_port, "
                       "reconnect_handshake, restart_worker. Never clear codes, reset an ECU, or run a shell. "
                       "One action per call; inspect the result before the next.",
                       schema({
                           "action": {"enum": [
                               "bt_power_on", "bt_scan", "bt_pair_connect", "rfcomm_rebind",
                               "free_stale_port", "reconnect_handshake", "restart_worker"]},
                           "channel": {"type": "integer", "minimum": 1, "maximum": 2},
                           "protocol": {"enum": [0, 4, 5, 6, 7]},
                           "timeout": {"enum": [50, 100, 150]},
                           "headers": {"type": "boolean"},
                           "reason": {"type": "string", "pattern": r"^.{0,400}$"},
                       }, ("action",))),
}


def validate(fields, specification):
    if not isinstance(fields, dict) or set(fields) - specification["properties"].keys():
        raise ValueError("Unexpected tool parameters")
    if set(specification["required"]) - fields.keys():
        raise ValueError("Missing required tool parameters")
    for key, value in fields.items():
        rule = specification["properties"][key]
        typ = rule.get("type")
        if "enum" in rule and value not in rule["enum"]:
            raise ValueError(f"Invalid {key}")
        if typ == "integer" and type(value) is not int:
            raise ValueError(f"{key} must be an integer")
        if typ == "number" and type(value) not in (int, float):
            raise ValueError(f"{key} must be a number")
        if typ in ("integer", "number") and not rule.get("minimum", 0) <= value <= rule.get("maximum", 2**31-1):
            raise ValueError(f"{key} is out of range")
        if typ == "boolean" and type(value) is not bool:
            raise ValueError(f"{key} must be a boolean")
        if typ == "string":
            import re
            if not isinstance(value, str) or not re.fullmatch(rule["pattern"], value):
                raise ValueError(f"Invalid {key}")
        if typ == "array" and (not isinstance(value, list) or
                              not rule["minItems"] <= len(value) <= rule["maxItems"] or
                              any(not isinstance(v, str) for v in value)):
            raise ValueError(f"Invalid {key}")


def clipped(frame):
    for key in ("raw_text", "raw_base64"):
        if len(frame[key]) > 4096:
            frame[key] = frame[key][:4096]
            frame["raw_truncated"] = True
    return frame


def dispatch_repair(control, payload):
    if callable(control):
        return control(payload)
    if control:
        from openobd.connect_assist import mailbox_request
        return mailbox_request(control, payload)
    raise OSError("connection repair is only available while the OpenOBD workstation is running")


def call(store, name, fields, control=None):
    if name not in TOOLS:
        raise ValueError("Unknown evidence tool")
    validate(fields, TOOLS[name][1])
    if name == "connection_diag":
        reply = dispatch_repair(control, {"cmd": "diag"})
        if not isinstance(reply, dict) or not reply.get("ok"):
            raise OSError((reply or {}).get("error") if isinstance(reply, dict) else "connection_diag failed")
        return {"bundle": reply.get("bundle") or ""}
    if name == "connection_fix":
        from openobd.connect_assist import parse_action
        parsed = parse_action(fields)
        if not parsed["ok"]:
            raise ValueError(parsed["error"])
        reply = dispatch_repair(control, {"cmd": "fix", **fields})
        if not isinstance(reply, dict):
            raise OSError("connection_fix failed")
        if not reply.get("ok"):
            raise ValueError(reply.get("error") or "connection_fix rejected")
        return reply
    session = fields.get("session")
    if name == "list_sessions":
        return store.sessions()
    if name == "get_session":
        info = store.session(session)
        info["now"] = time.time()
        info["latest_engine_samples"] = store.latest(session, info["segments"][-1]["id"])
        info["recent_events"] = store.recent_events(session, 15)
        info["identity_scan"] = store.scans(session, kind="info")
        profile = applied_profile(info.get("vehicle"))
        info["responder_roles"] = {ecu: ecu_role(ecu, profile) for ecu in (info.get("discovery") or {}).get("responders", {})}
        return info
    if name == "get_scan":
        return store.scans(session, fields.get("scan"), fields.get("kind"), fields.get("after", 0), 55)
    if name == "get_series":
        return store.series(session, fields["keys"], fields.get("seconds", 120), fields.get("segment"),
                            fields.get("start"), fields.get("end"), buckets=55, ecu=fields.get("ecu"))
    if name == "get_exchange":
        return clipped(store.exchange(fields["exchange"]))
    if name == "list_frames":
        return [clipped(frame) for frame in store.raw(session, fields.get("after"), 10)]
    if name == "get_events":
        return store.timeline(session, fields.get("after", 0), 25)
    if name == "get_codes":
        scan = store.scans(session, fields.get("scan"), "dtc", 0, 200)
        if not scan:
            return {"codes": [], "note": "No diagnostic snapshot in this session"}
        session_info = store.session(session)
        return {"scan": scan["id"], "status": scan["status"],
                "codes": decoded_codes(scan["items"], applied_profile(session_info.get("vehicle")))}
    if name == "lookup_code":
        return dtc_meaning(fields["code"])
    if name == "explain_exchange":
        entry = store.exchange(fields["exchange"])
        return {"id": entry["id"], "session": entry["session"], "command": entry["command"],
                "status": entry["status"], "detail": entry["detail"],
                "explain": explain_exchange(entry, applied_profile(store.session(entry["session"]).get("vehicle")))}
    if name == "signal_summary":
        return store.signal_summary(session, fields["keys"], fields.get("segment"), fields.get("ecu"))
    if name == "get_exercise_results":
        results = store.events_of(session, "exercise_result", 10)
        for event in results:
            event["body"]["samples"] = {k: v[-120:] for k, v in event["body"].get("samples", {}).items()}
        return results
    if name == "get_rich_trim_results":
        runs = store.events_of(session, "richtrim_result", 3)
        if not runs:
            return {"note": "No rich-trim guided test has been run in this session", "runs": []}

        def shrink(value):
            if isinstance(value, list) and len(value) > 120 and all(isinstance(v, list) for v in value):
                step = len(value) / 120
                return [value[int(i*step)] for i in range(120)]
            if isinstance(value, dict):
                return {k: shrink(v) for k, v in value.items()}
            return value
        latest = dict(runs[0]["body"])
        return {"time": runs[0]["ts"], "latest": shrink(latest),
                "earlier_runs": [{"time": r["ts"], "status": r["body"].get("status"),
                                  "headline": (r["body"].get("summary") or {}).get("headline")} for r in runs[1:]]}
    topic = fields["topic"]
    if topic == "signals":
        return [signal.public() for signal in SIGNALS.values()]
    return {"title": REFERENCES[topic], "markdown": (REFERENCE/f"{topic}.md").read_text()}


def handle(store, request, control=None):
    method, params = request.get("method"), request.get("params") or {}
    if method == "initialize":
        accepted = {"2025-06-18", "2025-11-25"}
        version = params.get("protocolVersion")
        return {"protocolVersion": version if version in accepted else "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "OpenOBD Evidence", "version": VERSION},
                "instructions": "Evidence tools are read-only. connection_diag is read-only. "
                                "connection_fix may repair the ELM327/Bluetooth link only, never vehicle writes."}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": name, "description": desc, "inputSchema": spec,
                           "annotations": {"readOnlyHint": name != "connection_fix",
                                           "destructiveHint": False,
                                           "openWorldHint": False,
                                           "idempotentHint": name != "connection_fix"}}
                          for name, (desc, spec) in TOOLS.items()]}
    if method == "tools/call":
        try:
            result = call(store, params.get("name"), params.get("arguments", {}), control=control)
            return {"content": [{"type": "text", "text": encode(result)}], "isError": False}
        except (ValueError, KeyError, OSError) as error:
            return {"content": [{"type": "text", "text": str(error)}], "isError": True}
    raise LookupError("Method not implemented")


def serve(path, repair=None):
    store = Evidence(path)
    for line in sys.stdin.buffer:
        if len(line) > 96_000:
            return
        identifier = None
        try:
            message = json.loads(line)
            identifier = message.get("id")
            if "id" not in message:
                continue
            control = repair if repair and (Path(repair) / "ready").is_file() else None
            envelope = {"jsonrpc": "2.0", "id": identifier, "result": handle(store, message, control=control)}
        except LookupError as error:
            envelope = {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32601, "message": str(error)}}
        except (TypeError, AttributeError, ValueError):
            envelope = {"jsonrpc": "2.0", "id": identifier,
                        "error": {"code": -32600, "message": "Invalid request"}}
        except Exception:
            envelope = {"jsonrpc": "2.0", "id": identifier,
                        "error": {"code": -32603, "message": "Evidence store is temporarily unavailable"}}
        print(encode(envelope), flush=True)


if __name__ == "__main__":
    database = Path(sys.argv[1]).resolve()
    repair = database.parent / "repair"
    writes = (repair,) if repair.is_dir() else ()
    os.environ.clear()
    confine((Path(__file__).resolve().parent, database.parent), write_paths=writes)
    serve(database, repair=repair if repair.is_dir() else None)
