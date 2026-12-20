"""Loopback operator console. The assistant deliberately has no HTTP client."""

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from urllib.parse import parse_qs, urlsplit
import json
import logging
import math
import os
import sqlite3
import time

from . import VERSION
from .review import bundle as review_bundle, symptoms_for, load_symptoms, case_profile_id
from . import richtrim
from .bluez import Bluetooth, local_addresses
from .capture import Capture, serial_devices, text
from .exercises import EXERCISES, catalog as exercise_catalog
from .codes_reference import attention, with_causes
from .explain import decoded_codes, explain_exchange, request_meaning
from .mcp import REFERENCE, REFERENCES
from .protocol import SIGNALS, SIGNAL_PIDS
from .store import Store, encode
from .terminal import ASSISTANT_TASKS, Terminal
from .trends import analyze, link_stats
from .vehicles import PROFILES, applied_profile, decode_vpic
from .connect_assist import ConnectionFixer, RepairMailbox, ask_with_terminal, claude_status, ensure_repair_dir


SITE = Path(__file__).with_name("site")
ASSETS = {
    "/style.css": "text/css", "/theme-boot.js": "text/javascript", "/app.js": "text/javascript", "/terminal.js": "text/javascript",
    "/icon.svg": "image/svg+xml", "/vendor/xterm.css": "text/css", "/vendor/xterm.js": "text/javascript",
    "/vendor/addon-fit.js": "text/javascript", "/fonts/inter-latin.woff2": "font/woff2",
    "/fonts/jetbrains-mono-latin.woff2": "font/woff2", "/fonts/space-grotesk-latin.woff2": "font/woff2",
}
# Manufacturer-specific (Mode 22) fuel rail pressure: deliberately disabled, because such
# identifiers differ between makers. Standard Mode 01 PID 23 is polled whenever the ECU
# advertises it.
def reviews_file(store):
    return Path(store.path).parent/"reviews.json"


def load_reviews(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_review(path, session, answer):
    """Keep the latest completed Claude review per session beside the evidence DB (not in the release)."""
    data = load_reviews(path)
    data[str(session)] = {"text": answer, "time": time.time()}
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data))
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def review_summary(text):
    """First substantive paragraph of a review (the 'short version'), as plain text."""
    lines, block = text.splitlines(), []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if block:
                break
            continue
        if stripped.startswith(("#", "|", "```", "---")):
            if block:
                break
            continue
        block.append(stripped.lstrip("> ").lstrip("-* "))
    summary = " ".join(block)
    for mark in ("**", "`", "__"):
        summary = summary.replace(mark, "")
    return summary[:600]


def range_sessions(store, session, days):
    """Sessions from the same ECU-reported VIN within `days` before the selected session ended."""
    info = store.session(session)
    vin = info["vehicle"]["vin"]
    if not vin or info["vehicle"]["conflicting_vins"]:
        return []
    end = info["ended"] or time.time()
    chosen = []
    for row in store.sessions(150):
        if row["started"] < end - days*86400 or row["started"] > end:
            continue
        other = store.session(row["id"])
        if other["vehicle"]["vin"] == vin and not other["vehicle"]["conflicting_vins"]:
            chosen.append(row["id"])
    return sorted(chosen)


def symptoms_file(store):
    return Path(store.path).parent/"symptoms.json"


def save_symptoms(path, profile, complaint):
    """Operator complaint per vehicle profile, kept beside the evidence database (not in the release)."""
    data = load_symptoms(path)
    data[profile] = {"text": complaint, "updated": time.time()}
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


ENHANCED_FUEL_PRESSURE = {
    "enabled": False,
    "reason": ("Manufacturer-specific Mode 22 identifiers differ between makers and are not enabled. "
               "Standard PID 23 (fuel rail gauge pressure, direct injection) is used when the ECU advertises it."),
    "sources": [],
}
LABELS = ("Flashing MIL observed", "Rough operation", "Ignition off", "Ignition on",
          "Cold start", "Warm idle", "Condition changed", "Other observation")


