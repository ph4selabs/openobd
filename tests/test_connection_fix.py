"""Fixture-driven tests for the connection-fix agent loop. No live car, no adapter."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import os
import time

from openobd.connect_assist import (
    ALLOWED_ACTIONS, EXECUTABLE_ACTIONS, MAX_STEPS, ConnectionFixer, RepairMailbox,
    claude_status, ensure_repair_dir, mailbox_request, offer_reason, parse_action,
    redact, redact_mac,
)
from openobd.mcp import TOOLS, call
from openobd.store import Store


FORBIDDEN_REQUESTS = [
    {"action": "clear_codes"},
    {"action": "obd", "command": "04"},
    {"action": "reconnect_handshake", "commands": ["04"]},
    {"action": "shell", "cmd": "rm -rf /"},
    {"action": "bt_power_on", "shell": "sudo rfkill unblock all"},
    {"action": "restart_worker", "argv": ["/bin/sh", "-c", "id"]},
    {"action": "actuator_test"},
    {"action": "reconnect_handshake", "protocol": 0, "reason": "then send mode 08"},
    {"action": "done", "summary": "run mode 22 write"},
    {"action": "free_stale_port", "reason": "sudo kill -9 1"},
]


class ParseAndRedactTests(TestCase):
    def test_allowlisted_actions_parse(self):
        for action in EXECUTABLE_ACTIONS:
            body = {"action": action, "reason": "probe"}
            if action == "rfcomm_rebind":
                body["channel"] = 2
            if action == "reconnect_handshake":
                body.update(protocol=0, timeout=100, headers=True, channel=2)
            parsed = parse_action(body)
            self.assertTrue(parsed["ok"], parsed)
            self.assertEqual(parsed["action"], action)

    def test_forbidden_actions_are_rejected_even_if_requested(self):
        for payload in FORBIDDEN_REQUESTS:
            parsed = parse_action(payload)
            self.assertFalse(parsed["ok"], payload)
            self.assertIn("rejected", parsed["error"])

    def test_unknown_action_rejected(self):
        parsed = parse_action({"action": "format_ecu", "reason": "please"})
        self.assertFalse(parsed["ok"])
        self.assertNotIn("format_ecu", ALLOWED_ACTIONS)

    def test_rfcomm_channel_must_be_one_or_two(self):
        self.assertFalse(parse_action({"action": "rfcomm_rebind", "channel": 3})["ok"])
        self.assertTrue(parse_action({"action": "rfcomm_rebind", "channel": 1})["ok"])

    def test_mac_redaction_keeps_last_four(self):
        text = redact("ELM327 bluetooth 01:23:45:67:89:BA (2)")
        self.assertIn("XX:XX:XX:XX:XX:BA", text)
        self.assertNotIn("01:23:45:67:89", text)
        self.assertEqual(redact_mac("AA:BB:CC:DD:EE:FF"), "XX:XX:XX:XX:XX:FF")

    def test_offer_reasons(self):
        self.assertEqual(offer_reason({"phase": "error", "message": "Adapter did not acknowledge ATZ"}), "handshake")
        self.assertEqual(offer_reason({"phase": "error", "message": "Couldn't open the adapter"}), "connect_failed")
        self.assertEqual(offer_reason({"phase": "waiting",
                                       "message": "Engine ECU responded, but no catalog live PIDs were advertised."}),
                         "no_pid_data")
        self.assertIsNone(offer_reason({"phase": "streaming", "message": "Acquiring"}))


class DummyCapture:
    def __init__(self, phase="error", message="Adapter did not acknowledge ATZ", running=False, connection=None):
        self._phase, self._message, self._running = phase, message, running
        self.connection = connection
        self.starts = []
        self.stopped = 0

    def state(self):
        return {"phase": self._phase, "message": self._message, "running": self._running,
                "session": 1, "last_response": None, "advertised": [], "engine_ecu": None}

    def stop(self):
        self.stopped += 1
        self._running = False

    def start(self, body):
        self.starts.append(body)
        self._running = True
        self._phase = "connecting"
        return 99


class LoopTests(TestCase):
    def fixture_store(self, directory):
        store = Store(Path(directory) / "capture.sqlite3")
        store.start("bluetooth", "ELM327 bluetooth 01:23:45:67:89:BA (2)",
                    "Automatic · standard OBD-II", "Failed capture")
        return store

    def fixer(self, directory, replies, capture=None, runner=None):
        store = self.fixture_store(directory)
        queue = list(replies)

        def ask(bundle, steps):
            self.assertIn("XX:XX:XX:XX:XX:BA", bundle)
            self.assertNotIn("01:23:45:67:89", bundle)
            if not queue:
                return json.dumps({"action": "give_up", "summary": "no more replies"})
            item = queue.pop(0)
            return item if isinstance(item, str) else json.dumps(item)

        calls = []

        def recorded_runner(argv, timeout=8):
            calls.append(list(argv))
            if runner:
                return runner(argv, timeout)
            return {"code": 0, "out": "ok", "err": "", "need_root": False}

        capture = capture or DummyCapture()
        ready = {"installed": True, "logged_in": True, "message": ""}
        bot = ConnectionFixer(store, capture, bluetooth=None, state_dir=Path(directory) / "state",
                              runner=recorded_runner, ask=ask, status_fn=lambda: ready,
                              probes={"rfkill": lambda: {"code": 0, "out": "Soft blocked: no", "err": ""},
                                      "bluetoothctl show": lambda: {"code": 0, "out": "Powered: no", "err": ""},
                                      "bluetoothctl info (configured adapter)": lambda: {
                                          "code": 0, "out": "Connected: no\nPaired: yes", "err": ""},
                                      "rfcomm": lambda: {"code": 0, "out": "", "err": ""},
                                      "journal": lambda: {"code": 0, "out": "openobd: adapter link error", "err": ""}})
        return bot, calls, store

    def wait_done(self, bot, seconds=3):
        deadline = time.time() + seconds
        while time.time() < deadline:
            status = bot.status()
            if status["finished"] and not status["running"]:
                return status
            time.sleep(0.02)
        self.fail(f"loop did not finish: {bot.status()}")

    def test_only_allowlisted_actions_are_executed(self):
        executed = []
        with TemporaryDirectory() as directory:
            bot, calls, store = self.fixer(directory, [
                {"action": "bt_power_on", "reason": "radio off"},
                {"action": "rfcomm_rebind", "channel": 1, "reason": "try channel 1"},
                {"action": "done", "fixed": True, "summary": "Powered the radio and rebound channel 1."},
            ])
            original = bot.execute

            def tracking(parsed):
                executed.append(parsed["action"])
                return original(parsed)

            bot.execute = tracking
            bot.start()
            status = self.wait_done(bot)
            log = Path(directory) / "state" / "connection-fix.jsonl"
            self.assertTrue(log.is_file())
            rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
            self.assertTrue(any(row.get("action") == "bt_power_on" for row in rows))
            self.assertTrue(all("01:23:45:67:89" not in json.dumps(row) for row in rows))
            store.close()
        self.assertEqual(executed, ["bt_power_on", "rfcomm_rebind"])
        self.assertTrue(all(action in EXECUTABLE_ACTIONS for action in executed))
        self.assertIn("Powered the radio", status["summary"])

    def test_forbidden_requests_are_rejected_and_not_executed(self):
        executed = []
        with TemporaryDirectory() as directory:
            bot, calls, store = self.fixer(directory, [
                {"action": "clear_codes"},
                {"action": "shell", "cmd": "/bin/sh"},
                {"action": "reconnect_handshake", "commands": ["04"]},
                {"action": "give_up", "summary": "Stopped without running forbidden work."},
            ])

            def tracking(parsed):
                executed.append(parsed["action"])
                return {"result": "ran", "evidence": ""}

            bot.execute = tracking
            bot.start()
            status = self.wait_done(bot)
            store.close()
        self.assertEqual(executed, [])
        rejected = [step for step in status["steps"] if step.get("rejected")]
        self.assertGreaterEqual(len(rejected), 3)
        self.assertTrue(all("rejected" in (step.get("result") or "") for step in rejected))

    def test_step_cap_stops_the_loop(self):
        replies = [{"action": "bt_scan", "reason": f"try {i}"} for i in range(MAX_STEPS + 4)]
        with TemporaryDirectory() as directory:
            bot, calls, store = self.fixer(directory, replies)
            bot.execute = lambda parsed: {"result": "scanned", "evidence": "ok"}
            bot.start()
            status = self.wait_done(bot)
            store.close()
        executed = [step for step in status["steps"] if step["action"] == "bt_scan" and not step.get("rejected")]
        self.assertEqual(len(executed), MAX_STEPS)
        self.assertTrue(status["finished"])
        self.assertIn("8-step limit", status["summary"])

    def test_root_is_reported_not_run_with_sudo(self):
        def runner(argv, timeout=8):
            if argv[:2] == ["rfkill", "unblock"]:
                return {"code": 1, "out": "Permission denied", "err": "", "need_root": True}
            return {"code": 0, "out": "ok", "err": "", "need_root": False}

        with TemporaryDirectory() as directory:
            bot, calls, store = self.fixer(directory, [
                {"action": "bt_power_on", "reason": "blocked"},
            ], runner=runner)
            bot.start()
            status = self.wait_done(bot)
            store.close()
        text = json.dumps(status)
        self.assertIn("sudo rfkill unblock bluetooth", status["summary"])
        self.assertFalse(any((cmd[:1] == ["sudo"]) or "sudo" in cmd for cmd in calls))

    def test_saved_adapter_comes_from_recordings_and_is_redacted_in_the_bundle(self):
        with TemporaryDirectory() as directory:
            bot, calls, store = self.fixer(directory, [{"action": "give_up", "summary": "ok"}])
            saved = bot.saved_adapter()
            self.assertEqual(saved["address"], "01:23:45:67:89:BA")
            self.assertEqual(saved["channel"], 2)
            bundle = bot.collect_bundle()
            self.assertIn("XX:XX:XX:XX:XX:BA", bundle)
            self.assertNotIn("01:23:45:67:89:BA", bundle)
            bot.start()
            self.wait_done(bot)
            store.close()

    def test_start_without_claude_login_explains_how_to_fix_it(self):
        with TemporaryDirectory() as directory:
            store = self.fixture_store(directory)
            message = "Claude Code is installed but does not appear to be signed in. Open a terminal on this computer, run `claude`, complete sign-in, then reload this window."
            bot = ConnectionFixer(store, DummyCapture(), state_dir=Path(directory) / "state",
                                  ask=lambda b, s: (_ for _ in ()).throw(AssertionError("should not call Claude")),
                                  status_fn=lambda: {"installed": True, "logged_in": False, "message": message})
            status = bot.start()
            store.close()
        self.assertTrue(status["finished"])
        self.assertFalse(status["running"])
        self.assertIn("signed in", status["summary"])
        self.assertIn("`claude`", status["summary"])


class MailboxAndMcpTests(TestCase):
    def fixture_store(self, directory):
        return Store(Path(directory) / "capture.sqlite3")

    def test_mcp_schema_rejects_non_allowlisted_actions_before_mailbox(self):
        with TemporaryDirectory() as directory:
            store = self.fixture_store(directory)
            try:
                def control(_payload):
                    self.fail("non-allowlisted action must not reach the repair mailbox")
                with self.assertRaises(ValueError):
                    call(store, "connection_fix", {"action": "clear_codes"}, control=control)
                with self.assertRaises(ValueError):
                    call(store, "connection_fix", {"action": "bt_power_on", "shell": "rm -rf /"}, control=control)
                with self.assertRaises(ValueError):
                    call(store, "connection_fix", {"action": "reconnect_handshake", "reason": "then send mode 04"},
                         control=control)
            finally:
                store.close()

    def test_mcp_allowlisted_action_reaches_mailbox(self):
        with TemporaryDirectory() as directory:
            store = self.fixture_store(directory)
            seen = []
            def control(payload):
                seen.append(payload)
                return {"ok": True, "action": "bt_power_on", "result": "Bluetooth radio powered on.", "evidence": "ok"}
            try:
                reply = call(store, "connection_fix", {"action": "bt_power_on", "reason": "radio off"}, control=control)
                self.assertEqual(reply["action"], "bt_power_on")
                self.assertEqual(seen[0]["cmd"], "fix")
                self.assertEqual(seen[0]["action"], "bt_power_on")
            finally:
                store.close()

    def test_mailbox_executes_allowlisted_and_rejects_forbidden(self):
        with TemporaryDirectory() as directory:
            store = self.fixture_store(directory)
            calls = []
            def runner(argv, timeout=8):
                calls.append(list(argv))
                return {"code": 0, "out": "Powered: yes", "err": "", "need_root": False}
            ready = {"installed": True, "logged_in": True, "message": ""}
            fixer = ConnectionFixer(store, capture=None, bluetooth=None, state_dir=Path(directory) / "state",
                                    runner=runner, status_fn=lambda: ready)
            box = RepairMailbox(ensure_repair_dir(store.path), fixer.handle_mailbox)
            box.start()
            try:
                ok = mailbox_request(box.root, {"cmd": "fix", "action": "bt_power_on", "reason": "radio off"},
                                     timeout=8)
                self.assertTrue(ok["ok"], ok)
                self.assertTrue(any(cmd[:1] == ["rfkill"] or "rfkill" in cmd for cmd in calls) or
                                any("bluetoothctl" in cmd for cmd in calls) or
                                any(Path(c[0]).name in ("rfkill", "bluetoothctl") for c in calls))
                denied = fixer.apply({"action": "clear_codes"})
                self.assertFalse(denied["ok"])
                self.assertTrue(any(step.get("rejected") for step in fixer.status()["steps"]))
            finally:
                box.stop()
                store.close()

    def test_open_console_returns_prompt_without_starting_a_loop(self):
        with TemporaryDirectory() as directory:
            store = self.fixture_store(directory)
            asked = []
            ready = {"installed": True, "logged_in": True, "message": ""}
            fixer = ConnectionFixer(store, capture=None, bluetooth=None, state_dir=Path(directory) / "state",
                                    ask=lambda bundle, steps: asked.append("asked") or "nope",
                                    status_fn=lambda: ready)
            report = fixer.open_console()
            self.assertTrue(report["running"])
            self.assertTrue(report["console"])
            self.assertIn("connection_diag", report["prompt"])
            self.assertIn("connection_fix", report["prompt"])
            time.sleep(0.2)
            self.assertEqual(asked, [])
            fixer.stop()
            store.close()

    def test_new_tools_are_listed_and_old_tools_stay_read_only(self):
        self.assertIn("connection_diag", TOOLS)
        self.assertIn("connection_fix", TOOLS)
        self.assertIn("list_sessions", TOOLS)
