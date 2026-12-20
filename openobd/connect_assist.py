"""Connection-fix agent loop.

Claude may only request actions from a fixed allowlist. The app executes those
actions with fixed arguments (no free-form shell, no sudo, no vehicle writes).
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock, Thread
import json
import os
import re
import signal
import stat
import subprocess
import time

from .elm import SETUP, LinkError
from .terminal import claude_path


MAX_STEPS = 8
# Actions Claude may request. done / give_up / need_user are replies, not hardware writes.
ALLOWED_ACTIONS = frozenset({
    "bt_power_on", "bt_scan", "bt_pair_connect", "rfcomm_rebind",
    "free_stale_port", "reconnect_handshake", "restart_worker",
    "need_user", "done", "give_up",
})
EXECUTABLE_ACTIONS = frozenset({
    "bt_power_on", "bt_scan", "bt_pair_connect", "rfcomm_rebind",
    "free_stale_port", "reconnect_handshake", "restart_worker",
})
ALLOWED_PROTOCOLS = frozenset({0, 4, 5, 6, 7})
ALLOWED_TIMEOUTS = frozenset({0x32, 0x64, 0x96})
ALLOWED_CHANNELS = frozenset({1, 2})
MAC_RE = re.compile(r"(?i)(?:[0-9A-F]{2}:){5}([0-9A-F]{2})")
FORBIDDEN_RE = re.compile(
    r"(?is)(?:\bmode\s*0*4\b|\b04\s*$|clear\s+codes?|\bmode\s*0*8\b|actuator|"
    r"bidirectional|\bmode\s*22\b|\bmode\s*2e\b|\bmode\s*31\b|"
    r"\b22[\sA-F0-9]{2,}|\b2E[\sA-F0-9]{2,}|\b31[\sA-F0-9]{2,}|"
    r"ecu\s*reset|\batws\b|/bin/sh|\bbash\b|\bsudo\b|credential|api[_-]?key|"
    r"password|secret|chmod\s|rm\s+-|os\.system|subprocess)"
)
OPENOBD_CMDLINE = re.compile(r"(?i)(?:-m\s+openobd\b|openobd|/start-openobd\b)")
SAFE_BINS = frozenset({
    "rfkill", "bluetoothctl", "rfcomm", "journalctl",
})

CONNECTION_PROMPT = """You repair ELM327 Bluetooth/USB connection problems for OpenOBD.
You cannot run a shell, use sudo, send vehicle writes, clear codes, run actuators, or reset an ECU.
The diagnostics bundle is on standard input. Choose exactly one next step.

Reply with a single JSON object and nothing else (no markdown fences). One of:
{"action":"bt_power_on","reason":"..."}
{"action":"bt_scan","reason":"..."}
{"action":"bt_pair_connect","reason":"..."}
{"action":"rfcomm_rebind","channel":1,"reason":"..."}   // channel must be 1 or 2
{"action":"free_stale_port","reason":"..."}
{"action":"reconnect_handshake","protocol":0,"timeout":100,"headers":true,"channel":2,"reason":"..."}
{"action":"restart_worker","reason":"..."}
{"action":"need_user","step":"the exact one command or switch the operator should do","reason":"..."}
{"action":"done","fixed":true,"summary":"plain English: what was wrong and what fixed it"}
{"action":"give_up","summary":"plain English: what was tried and what the operator should do next"}