class State:
    def __init__(self, root):
        self.key = token_urlsafe(32)
        self.root = root
        self.store = Store(root/"data"/"capture.sqlite3")
        self.capture = Capture(self.store)
        self.bluetooth = Bluetooth()
        self.terminal = Terminal(self.store.path, root/"assistant")
        self.fixer = ConnectionFixer(
            self.store, self.capture, self.bluetooth, state_dir=root/"state",
            ask=lambda bundle, steps: ask_with_terminal(self.terminal, bundle, steps),
        )
        self.mailbox = RepairMailbox(ensure_repair_dir(self.store.path), self.fixer.handle_mailbox)
        self.mailbox.start()

    def close(self):
        try:
            self.mailbox.stop()
        except Exception:
            pass
        try:
            self.fixer.stop()
        except Exception:
            pass
        self.terminal.stop()
        self.bluetooth.close()
        self.capture.close()
        self.store.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, port, state):
        self.state = state
        super().__init__(("127.0.0.1", port), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(12)
        return sock, address


class Handler(BaseHTTPRequestHandler):
    server_version = "OpenOBD"

    def log_message(self, format, *args):
        pass

    def response_headers(self, status, content_type, length=None, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; "
                         "style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; "
                         "form-action 'self'; frame-ancestors 'none'")
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()

    def output(self, result, status=200):
        data = encode(result).encode("utf-8")
        self.response_headers(status, "application/json; charset=utf-8", len(data))
        self.wfile.write(data)

    def check_request(self, path, write=False):
        if self.headers.get("Host") != self.server.host:
            raise PermissionError("Use this application's loopback URL")
        origin = self.headers.get("Origin")
        if (origin and origin != self.server.origin) or self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise PermissionError("Cross-site requests are disabled")
        if write and origin != self.server.origin:
            raise PermissionError("Open the operator console before issuing an action")
        if path.startswith("/api/") and path != "/api/export":
            key = self.headers.get("X-OpenOBD-Key", "")
            if not key.isascii() or not compare_digest(key, self.server.state.key):
                raise PermissionError("Reload the operator console")

    def route(self, write=False):
        try:
            url = urlsplit(self.path)
            self.check_request(url.path, write)
            query = parse_qs(url.query, max_num_fields=20)
            key = lambda field: query.get(field, [None])[0]
            if write:
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Expected JSON")
                amount = int(self.headers.get("Content-Length", "0"))
                if not 1 <= amount <= 65536:
                    raise ValueError("Request size exceeds the limit")
                body = json.loads(self.rfile.read(amount))
                if not isinstance(body, dict):
                    raise ValueError("Expected a JSON object")
                self.output(self.post(url.path, body))
            else:
                if url.path == "/api/export":
                    self.export(integer(key("id")))
                elif url.path.startswith("/api/"):
                    self.output(self.get(url.path, key))
                elif url.path == "/" or url.path in ASSETS:
                    self.static(url.path)
                else:
                    raise LookupError("This route does not exist")
        except (BrokenPipeError, ConnectionError, TimeoutError):
            pass
        except PermissionError as error:
            self.output({"error": str(error)}, HTTPStatus.FORBIDDEN)
        except (ValueError, KeyError, OverflowError) as error:
            self.output({"error": str(error)}, HTTPStatus.BAD_REQUEST)
        except LookupError as error:
            self.output({"error": str(error)}, HTTPStatus.NOT_FOUND)
        except (sqlite3.Error, OSError, RuntimeError) as error:
            logging.error("Operator API: %s", error)
            self.output({"error": "Local operation failed. Check the workstation log."}, HTTPStatus.SERVICE_UNAVAILABLE)

    def do_GET(self):
        self.route()

    def do_POST(self):
        self.route(write=True)

    def static(self, path):
        if path == "/":
            data = (SITE/"index.html").read_bytes().replace(b"__OPERATOR_KEY__", self.server.state.key.encode())
            content_type = "text/html"
        else:
            file = SITE/path.lstrip("/")
            if not file.is_file():
                raise LookupError("Local asset has not been built")
            data, content_type = file.read_bytes(), ASSETS[path]
        self.response_headers(200, content_type+"; charset=utf-8", len(data))
        self.wfile.write(data)

    def export(self, session):
        store = self.server.state.store
        rows = store.export(session, time.time())
        header = next(rows)
        self.response_headers(200, "application/x-ndjson", extra=(
            ("Content-Disposition", f'attachment; filename="openobd-session-{session}-{header["session"]["mode"]}.ndjson"'),
        ))
        try:
            self.wfile.write((encode(header)+"\n").encode("utf-8"))
            for row in rows:
                self.wfile.write((encode(row)+"\n").encode("utf-8"))
        finally:
            rows.close()

    def get(self, path, key):
        state = self.server.state
        store = state.store
        if path == "/api/catalog":
            return {"version": VERSION, "profiles": list(PROFILES.values()), "references": REFERENCES, "labels": LABELS,
                    "exercises": exercise_catalog(), "richtrim": richtrim.catalog(),
                    "enhanced_fuel_pressure": ENHANCED_FUEL_PRESSURE,
                    "signals": [s.public() | {"pid": f"{SIGNAL_PIDS[s.key]:02X}" if s.key in SIGNAL_PIDS else None}
                                for s in SIGNALS.values()]}
        if path == "/api/state":
            return state.capture.state() | {"now": time.time()}
        if path == "/api/bluetooth":
            return state.bluetooth.state()
        if path == "/api/devices":
            claude = claude_status()
            return {"serial": serial_devices(), "claude": claude["installed"],
                    "claude_login": claude["logged_in"], "claude_message": claude["message"],
                    "terminal_assets": (SITE/"vendor/xterm.js").is_file()}
        if path == "/api/connection-fix":
            return state.fixer.status()
        if path == "/api/sessions":
            return store.sessions(150)
        if path == "/api/session":
            return store.session(integer(key("id")))
        if path == "/api/scan":
            result = store.scans(integer(key("session")), maybe_int(key("scan")), key("kind"),
                                 integer(key("after"), 0, 0))
            if result:
                session = store.session(integer(key("session")))
                profile = applied_profile(session.get("vehicle"))
                codes = decoded_codes(result["items"], profile)
                result["codes"] = with_causes(codes, profile)
                complaint = symptoms_for(symptoms_file(store), profile["id"])[0] if profile and profile.get("id") else ""
                result["attention"] = attention(result["items"], codes, result.get("problem_exchanges", []), profile, complaint)
                result["reference_profile"] = profile.get("label") if profile else None
            return result
        if path == "/api/latest":
            return store.latest(integer(key("session")), integer(key("segment")))
        if path == "/api/series":
            keys = (key("keys") or "").split(",")
            return store.series(integer(key("session")), keys, integer(key("seconds"), 120, 1, 86400),
                                maybe_int(key("segment")), decimal(key("start")), decimal(key("end")))
        if path == "/api/events":
            session = integer(key("session"))
            return (store.timeline(session, integer(key("after"), minimum=0)) if key("after") is not None
                    else store.recent_events(session))
        if path == "/api/raw":
            rows = store.raw(integer(key("session")), maybe_int(key("after"), 0),
                             integer(key("limit"), 30, 1, 60), key("status"))
            return [row | {"meaning": request_meaning(row["command"])} for row in rows]
        if path == "/api/exchange":
            result = store.exchange(integer(key("id")))
            session = store.session(result["session"])
            return result | {"explain": explain_exchange(result, applied_profile(session.get("vehicle")))}
        if path == "/api/exercise/results":
            return store.events_of(integer(key("session")), "exercise_result", 40)
        if path == "/api/richtrim/results":
            session = integer(key("session"))
            latest = store.events_of(session, "richtrim_result", 1)
            steps = {}
            for event in reversed(store.events_of(session, "richtrim_step", 80)):
                steps[event["body"]["step"]] = {"time": event["ts"], "status": event["body"]["status"],
                                                "verdict_code": (event["body"].get("result") or {}).get("verdict_code")}
            return {"result": ({"time": latest[0]["ts"], **latest[0]["body"]} if latest else None), "steps": steps}
        if path == "/api/trends":
            session = integer(key("session"))
            span = key("range") or "drive"
            if span not in ("drive", "7d", "30d"):
                raise ValueError("Choose drive, 7d or 30d")
            ids = [session] if span == "drive" else range_sessions(store, session, 7 if span == "7d" else 30)
            result = analyze(store, ids, maybe_int(key("segment")) if span == "drive" else None) if ids else {
                "sessions": [], "single": False, "channels": {}, "phases": [], "stats": {}, "map": {}, "kpis": {},
                "closed_loop": None, "duration": 0, "start": None, "end": None}
            result["range"] = span
            result["available"] = {name: len(range_sessions(store, session, days))
                                   for name, days in (("7d", 7), ("30d", 30))}
            return result
        if path == "/api/link":
            return link_stats(store, integer(key("session")))
        if path == "/api/review/latest":
            session = integer(key("session"))
            entry = load_reviews(reviews_file(store)).get(str(session))
            return ({"session": session, "time": entry["time"], "summary": review_summary(entry["text"]),
                     "text": entry["text"]} if entry else {"session": session, "summary": None})
        if path == "/api/symptoms":
            choice = key("profile")
            if choice not in PROFILES:
                raise LookupError("Unknown vehicle profile")
            complaint, updated = symptoms_for(symptoms_file(store), choice)
            return {"profile": choice, "text": complaint, "updated": updated}
        if path == "/api/reference":
            topic = key("topic")
            if topic not in REFERENCES:
                raise LookupError("Unknown reference")
            return {"title": REFERENCES[topic], "markdown": (REFERENCE/f"{topic}.md").read_text()}
        if path == "/api/terminal/out":
            return state.terminal.output(integer(key("generation"), 0, 0), integer(key("offset"), 0, 0, 2**53-1))
        raise LookupError("This route does not exist")

    def save_oil_symptom(self, value):
        """Store the dipstick answers with the operator's symptoms for this vehicle profile."""
        state = self.server.state
        session = state.capture.state()["session"]
        if not session:
            return
        profile = case_profile_id(state.store.session(session))
        if not profile or profile not in PROFILES:
            return
        path = symptoms_file(state.store)
        existing, _ = symptoms_for(path, profile)
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime())
        save_symptoms(path, profile, oil_symptom_text(existing, value, stamp))

    def post(self, path, body):
        state = self.server.state
        capture, terminal, bluetooth, store = state.capture, state.terminal, state.bluetooth, state.store
        if path == "/api/capture/start":
            if bluetooth.busy():
                raise ValueError("Finish or cancel Bluetooth setup first")
            if body.get("mode") == "bluetooth":
                address = text(body.get("address", ""), 250).upper()
                if address in local_addresses():
                    raise ValueError("That is the laptop's Bluetooth radio. Select the ELM327 from Find adapters.")
            return {"session": capture.start(body)}
        if path in ("/api/bluetooth/scan", "/api/bluetooth/connect"):
            if capture.state()["running"]:
                raise ValueError("Stop the current capture before changing adapters")
            if path.endswith("/scan"):
                bluetooth.scan()
            else:
                fields = {key: body[key] for key in ("scope", "name", "profile", "resume") if key in body}
                bluetooth.prepare(body.get("device"), fields, capture.start)
            return bluetooth.state()
        if path == "/api/bluetooth/answer":
            bluetooth.submit(body.get("value"))
            return bluetooth.state()
        if path == "/api/bluetooth/cancel":
            bluetooth.cancel()
            return bluetooth.state()
        if path == "/api/capture/stop":
            capture.stop()
        elif path == "/api/capture/scan":
            capture.request_scan()
        elif path == "/api/capture/segment":
            capture.queue("segment", text(body.get("name"), 100))
        elif path == "/api/vehicle/lookup":
            session = integer(body.get("session"))
            info = self.server.state.store.session(session)
            vin = info["vehicle"]["vin"]
            if info["mode"] not in ("bluetooth", "serial") or not vin:
                raise ValueError("Lookup requires a single consistent VIN from a physical capture")
            result = decode_vpic(vin)
            if self.server.state.store.session(session)["vehicle"]["vin"] != vin:
                raise ValueError("The ECU VIN changed during lookup. Review the session.")
            capture.add_event(session, "vehicle_lookup", result)
            return result
        elif path == "/api/capture/note":
            label = text(body.get("label"), 100)
            if label not in LABELS:
                raise ValueError("Choose an available event marker")
            capture.add_event(integer(body.get("session")), "note",
                              {"label": label, "text": text(body.get("text", ""), 2500, required=False)})
        elif path == "/api/test/record":
            observation = {key: text(body.get(key, ""), limit) for key, limit in (
                ("name", 100), ("tool", 100), ("reference", 300), ("conditions", 600), ("result", 2500)
            )}
            capture.add_event(integer(body.get("session")), "external_result",
                              observation | {"source": "operator entered"})
        elif path == "/api/exercise/start":
            exercise = body.get("id")
            if exercise not in EXERCISES:
                raise ValueError("Choose an available read-only exercise")
            if body.get("confirm") is not True:
                raise ValueError("Confirm the vehicle is parked, in Park, with the parking brake on")
            capture.queue("exercise", exercise)
        elif path == "/api/exercise/stop":
            capture.queue("exercise_cancel", None)
        elif path == "/api/richtrim/start":
            steps = body.get("steps")
            if steps == "all" or steps is None:
                steps = None
            elif not isinstance(steps, list) or not steps or any(s not in richtrim.STEPS for s in steps):
                raise ValueError("Choose available rich-trim steps")
            if body.get("confirm") is not True:
                raise ValueError("Confirm the vehicle is parked, in Park, with the parking brake on")
            capture.queue("richtrim", {"steps": steps})
        elif path == "/api/richtrim/action":
            action = body.get("action")
            if action not in ("go", "skip", "answer"):
                raise ValueError("Choose a test action")
            value = None
            if action == "answer":
                level, smell = body.get("level"), body.get("smell")
                if level not in ("above_full", "not_above", "not_checked") or smell not in ("yes", "no", "unsure"):
                    raise ValueError("Answer both oil questions")
                value = {"level": level, "smell": smell}
            capture.queue("suite_action", {"action": action, "value": value})
            if action == "answer":
                self.save_oil_symptom(value)
        elif path == "/api/symptoms":
            choice = body.get("profile")
            if not isinstance(choice, str) or choice not in PROFILES:
                raise ValueError("Select a vehicle profile for the complaint")
            complaint = text(body.get("text", ""), 4000, required=False)
            save_symptoms(symptoms_file(store), choice, complaint)
            return {"profile": choice, "text": complaint}
        elif path == "/api/session/profile":
            session = integer(body.get("session"))
            choice = body.get("profile")
            if not isinstance(choice, str) or choice not in PROFILES:
                raise ValueError("Select an available vehicle profile")
            store.set_profile(session, PROFILES[choice]["label"])
            return store.session(session)
        elif path == "/api/connection-fix/start":
            return state.fixer.open_console()
        elif path == "/api/connection-fix/stop":
            return state.fixer.stop()
        elif path == "/api/assistant/ask":
            task = body.get("task")
            if not isinstance(task, str) or task not in ASSISTANT_TASKS:
                raise ValueError("Choose walkthrough or diagnostic review")
            session = maybe_int(body.get("session"))
            if task == "review" and session is None:
                raise ValueError("Select a session to review")
            if session is not None:
                state.store.session(session)
            question = text(body.get("question", ""), 500, required=False)
            evidence = ""
            if task == "review":
                # One-click full review: every data type for the session, read-only.
                evidence = review_bundle(state.store, session, symptoms_file(state.store))
            answer = terminal.ask(task, session, question, evidence)
            if task == "review" and isinstance(answer, str) and answer.strip():
                save_review(reviews_file(state.store), session, answer)
            return {"answer": answer}
        elif path == "/api/terminal/start":
            return {"generation": terminal.start(body.get("rows"), body.get("cols"))}
        elif path == "/api/terminal/stop":
            terminal.stop()
        elif path == "/api/terminal/input":
            terminal.input(integer(body.get("generation")), body.get("data"))
        elif path == "/api/terminal/size":
            terminal.resize(integer(body.get("generation")), body.get("rows"), body.get("cols"))
        else:
            raise LookupError("This route does not exist")
        return {"ok": True}


OIL_LEVEL = {"above_full": "the oil level is above the FULL mark", "not_above": "the oil level is at or below FULL",
             "not_checked": "the oil level was not checked"}
OIL_SMELL = {"yes": "the oil smells like gasoline", "no": "the oil does not smell like gasoline",
             "unsure": "the gasoline smell was not certain"}
OIL_MARK = "Oil check (rich-trim test"


def oil_symptom_text(existing, value, stamp):
    """Replace any earlier auto-written oil-check line in the complaint with the newest answers."""
    line = f"{OIL_MARK}, {stamp}): {OIL_LEVEL[value['level']]}; {OIL_SMELL[value['smell']]}."
    kept = [row for row in (existing or "").splitlines() if not row.startswith(OIL_MARK)]
    return "\n".join([*kept, line]).strip()[:4000]


def integer(value, default=None, minimum=1, maximum=2**31-1):
    if value is None and default is not None:
        return default
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 16:
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("Integer is out of range")
    return value


def maybe_int(value, minimum=1):
    return None if value is None else integer(value, minimum=minimum)


def decimal(value):
    if value is None:
        return None
    value = float(value)
    if not math.isfinite(value) or not 0 <= value <= 31_536_000:
        raise ValueError("Time offset is out of range")
    return value