protocol is ATSP n (0=auto, 4,5,6,7). timeout is ATST in hex milliseconds (50, 100 or 150).
Only use need_user when a step requires root or a physical action (key ON, reseat the plug).
If data is already flowing (PID 00 or live samples present), return done.
Cite exact evidence lines in reason or summary. Do not guess beyond the evidence.
Do not include MAC addresses, tokens or commands outside the list above.
"""


READY_NAME = "ready"
CONSOLE_PROMPT = (
    "The ELM327 connection needs help. Call connection_diag first (read-only, redacted). "
    "Then use connection_fix one allowlisted action at a time until live PID data flows, "
    "or tell me the single physical or root step you need me to do. "
    "Allowlisted actions only: bt_power_on, bt_scan, bt_pair_connect, rfcomm_rebind, "
    "free_stale_port, reconnect_handshake, restart_worker. "
    "Never clear codes, write to the car, run a shell, or use sudo. "
    "I will type further instructions in this same terminal."
)


def repair_dir(database):
    return Path(database).parent / "repair"


def ensure_repair_dir(database):
    root = repair_dir(database)
    (root / "in").mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / "out").mkdir(mode=0o700, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def mailbox_request(root, payload, timeout=60):
    root = Path(root)
    if not (root / READY_NAME).is_file():
        raise OSError("connection repair is only available while the OpenOBD workstation is running")
    ident = f"{os.getpid()}-{time.time_ns()}.json"
    incoming, outgoing = root / "in" / ident, root / "out" / ident
    incoming.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    outgoing.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = incoming.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, incoming)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if outgoing.is_file():
            try:
                data = json.loads(outgoing.read_text(encoding="utf-8"))
            finally:
                try:
                    outgoing.unlink()
                except OSError:
                    pass
            return data
        time.sleep(0.05)
    raise OSError("The connection repair service did not respond")


class RepairMailbox:
    """File mailbox so the confined evidence MCP can request allowlisted repairs.

    The MCP process cannot open Unix sockets (seccomp) or reach BlueZ; the
    unconfined workstation process watches repair/in and writes repair/out.
    """

    def __init__(self, directory, handler):
        self.root = Path(directory)
        self.incoming = self.root / "in"
        self.outgoing = self.root / "out"
        self.handler = handler
        self.stop_flag = Event()
        self.thread = None

    def start(self):
        self.incoming.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.outgoing.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker = self.root / READY_NAME
        marker.write_text("ok", encoding="utf-8")
        try:
            os.chmod(marker, 0o600)
            os.chmod(self.root, 0o700)
        except OSError:
            pass
        self.thread = Thread(target=self._loop, name="repair-mailbox", daemon=True)
        self.thread.start()
        return self

    def stop(self):
        self.stop_flag.set()
        try:
            (self.root / READY_NAME).unlink(missing_ok=True)
        except OSError:
            pass
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2)

    def _loop(self):
        while not self.stop_flag.wait(0.05):
            try:
                requests = sorted(self.incoming.glob("*.json"))
            except OSError:
                continue
            for path in requests:
                try:
                    raw = path.read_bytes()
                    payload = json.loads(raw.decode("utf-8")) if len(raw) <= 32_000 else None
                    if not isinstance(payload, dict):
                        reply = {"ok": False, "error": "rejected: invalid repair request"}
                    else:
                        reply = self.handler(payload)
                except Exception:
                    reply = {"ok": False, "error": "repair handler failed"}
                try:
                    dest = self.outgoing / path.name
                    tmp = dest.with_suffix(".tmp")
                    tmp.write_text(json.dumps(reply, ensure_ascii=False), encoding="utf-8")
                    try:
                        os.chmod(tmp, 0o600)
                    except OSError:
                        pass
                    os.replace(tmp, dest)
                except OSError:
                    pass
                try:
                    path.unlink()
                except OSError:
                    pass




def utc(ts=None):
    return datetime.fromtimestamp(ts or time.time(), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def redact(text):
    if text is None:
        return ""
    value = text if isinstance(text, str) else str(text)
    value = MAC_RE.sub(r"XX:XX:XX:XX:XX:\1", value)
    value = re.sub(r"(?i)(bearer\s+|token[:=]\s*|key[:=]\s*)\S+", r"\1[redacted]", value)
    return value


def redact_mac(address):
    if not address:
        return "—"
    match = MAC_RE.search(address)
    return f"XX:XX:XX:XX:XX:{match.group(1).upper()}" if match else "—"


def claude_status():
    """Report whether the CLI is installed and signed in. Never returns credential material."""
    executable = claude_path()
    if not executable:
        return {"installed": False, "logged_in": False,
                "message": "Claude Code is not installed on this computer. On this computer, install the Claude Code CLI and sign in with `claude` in a terminal, then reload this window."}
    home = Path.home()
    profile = Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude")).expanduser()
    candidates = [
        profile / ".credentials.json",
        profile / "credentials.json",
        home / ".claude.json",
        home / ".config" / "claude" / ".credentials.json",
    ]
    present = any(path.is_file() and path.stat().st_size > 0 for path in candidates)
    if present:
        return {"installed": True, "logged_in": True, "message": ""}
    # File names only; never read or return file contents.
    return {"installed": True, "logged_in": False,
            "message": "Claude Code is installed but does not appear to be signed in. Open a terminal on this computer, run `claude`, complete sign-in, then reload this window."}


def extract_json(text):
    if not text or not str(text).strip():
        raise ValueError("Claude returned an empty reply")
    raw = str(text).strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    if fence:
        raw = fence.group(1)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("Claude did not return a JSON action")
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError as error:
        raise ValueError("Claude did not return a JSON action") from error
    if not isinstance(data, dict):
        raise ValueError("Claude did not return a JSON action")
    return data


def parse_action(payload):
    """Validate a Claude action request. Forbidden or unknown actions are rejected."""
    data = payload if isinstance(payload, dict) else extract_json(payload)
    action = data.get("action")
    if "commands" in data or "cmd" in data or "shell" in data or "argv" in data:
        return {"ok": False, "error": "rejected: free-form commands are not allowed", "requested": action if isinstance(action, str) else "?"}
    # need_user may mention a single sudo command for the operator to run; never execute it.
    blob_source = {k: v for k, v in data.items() if not (action == "need_user" and k == "step")}
    if FORBIDDEN_RE.search(json.dumps(blob_source, ensure_ascii=False)):
        return {"ok": False, "error": "rejected: the requested action is not allowed", "requested": action if isinstance(action, str) else "forbidden"}
    if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
        return {"ok": False, "error": "rejected: action is not on the connection-fix allowlist",
                "requested": action if isinstance(action, str) else "?"}
    result = {"ok": True, "action": action, "reason": redact(str(data.get("reason") or ""))[:400]}
    if action == "rfcomm_rebind":
        channel = data.get("channel", 2)
        if channel not in ALLOWED_CHANNELS:
            return {"ok": False, "error": "rejected: rfcomm channel must be 1 or 2", "requested": action}
        result["channel"] = channel
    if action == "reconnect_handshake":
        protocol = data.get("protocol", 0)
        timeout = data.get("timeout", 100)
        # Accept 0x64-style or decimal 100 meaning ATST64.
        if timeout in (50, 0x32, "32", "50"):
            timeout = 0x32
        elif timeout in (100, 0x64, "64", "100"):
            timeout = 0x64
        elif timeout in (150, 0x96, "96", "150"):
            timeout = 0x96
        if protocol not in ALLOWED_PROTOCOLS or timeout not in ALLOWED_TIMEOUTS:
            return {"ok": False, "error": "rejected: protocol or timeout is not allowlisted", "requested": action}
        channel = data.get("channel", 2)
        if channel not in ALLOWED_CHANNELS:
            return {"ok": False, "error": "rejected: handshake channel must be 1 or 2", "requested": action}
        result["protocol"] = protocol
        result["timeout"] = timeout
        result["headers"] = bool(data.get("headers", True))
        result["channel"] = channel
    if action == "need_user":
        step = redact(str(data.get("step") or "")).strip()
        if not step or len(step) > 300 or "\n" in step:
            return {"ok": False, "error": "rejected: need_user step is missing or invalid", "requested": action}
        result["step"] = step
    if action in ("done", "give_up"):
        result["summary"] = redact(str(data.get("summary") or "")).strip()[:2000]
        result["fixed"] = bool(data.get("fixed")) if action == "done" else False
    return result


def offer_reason(status, bluetooth=None):
    """When the UI should automatically offer Fix connection."""
    phase = (status or {}).get("phase")
    message = ((status or {}).get("message") or "")
    if phase == "error":
        lowered = message.lower()
        if "atz" in lowered or "acknowledge" in lowered or "elm327 response" in lowered:
            return "handshake"
        return "connect_failed"
    if phase == "waiting" and any(part in message for part in (
            "no catalog live PIDs", "no compatible CAN", "No recent engine", "no compatible CAN engine")):
        return "no_pid_data"
    if (bluetooth or {}).get("phase") == "error":
        return "connect_failed"
    return None


def default_runner(argv, timeout=8):
    if not argv or Path(argv[0]).name not in SAFE_BINS:
        raise ValueError("command is not on the probe/fix allowlist")
    try:
        reply = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                               timeout=timeout, check=False)
    except FileNotFoundError:
        return {"code": 127, "out": "", "err": f"{Path(argv[0]).name} is not installed", "need_root": False}
    except subprocess.TimeoutExpired:
        return {"code": 124, "out": "", "err": f"{Path(argv[0]).name} timed out", "need_root": False}
    text = (reply.stdout or "") + (("\n" + reply.stderr) if reply.stderr else "")
    need_root = reply.returncode in (1, 4, 126, 13) and re.search(
        r"(?i)permission denied|operation not permitted|not authorized|rfkill:.*fail|need to be root", text)
    return {"code": reply.returncode, "out": text[-4000:], "err": "", "need_root": bool(need_root)}


class ConnectionFixer:
    def __init__(self, store, capture, bluetooth=None, state_dir=None, runner=None, ask=None,
                 probes=None, status_fn=None):
        self.store = store
        self.capture = capture
        self.bluetooth = bluetooth
        self.status_fn = status_fn or claude_status
        self.state_dir = Path(state_dir) if state_dir else Path(
            os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "openobd"
        self.runner = runner or default_runner
        self.ask = ask
        self.probes = probes  # optional dict of callables for tests
        self.lock = Lock()
        self.stop_flag = Event()
        self.thread = None
        self._reset_status()

    def _reset_status(self):
        self.running = False
        self.finished = False
        self.console = False
        self.steps = []
        self.summary = ""
        self.error = ""
        self.claude = self.status_fn()

    def status(self):
        with self.lock:
            return {
                "running": self.running,
                "finished": self.finished,
                "steps": list(self.steps),
                "summary": self.summary,
                "error": self.error,
                "claude": dict(self.claude),
                "console": self.console,
                "offer": offer_reason(self.capture.state() if self.capture else {},
                                      self.bluetooth.state() if self.bluetooth else None),
                "max_steps": MAX_STEPS,
            }

    def log_path(self):
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self.state_dir / "connection-fix.jsonl"

    def _append_log(self, row):
        line = json.dumps({"ts": utc(), **{k: redact(v) if isinstance(v, str) else v for k, v in row.items()}},
                          ensure_ascii=False)
        path = self.log_path()
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def saved_adapter(self):
        """Last configured ELM327 address/channel from the live capture or recent sessions."""
        connection = getattr(self.capture, "connection", None) if self.capture else None
        if connection and connection.mode == "bluetooth":
            return {"mode": "bluetooth", "address": connection.address, "channel": connection.option,
                    "scope": connection.scope}
        if connection and connection.mode == "serial":
            return {"mode": "serial", "address": connection.address, "baud": connection.option,
                    "scope": connection.scope}
        if not self.store:
            return None
        for session in self.store.sessions(20):
            source = session.get("source") or ""
            match = re.search(r"ELM327 bluetooth ((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}) \((\d+)\)", source)
            if match:
                return {"mode": "bluetooth", "address": match.group(1).upper(), "channel": int(match.group(2)),
                        "scope": "wide"}
            serial = re.search(r"ELM327 serial (/dev/\S+) \((\d+)\)", source)
            if serial:
                return {"mode": "serial", "address": serial.group(1), "baud": int(serial.group(2)), "scope": "wide"}
        return None

    def collect_bundle(self):
        lines = ["# Connection diagnostics (read-only collection, MACs redacted)",
                 f"- Collected at: {utc()}"]
        adapter = self.saved_adapter()
        if adapter and adapter.get("mode") == "bluetooth":
            lines.append(f"- Configured adapter: Bluetooth {redact_mac(adapter['address'])} channel {adapter['channel']}")
        elif adapter and adapter.get("mode") == "serial":
            lines.append(f"- Configured adapter: serial {adapter['address']} baud {adapter['baud']}")
        else:
            lines.append("- Configured adapter: none saved yet")
        status = self.capture.state() if self.capture else {}
        lines.append(f"- Capture phase: {status.get('phase') or 'idle'}")
        lines.append(f"- Capture message: {redact(status.get('message') or '')}")
        lines.append(f"- Worker running: {bool(status.get('running'))}")
        lines.append(f"- Last ECU response: {utc(status['last_response']) if status.get('last_response') else 'none'}")
        if status.get("engine_ecu"):
            lines.append(f"- Engine ECU: {status['engine_ecu']}  CAN bits: {status.get('can_bits')}")
        advertised = status.get("advertised") or []
        lines.append(f"- Advertised live PIDs: {len(advertised)}")

        def probe(title, argv, timeout=8):
            if self.probes and title in self.probes:
                result = self.probes[title]()
            else:
                result = self.runner(argv, timeout=timeout)
            lines.append(f"## {title}")
            if result.get("need_root"):
                lines.append(f"- Need root: this probe could not complete without privileges. Tell the operator the exact command, do not use sudo yourself.")
            body = redact((result.get("out") or "") + (result.get("err") or ""))
            lines.append(f"- exit {result.get('code')}")
            lines.extend(f"  {row}" for row in body.splitlines()[:80] or ["  (no output)"])
            return result

        probe("rfkill", ["rfkill", "list", "bluetooth"])
        probe("bluetoothctl show", ["bluetoothctl", "show"])
        if adapter and adapter.get("mode") == "bluetooth":
            probe("bluetoothctl info (configured adapter)",
                  ["bluetoothctl", "info", adapter["address"]])
        rf = probe("rfcomm", ["rfcomm", "-a"])
        lines.append("## /dev/rfcomm* existence and permissions")
        found = list(Path("/dev").glob("rfcomm*"))
        if not found:
            lines.append("- No /dev/rfcomm* nodes present (the app can also use an RFCOMM socket directly).")
        for path in found:
            try:
                info = path.stat()
                mode = stat.filemode(info.st_mode)
                lines.append(f"- {path} {mode} uid={info.st_uid} gid={info.st_gid} accessible={os.access(path, os.R_OK | os.W_OK)}")
            except OSError as error:
                lines.append(f"- {path}: {error}")
        lines.append("## Processes holding adapter ports")
        lines.extend(f"- {row}" for row in self._port_holders() or ["none found"])

        lines.append("## Recent connection attempts (from recordings)")
        lines.extend(self._attempt_history())

        lines.append("## Recent OpenOBD service journal (connection lines)")
        journal = self.probes["journal"]() if self.probes and "journal" in self.probes else self.runner(
            ["journalctl", "--user", "-u", "openobd.service", "-n", "80",
             "--no-pager", "-o", "short-iso"], timeout=5)
        journal_text = redact(journal.get("out") or journal.get("err") or "")
        kept = [row for row in journal_text.splitlines()
                if re.search(r"(?i)connect|atz|rfcomm|bluetooth|elm|handshake|adapter|link", row)]
        lines.extend(f"  {row}" for row in (kept or journal_text.splitlines()[:20] or ["  (no journal lines)"] )[:40])

        lines.append("## Vehicle profile, VIN and voltage")
        lines.extend(self._identity_lines())
        if self.steps:
            lines.append("## Steps already taken in this repair")
            for step in self.steps:
                lines.append(f"- #{step['n']} {step['action']}: {step.get('result')}")
                if step.get("evidence"):
                    lines.append(f"    {step['evidence'][:300]}")
        return "\n".join(lines) + "\n"

    def _port_holders(self):
        rows = []
        targets = {str(path) for path in Path("/dev").glob("rfcomm*")}
        my = os.getpid()
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == my:
                continue
            fd_dir = entry / "fd"
            try:
                hits = []
                for fd in fd_dir.iterdir():
                    try:
                        dest = os.readlink(fd)
                    except OSError:
                        continue
                    if dest in targets or re.search(r"rfcomm|ttyUSB|ttyACM", dest):
                        hits.append(dest)
                if not hits:
                    continue
                cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")[:200]
                rows.append(f"pid {pid} openobd={bool(OPENOBD_CMDLINE.search(cmdline))} cmd={redact(cmdline)} holds={hits}")
            except OSError:
                continue
        return rows

    def _attempt_history(self):
        lines = []
        if not self.store:
            return ["- No evidence database"]
        sessions = self.store.sessions(12)
        last_ok = None
        for session in sessions:
            ident = session.get("id")
            source = redact(session.get("source") or "")
            started = utc(session.get("started")) if session.get("started") else "—"
            ended = "open" if not session.get("ended") else "finished"
            lines.append(f"- Session #{ident} {started} ({ended}) source={source} profile={session.get('profile')}")
            try:
                rows = self.store.raw(ident, limit=60)
            except Exception:
                rows = []
            interesting = [row for row in rows if (row.get("command") or "")[:4] in
                           {"ATZ", "ATI", "ATSP", "ATTP", "ATST", "ATH1", "ATH0", "ATRV", "0100", "ATDP"}
                           or row.get("status") in {"adapter_error", "link_error", "adapter_ready"}]
            for row in interesting[-20:]:
                raw = redact((row.get("raw") if isinstance(row.get("raw"), str)
                              else (row.get("raw") or b"").decode("utf-8", "replace"))[:180])
                lines.append(f"    {row.get('command')} status={row.get('status')} {raw}")
                if row.get("command") == "0100" and row.get("status") in {"ok", "adapter_ready"}:
                    last_ok = ident
        if last_ok:
            lines.append(f"- Last session with a successful 0100 reply: #{last_ok}")
        else:
            lines.append("- Last successful connection: none in the recent sessions")
        return lines or ["- No recorded attempts yet"]

    def _identity_lines(self):
        lines = []
        if not self.store:
            return ["- No session"]
        session_id = (self.capture.state() or {}).get("session") if self.capture else None
        if not session_id:
            sessions = self.store.sessions(1)
            session_id = sessions[0]["id"] if sessions else None
        if not session_id:
            return ["- No session"]
        try:
            info = self.store.session(session_id)
        except Exception:
            return ["- Session could not be read"]
        lines.append(f"- Selected profile: {info.get('profile')}")
        vehicle = info.get("vehicle") or {}
        vins = [obs.get("vin") for obs in vehicle.get("observations") or [] if obs.get("vin")]
        if not vins and vehicle.get("vin"):
            vins = [vehicle.get("vin")]
        lines.append(f"- VIN reported: {', '.join(vins) if vins else 'none'}")
        if vehicle.get("profile_mismatch"):
            lines.append("- Profile/VIN mismatch: YES")
        try:
            rows = self.store.raw(session_id, limit=60)
            voltage = next((row for row in rows if (row.get("command") or "").upper() == "ATRV"), None)
            if voltage:
                raw = voltage.get("raw")
                text = raw if isinstance(raw, str) else (raw or b"").decode("utf-8", "replace")
                lines.append(f"- ATRV (adapter voltage): {redact(text)[:80]}")
            else:
                lines.append("- ATRV: not in the recent transcript (ignition/voltage unknown)")
        except Exception:
            lines.append("- ATRV: unavailable")
        return lines

    def open_console(self):
        """Prepare a console-driven repair. No background loop; the existing CLI does the work."""
        with self.lock:
            self._reset_status()
            self.claude = self.status_fn()
            logged_in = bool(self.claude["installed"] and self.claude["logged_in"])
            if not logged_in:
                self.finished = True
                self.error = self.claude["message"]
                self.summary = self.claude["message"]
            else:
                self.console = True
                self.running = True
        if not logged_in:
            return {**self.status(), "prompt": ""}
        offer = offer_reason(self.capture.state() if self.capture else {},
                             self.bluetooth.state() if self.bluetooth else None)
        prompt = CONSOLE_PROMPT
        if offer:
            labels = {"connect_failed": "the adapter did not connect",
                      "handshake": "the adapter handshake failed (ATZ or setup)",
                      "no_pid_data": "the adapter connected, but no live PID data came back"}
            prompt = f"Observed issue: {labels.get(offer, offer.replace('_', ' '))}. " + prompt
        self._append_log({"event": "console", "summary": "Opened the existing Claude CLI for connection repair."})
        return {**self.status(), "prompt": prompt}

    def handle_mailbox(self, request):
        cmd = request.get("cmd")
        payload = {k: v for k, v in request.items() if k != "cmd"}
        if cmd == "diag":
            return {"ok": True, "bundle": self.collect_bundle()}
        if cmd == "fix":
            return self.apply(payload)
        return {"ok": False, "error": "rejected: unknown repair command"}

    def apply(self, payload):
        parsed = parse_action(payload)
        if not parsed["ok"]:
            self._record_step(parsed.get("requested") or "?", parsed["error"], rejected=True)
            return parsed
        if parsed["action"] not in EXECUTABLE_ACTIONS:
            self._record_step(parsed["action"], "not executed (informational)")
            return {"ok": True, **{k: v for k, v in parsed.items() if k != "ok"}}
        outcome = self.execute(parsed)
        result = redact(outcome.get("result") or "")
        evidence = redact(outcome.get("evidence") or "")
        self._record_step(parsed["action"], result, evidence)
        reply = {"ok": True, "action": parsed["action"], "result": result, "evidence": evidence}
        if outcome.get("need_user"):
            reply["need_user"] = True
        return reply

    def start(self):
        self.claude = self.status_fn()
        if not self.claude["installed"] or not self.claude["logged_in"]:
            with self.lock:
                self._reset_status()
                self.finished = True
                self.error = self.claude["message"]
                self.summary = self.claude["message"]
            return self.status()
        if not self.ask:
            with self.lock:
                self._reset_status()
                self.finished = True
                self.error = "No Claude requester is configured."
                self.summary = self.error
            return self.status()
        with self.lock:
            if self.running:
                raise ValueError("A connection repair is already running. Press Stop first.")
            self._reset_status()
            self.claude = self.status_fn()
            self.running = True
            self.stop_flag.clear()
            self.thread = Thread(target=self._loop, name="connection-fix", daemon=True)
            self.thread.start()
        return self.status()

    def stop(self):
        self.stop_flag.set()
        thread = self.thread
        if thread and thread.is_alive() and thread is not Thread.current_thread():
            thread.join(timeout=8)
        with self.lock:
            if self.running:
                self.running = False
                self.finished = True
                if not self.summary:
                    self.summary = "Stopped by the operator."
                self._append_log({"event": "stopped", "summary": self.summary})
        return self.status()

    def _record_step(self, action, result, evidence="", rejected=False):
        with self.lock:
            n = len(self.steps) + 1
            row = {"n": n, "action": action, "result": redact(result), "evidence": redact(evidence)[:800],
                   "rejected": rejected, "at": utc()}
            self.steps.append(row)
        self._append_log(row)
        return row

    def _loop(self):
        try:
            for _ in range(MAX_STEPS):
                if self.stop_flag.is_set():
                    break
                bundle = self.collect_bundle()
                # Success: data is flowing.
                status = self.capture.state() if self.capture else {}
                if status.get("phase") == "streaming" and status.get("last_response"):
                    summary = "Connection is already flowing live data. No further repair steps were needed."
                    self._finish(summary, fixed=True)
                    return
                try:
                    reply = self.ask(bundle, list(self.steps))
                except Exception as error:
                    self._finish(f"Claude could not complete a repair step: {error}", error=str(error))
                    return
                parsed = parse_action(reply)
                if not parsed["ok"]:
                    self._record_step(parsed.get("requested") or "invalid", parsed["error"],
                                      evidence=redact(str(reply)[:400]), rejected=True)
                    continue
                action = parsed["action"]
                if action in ("done", "give_up"):
                    summary = parsed.get("summary") or ("Repair finished." if action == "done" else "Gave up.")
                    self._record_step(action, summary)
                    self._finish(summary, fixed=bool(parsed.get("fixed")) and action == "done")
                    return
                if action == "need_user":
                    summary = f"A step needs you to do it: {parsed['step']}. {parsed.get('reason') or ''}".strip()
                    self._record_step(action, summary, evidence=parsed["step"])
                    self._finish(summary, fixed=False)
                    return
                outcome = self.execute(parsed)
                self._record_step(action, outcome.get("result") or "", evidence=outcome.get("evidence") or "")
                if outcome.get("need_user"):
                    self._finish(outcome["result"], fixed=False)
                    return
            if not self.stop_flag.is_set():
                self._finish("Reached the 8-step limit without live data. See the step log for what was tried.",
                             error="step limit")
        except Exception as error:
            self._finish(f"The repair loop stopped: {error}", error=str(error))

    def _finish(self, summary, fixed=False, error=""):
        with self.lock:
            self.running = False
            self.finished = True
            self.summary = redact(summary)
            self.error = redact(error)
            if fixed:
                self.steps.append({"n": len(self.steps) + 1, "action": "done", "result": self.summary,
                                   "evidence": "", "rejected": False, "at": utc(), "fixed": True})
        self._append_log({"event": "finished", "summary": self.summary, "fixed": fixed, "error": self.error})

    def execute(self, parsed):
        action = parsed["action"]
        if action not in EXECUTABLE_ACTIONS:
            return {"result": "rejected: not executable", "evidence": ""}
        # Tests (and production hooks) may replace individual executors.
        method = getattr(self, f"do_{action}", None)
        if method is None:
            return {"result": "rejected: action has no implementation", "evidence": ""}
        try:
            return method(parsed)
        except Exception as error:
            return {"result": f"failed: {error}", "evidence": ""}

    def _cmd(self, argv, timeout=8, root_hint=None):
        result = self.runner(argv, timeout=timeout)
        if result.get("need_root"):
            hint = root_hint or "sudo " + " ".join(argv)
            return {"need_user": True, "result": f"This needs administrator permission. Run exactly: {hint}",
                    "evidence": redact(result.get("out") or "")}
        return result

    def do_bt_power_on(self, parsed):
        evidence = []
        unlock = self._cmd(["rfkill", "unblock", "bluetooth"], root_hint="sudo rfkill unblock bluetooth")
        if unlock.get("need_user"):
            return unlock
        evidence.append(f"rfkill unblock exit {unlock.get('code')}: {redact(unlock.get('out') or '')[:200]}")
        power = self._cmd(["bluetoothctl", "power", "on"])
        if power.get("need_user"):
            return power
        evidence.append(f"bluetoothctl power on exit {power.get('code')}: {redact(power.get('out') or '')[:200]}")
        ok = (unlock.get("code") == 0 or "Soft blocked: no" in (unlock.get("out") or "")) and power.get("code") == 0
        return {"result": "Bluetooth radio powered on." if ok else "Tried to power on Bluetooth; check the evidence.",
                "evidence": " | ".join(evidence)}

    def do_bt_scan(self, parsed):
        if self.bluetooth and hasattr(self.bluetooth, "scan"):
            try:
                self.bluetooth.scan()
                return {"result": "Started a Bluetooth discovery scan for adapters.", "evidence": "app scan() called"}
            except Exception as error:
                return {"result": f"App scan could not start: {error}", "evidence": ""}
        result = self._cmd(["bluetoothctl", "--timeout", "8", "scan", "on"], timeout=12)
        if result.get("need_user"):
            return result
        return {"result": "Ran a short Bluetooth discovery scan.",
                "evidence": redact(result.get("out") or "")[:400]}

    def do_bt_pair_connect(self, parsed):
        adapter = self.saved_adapter()
        if not adapter or adapter.get("mode") != "bluetooth":
            return {"result": "No saved ELM327 Bluetooth address to pair or connect.", "evidence": ""}
        address = adapter["address"]
        evidence = []
        for args in (("trust", address), ("pair", address), ("connect", address)):
            result = self._cmd(["bluetoothctl", *args], timeout=20)
            if result.get("need_user"):
                return result
            evidence.append(f"{args[0]} exit {result.get('code')}: {redact(result.get('out') or '')[:160]}")
        return {"result": f"Trust/pair/connect requested for adapter {redact_mac(address)}.",
                "evidence": " | ".join(evidence)}

    def do_rfcomm_rebind(self, parsed):
        adapter = self.saved_adapter()
        if not adapter or adapter.get("mode") != "bluetooth":
            return {"result": "No saved ELM327 Bluetooth address to rebind.", "evidence": ""}
        channel = parsed.get("channel") or (2 if adapter.get("channel") == 1 else 1)
        if channel not in ALLOWED_CHANNELS:
            return {"result": "rejected: channel must be 1 or 2", "evidence": ""}
        evidence = []
        release = self._cmd(["rfcomm", "release", "0"])
        if release.get("need_user"):
            return release
        evidence.append(f"release exit {release.get('code')}: {redact(release.get('out') or '')[:120]}")
        bind = self._cmd(["rfcomm", "bind", "0", adapter["address"], str(channel)])
        if bind.get("need_user"):
            hint = bind
            hint["result"] = (bind["result"] + f" Alternative without sudo: the app can use an RFCOMM socket on channel {channel} instead.")
            return hint
        evidence.append(f"bind ch{channel} exit {bind.get('code')}: {redact(bind.get('out') or '')[:120]}")
        # Remember the channel so a later reconnect uses it.
        if self.capture and getattr(self.capture, "connection", None) and self.capture.connection.mode == "bluetooth":
            from .capture import Connection
            current = self.capture.connection
            self.capture.connection = Connection("bluetooth", current.address, channel, current.scope)
        return {"result": f"Released and rebound RFCOMM on channel {channel} for {redact_mac(adapter['address'])}.",
                "evidence": " | ".join(evidence)}

    def do_free_stale_port(self, parsed):
        holders = self._port_holders()
        sent = []
        skipped = []
        my = os.getpid()
        for row in holders:
            match = re.search(r"pid (\d+) openobd=(True|False)", row)
            if not match:
                continue
            pid = int(match.group(1))
            if pid == my:
                continue
            if match.group(2) != "True":
                skipped.append(redact(row))
                continue
            try:
                os.kill(pid, signal.SIGTERM)
                sent.append(pid)
            except PermissionError:
                return {"need_user": True,
                        "result": f"A leftover OpenOBD process (pid {pid}) holds the port but this user cannot stop it. Run exactly: kill {pid}",
                        "evidence": redact(row)}
            except OSError as error:
                skipped.append(f"pid {pid}: {error}")
        if sent:
            time.sleep(0.4)
            return {"result": f"Stopped leftover OpenOBD process(es) {sent} that held the adapter port.",
                    "evidence": "; ".join(redact(h) for h in holders)}
        if skipped:
            return {"result": "The adapter port is held by a process that is not OpenOBD. Close that program, or tell me its name from the evidence.",
                    "evidence": "; ".join(skipped)}
        return {"result": "No other process was holding /dev/rfcomm* or a serial adapter node.",
                "evidence": "none"}

    def do_reconnect_handshake(self, parsed):
        if self.probes and "handshake" in self.probes:
            return self.probes["handshake"](parsed)
        adapter = self.saved_adapter()
        if not adapter:
            return {"result": "No saved adapter to reconnect.", "evidence": ""}
        # Stop a running worker so this process can use the link.
        if self.capture and self.capture.state().get("running"):
            self.capture.stop()
            worker = getattr(self.capture, "worker", None)
            if worker:
                worker.join(timeout=11)
        from .capture import Connection
        from .elm import ELM327, PromptLink, bluetooth_port, tty_port
        channel = parsed.get("channel") or adapter.get("channel") or 2
        protocol = parsed.get("protocol", 0)
        timeout = parsed.get("timeout", 0x64)
        headers = parsed.get("headers", True)
        evidence = []
        try:
            if adapter["mode"] == "bluetooth":
                fd = bluetooth_port(adapter["address"], channel)
            else:
                fd = tty_port(adapter["address"], adapter.get("baud") or 38400)
            elm = ELM327(PromptLink(fd))
        except (LinkError, OSError, ValueError) as error:
            return {"result": f"Could not open the adapter: {error}", "evidence": ""}
        commands = list(SETUP)
        # Adjust timeout / headers after the standard setup (still allowlisted AT commands only).
        commands.append(f"ATST{timeout:02X}")
        commands.append("ATH1" if headers else "ATH0")
        commands.append(f"ATSP{protocol}")
        if protocol in (6, 7):
            commands.append(f"ATTP{protocol}")
        commands.append("ATRV")
        commands.append("ATI")
        commands.append("0100")
        try:
            for step in commands:
                reply = elm.link.exchange(step, 4 if step == "ATZ" else 2.5)
                text = redact(reply.raw.decode("utf-8", "replace") if isinstance(reply.raw, (bytes, bytearray)) else str(reply.raw))
                evidence.append(f"{step} -> {text[:120].replace(chr(10), ' / ')}")
                if reply.fault and step == "ATZ":
                    return {"result": f"ATZ handshake failed: {reply.fault}", "evidence": " | ".join(evidence)}
        finally:
            try:
                elm.close()
            except OSError:
                pass
        flowing = any(row.startswith("0100") and ("41 00" in row or "4100" in row.replace(" ", "")) for row in evidence)
        return {"result": "Handshake completed and PID 00 returned data." if flowing
                else "Handshake commands were sent; PID 00 did not show a live reply.",
                "evidence": " | ".join(evidence)}

    def do_restart_worker(self, parsed):
        adapter = self.saved_adapter()
        if not adapter or not self.capture:
            return {"result": "No capture worker or saved adapter to restart.", "evidence": ""}
        if self.capture.state().get("running"):
            self.capture.stop()
            worker = getattr(self.capture, "worker", None)
            if worker:
                worker.join(timeout=11)
        body = {"mode": adapter["mode"], "scope": adapter.get("scope") or "wide"}
        if adapter["mode"] == "bluetooth":
            body["address"] = adapter["address"]
            body["channel"] = adapter.get("channel") or 2
        else:
            body["address"] = adapter["address"]
            body["baud"] = adapter.get("baud") or 38400
        try:
            session = self.capture.start(body)
        except Exception as error:
            return {"result": f"Could not restart the connection worker: {error}", "evidence": ""}
        return {"result": f"Restarted the OpenOBD connection worker (session #{session}).",
                "evidence": f"phase={self.capture.state().get('phase')}"}


def ask_with_terminal(terminal, bundle, steps):
    """One-shot Claude turn for the repair loop: JSON only, no tools, bundle on stdin."""
    from .terminal import SETTINGS, launch_config
    from .store import encode
    import json as _json
    import sys
    from pathlib import Path
    import subprocess
    from . import terminal as terminal_mod

    if not terminal.executable:
        raise ValueError("Claude Code is not installed on this workstation")
    if not terminal.ask_lock.acquire(blocking=False):
        raise ValueError("Claude is already working on a request. Wait for it to finish.")
    try:
        history = ""
        if steps:
            history = "\nSteps already taken:\n" + "\n".join(
                f"- #{s['n']} {s['action']}: {s.get('result')}" for s in steps)
        prompt = CONNECTION_PROMPT + history + "\nReturn one JSON action now."
        config, env, cwd = launch_config(terminal.database, terminal.workspace, terminal.executable, tools=False)
        config["argv"] += ["--print", "--output-format", "json", "--no-session-persistence",
                           "--max-turns", "1", prompt]
        reply = subprocess.run([sys.executable, "-I", str(Path(terminal_mod.__file__).with_name("sandbox.py")),
                                encode(config)], cwd=cwd, env=env, input=bundle,
                               capture_output=True, encoding="utf-8", errors="replace", timeout=90)
        try:
            result = _json.loads(reply.stdout)
        except _json.JSONDecodeError:
            result = None
        answer = result.get("result") if isinstance(result, dict) and not result.get("is_error") else None
        if reply.returncode or not isinstance(answer, str) or not answer.strip():
            raise ValueError("Claude Code did not complete the request. Check its sign-in and network connection.")
        return answer.strip()
    except subprocess.TimeoutExpired:
        raise ValueError("Claude did not reply in time. You can try again.") from None
    finally:
        terminal.ask_lock.release()
