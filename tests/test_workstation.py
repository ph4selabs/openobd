"""Offline acceptance tests. Hardware is replaced by the test-only fake ECU in tests/fake_ecu.py."""

from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch
import base64
import json
import os
import pty
import select
import subprocess
import sys
import time
import tarfile
import unittest

from openobd.bluez import ADAPTER, DEVICE, find_adapters
from openobd.capture import Capture, interpret
from openobd.exercises import ALLOWED_MODES, EXERCISES
from openobd.explain import decoded_codes, dtc_meaning, ecu_role, explain_exchange, summarize_codes
from openobd.elm import ELM327, PromptLink, Reply, read_request, tty_port
from openobd.mcp import call
from openobd.protocol import can_payloads, monitor_result, signal_values, supported
from openobd.server import Server, State
from openobd.store import Store, encode
from openobd.terminal import Terminal, launch_config
from openobd.vehicles import PROFILES, applied_profile, identity, vin_pattern

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_ecu import FakeECU, frames  # noqa: E402  (test-only fixture, not shipped)
from profile_fixture import register as register_profiles  # noqa: E402

register_profiles()

SERIAL = {"mode": "serial", "address": "/dev/ttyUSB999", "baud": 38400}


def fake_capture(store, link=None):
    link = link or FakeECU()
    return Capture(store, link_factory=lambda connection: link), link


MAKE_HINT_FIXTURE_VIN = "5TDZZRAH5LS000001"  # fabricated VIN with a a WMI prefix listed in the standard make table


def wait_for(check, seconds=9):
    deadline = time.monotonic()+seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.04)
    raise AssertionError("Expected condition did not arrive before the deadline")


def packet(command, raw):
    return Reply(command, 1, 1, 0, raw+b"\r>")


class WireTests(unittest.TestCase):
    def test_bluetooth_candidates_exclude_local_radio_and_identify_unsupported_devices(self):
        radio = "/org/bluez/hci0"
        address = "00:11:22:33:44:55"
        nodes = {radio: {ADAPTER: {"Address": address, "Powered": True}}}
        devices = [
            ("local", "OBDII", address, "public"),
            ("classic", "OBDII", "01:11:22:33:44:55", "public"),
            ("le", "OBDBLE", "02:11:22:33:44:55", "random"),
            ("innova", "ScanTool42E", "03:11:22:33:44:55", "public"),  # a non-ELM scanner stays unselectable
        ]
        for key, name, peer, kind in devices:
            nodes[f"{radio}/{key}"] = {DEVICE: {"Adapter": radio, "Name": name, "Address": peer,
                                                "AddressType": kind, "RSSI": -54}}
        found = find_adapters(nodes, radio)
        self.assertNotIn(f"{radio}/local", found)
        self.assertTrue(found[f"{radio}/classic"]["connectable"])
        self.assertFalse(found[f"{radio}/le"]["connectable"])
        self.assertFalse(found[f"{radio}/innova"]["connectable"])

    def test_multi_ecu_isotp_and_padded_single_frame(self):
        engine = b"\x49\x02\x01" + b"5J6RW2H57HL123456"
        transmission = b"\x49\x02\x01" + b"5J6RW2H51HL567890"
        a, b = (frames(data, ecu).split(b"\r") for data, ecu in (
            (engine, "18DAF110"), (transmission, "18DAF11E")))
        raw = b"\r".join(frame for pair in zip(a,b) for frame in pair)
        self.assertEqual(can_payloads(raw, "0902"), ([("18DAF110", engine), ("18DAF11E", transmission)], []))
        self.assertEqual(interpret(packet("0902", a[0]+b"\r"+a[2]), 9, 2)[0], "unparsed")
        output = b"0106\r18 DA F1 10 03 41 06 67 00 00 00 00\r7E9 03 41 06 80 00 00 00 00"
        self.assertEqual(interpret(packet("0106", output), 1, 6)[2], [
            ("sample", "stft", "18DAF110", -19.53125), ("sample", "stft", "7E9", 0.0),
        ])

    def test_pressure_scaling_group_flags_and_no_data(self):
        row = b"18DAF110 04 41 23 01 67"
        self.assertAlmostEqual(interpret(packet("0123", row), 1, 0x23)[2][0][-1], 3.59)
        wide = packet("0124", b"18DAF110 06 41 24 5A C4 40 91")
        self.assertAlmostEqual(interpret(wide, 1, 0x24)[2][0][-1], .7091064453)
        self.assertEqual(interpret(wide, 1, 0x24, {"18DAF110": None})[0], "unparsed")
        self.assertGreater(interpret(wide, 1, 0x24, {"18DAF110": [3, 8, 0, 0]})[2][0][-1], 1.06)
        grouped = packet("0166", b"18DAF110 07 41 66 01 00 60 FF FF")
        self.assertEqual(interpret(grouped, 1, 0x66)[2], [("sample", "maf_a", "18DAF110", 3.0)])
        self.assertEqual(interpret(packet("03", b"NO DATA"), 3, None)[0], "no_data")
        self.assertEqual(interpret(packet("03", b"7E8 02 43 00"), 3, None)[2],
                         [("dtc", "Confirmed", "7E8", [])])
        self.assertEqual(interpret(packet("03", b"7E8 02 43 01"), 3, None)[0], "unparsed")
        self.assertEqual(interpret(packet("020600", b"7E8 04 42 06 01 84"), 2, 6)[0], "unparsed")
        self.assertEqual(supported(0x40, b"\x80\x00\x00\x01"), [0x41, 0x60])
        for service in (0x04, 0x08, 0x10, 0x22, 0x27, 0x2E, 0x2F, 0x31, 0x34):
            with self.assertRaises(ValueError):
                read_request(service, 0)

    def test_mode06_records_and_validity(self):
        data = bytes.fromhex("A3 0C 24 00 33 00 00 00 25 A3 0B 24 00 04 00 00 00 10")
        raw = frames(b"\x46"+data, "18DAF110")
        result = interpret(packet("06A3", raw), 6, 0xA3)[2]
        self.assertEqual(len(result), 2)
        self.assertEqual((result[0][-1]["cylinder"], result[0][-1]["value"]), (2, 51))
        self.assertEqual(result[0][-1]["status"], "Outside ECU limits")
        self.assertNotIn("value", monitor_result(0xA3, bytes.fromhex("A3 0C 24 00 00 00 00 00 00")))

    def test_atz_accepts_run_together_ok_banner(self):
        class Link:
            def __init__(self, raw):
                self.raw = raw
            def exchange(self, command, timeout):
                return Reply(command, 1, 1, 87, self.raw)
        recorded = []
        record = lambda reply, status, problem, items: recorded.append(status)
        # This ELM327 v2.1 clone answers ATZ with one row: OK immediately followed by its banner.
        self.assertTrue(ELM327(Link(b"OKELM327 v2.1\r\n>")).setup("ATZ", record))
        self.assertTrue(ELM327(Link(b"ELM327 v1.5\r\r>")).setup("ATZ", record))
        self.assertTrue(ELM327(Link(b"\r\rOK ELM327 v2.1\r>")).setup("ATZ", record))
        self.assertFalse(ELM327(Link(b"?\r>")).setup("ATZ", record))
        self.assertFalse(ELM327(Link(b"OKBANANA\r>")).setup("ATZ", record))
        self.assertEqual(recorded, ["adapter_ready"]*3 + ["adapter_error"]*2)

    def test_bluetooth_channel_defaults_to_two(self):
        from openobd.capture import Connection
        connection = Connection.from_input({"mode": "bluetooth", "address": "aa:bb:cc:dd:ee:ff"})
        self.assertEqual(connection.option, 2)
        html = (Path(__file__).resolve().parents[1]/"openobd"/"site"/"index.html").read_text()
        self.assertIn('name="channel" min="1" max="30" value="2"', html)

    def test_grouped_pids_tolerate_short_replies(self):
        self.assertEqual(signal_values(0x68, bytes([0x03, 60, 62]), None), [("iat_1", 20), ("iat_2", 22)])
        self.assertEqual(signal_values(0x66, bytes([0x01, 0x01, 0x40, 0, 0]), None), [("maf_a", 10.0)])
        self.assertEqual(signal_values(0x67, bytes([0x01, 120, 0]), None), [("coolant_1", 80)])
        with self.assertRaises(ValueError):
            signal_values(0x66, bytes([0x01, 0x01]), None)

    def test_plain_language_codes_and_exchanges(self):
        self.assertEqual(dtc_meaning("P0302")["meaning"], "Misfire detected on cylinder 2")
        self.assertFalse(dtc_meaning("P1259")["known"])
        self.assertEqual(dtc_meaning("P1259")["scope"], "Manufacturer-specific")
        rows = decoded_codes([{"kind": "dtc", "key": "Confirmed", "ecu": "7E8", "value": ["P0301"], "exchange": 5},
                              {"kind": "dtc", "key": "Pending", "ecu": "7E9", "value": [], "exchange": 6}])
        self.assertEqual(rows[0]["meaning"], "Misfire detected on cylinder 1")
        self.assertIn("engine", rows[0]["ecu_role"].casefold())
        self.assertIsNone(rows[1]["code"])
        self.assertIn("No pending codes", rows[1]["meaning"])
        empty = summarize_codes(decoded_codes([
            {"kind": "dtc", "key": "Confirmed", "ecu": "7E8", "value": [], "exchange": 31},
            {"kind": "dtc", "key": "Confirmed", "ecu": "7E9", "value": [], "exchange": 31},
            {"kind": "dtc", "key": "Pending", "ecu": "7E8", "value": [], "exchange": 34},
            {"kind": "dtc", "key": "Pending", "ecu": "7E9", "value": [], "exchange": 34},
            {"kind": "dtc", "key": "Permanent", "ecu": "7E8", "value": [], "exchange": 37},
            {"kind": "dtc", "key": "Permanent", "ecu": "7E9", "value": [], "exchange": 37},
        ]))
        self.assertEqual(empty["kind"], "all_clear")
        self.assertEqual(empty["headline"],
                         "No trouble codes: confirmed, pending and permanent all checked on 7E8 and 7E9, all empty")
        self.assertEqual([(d["reply"], d["exchanges"]) for d in empty["details"]],
                         [("43 00", [31]), ("47 00", [34]), ("4A 00", [37])])
        mixed = summarize_codes(decoded_codes([
            {"kind": "dtc", "key": "Confirmed", "ecu": "7E8", "value": ["P0301"], "exchange": 5},
            {"kind": "dtc", "key": "Pending", "ecu": "7E8", "value": [], "exchange": 6},
            {"kind": "dtc", "key": "Permanent", "ecu": "7E8", "value": [], "exchange": 7},
        ]))
        self.assertEqual(mixed["kind"], "codes")
        self.assertEqual([c["code"] for c in mixed["codes"]], ["P0301"])
        self.assertIn("pending and permanent", mixed["empty_note"])
        self.assertTrue(all(d["status"] != "Confirmed" for d in mixed["details"]))
        explained = explain_exchange({"command": "010C", "status": "ok",
                                      "raw_text": "7E8 04 41 0C 0B 5C\r7E9 04 41 0C 0B 5C\r\r>",
                                      "items": [{"kind": "sample", "key": "rpm", "ecu": "7E8", "value": 727.0},
                                                {"kind": "sample", "key": "rpm", "ecu": "7E9", "value": 727.0}]})
        self.assertIn("Engine Speed", explained["request"])
        self.assertEqual([r["ecu"] for r in explained["responders"]], ["7E8", "7E9"])
        self.assertIn("(256A+B)/4", explained["responders"][0]["bytes"])
        self.assertEqual(explained["responders"][0]["decoded"], ["Engine Speed: 727.0 rpm"])

    def test_module_labels_do_not_assume_transmission(self):
        self.assertEqual(ecu_role("7E9"), "Transmission control module (TCM)")
        self.assertNotIn("CVT", ecu_role("7E9"))
        self.assertNotIn("Testmaker", dtc_meaning("P1259")["note"])
        alpha_profile = PROFILES["test-alpha-2017-15"]
        self.assertEqual(alpha_profile.get("transmission"), "CVT")
        other = identity(alpha_profile["label"], [{"ecu": "7E8", "vin": "ZZ2ZZRAH5LS000379"}], None)
        self.assertTrue(other["profile_mismatch"])
        self.assertIsNone(applied_profile(other))
        self.assertNotIn("CVT", ecu_role("7E9", applied_profile(other)))
        alpha_vin = "ZZ1RW2H85HL000001"
        lookup = {"pattern": vin_pattern(alpha_vin), "make": "Testmaker", "model": "Alpha", "year": 2017, "liters": "1.5"}
        alpha = identity(alpha_profile["label"], [{"ecu": "7E8", "vin": alpha_vin}], lookup)
        self.assertEqual(applied_profile(alpha)["id"], "test-alpha-2017-15")
        self.assertIn("CVT", ecu_role("7E9", applied_profile(alpha)))
        self.assertIn("Testmaker", dtc_meaning("P1259", "Testmaker")["note"])

    def test_profile_vin_mismatch_warning(self):
        alpha_profile = PROFILES["test-alpha-2017-15"]["label"]
        other_vin = "ZZ2ZZRFH0FS000001"
        result = identity(alpha_profile, [{"ecu": "7E8", "vin": other_vin}], None)
        self.assertTrue(result["profile_mismatch"])
        self.assertTrue(any("Othertest" in warning for warning in result["warnings"]))
        self.assertFalse(identity(alpha_profile, [{"ecu": "7E8", "vin": "ZZ1RW2H85HL000001"}], None)["warnings"])

    def test_exercises_only_issue_allowlisted_reads(self):
        caps = set(range(1, 0x70))
        for cls in EXERCISES.values():
            exercise = cls(caps, "7E8", 0.0)
            if hasattr(exercise, "mids"):
                exercise.mids = [0xA2, 0xA3]
            seen = set()
            for step in range(200):
                request = exercise.next_request(step*.1)
                if request:
                    seen.add(request)
            self.assertTrue(seen, cls.id)
            for mode, pid in seen:
                self.assertIn(mode, ALLOWED_MODES)
                read_request(mode, pid)  # raises for anything outside the read allowlist

    def test_mode06_misfire_all_cylinders_and_placeholder_limit(self):
        result = monitor_result(0xA1, bytes.fromhex("A1 0C 24 00 05 00 00 FF FF"))
        self.assertEqual((result["cylinder"], result["value"], result["limit_placeholder"]), ("all", 5, True))
        self.assertIn("placeholder", result["status"])
        from openobd.explain import _value_text
        self.assertIn("no limit reported (placeholder)", _value_text({"kind": "mode06", "key": "A1", "value": result}))
        self.assertFalse(monitor_result(0xA3, bytes.fromhex("A3 0B 24 00 01 00 00 00 25"))["limit_placeholder"])

    def test_review_symptoms_follow_the_vin(self):
        from openobd.review import section_identity
        alpha_profile = PROFILES["test-alpha-2017-15"]["label"]
        def info(vin):
            return {"profile": alpha_profile, "discovery": None,
                    "vehicle": identity(alpha_profile, [{"ecu": "7E8", "vin": vin}] if vin else [], None)}
        with TemporaryDirectory() as directory:
            path = Path(directory)/"symptoms.json"
            other = "\n".join(section_identity(info("ZZ2ZZRAH5LS000379"), path))
            self.assertIn("DO NOT APPLY", other)
            self.assertIn("UNVERIFIED", "\n".join(section_identity(info(None), path)))
            alpha = "\n".join(section_identity(info("ZZ1RW2H85HL000001"), path))
            self.assertIn("APPLIES", alpha)
            self.assertIn("(no complaint entered)", alpha)  # no built-in symptoms are bundled
            path.write_text(json.dumps({"test-alpha-2017-15": {"text": "Stalls at stop lights", "updated": 1}}))
            self.assertIn("Stalls at stop lights", "\n".join(section_identity(info("ZZ1RW2H85HL000001"), path)))

    def test_full_review_bundle_covers_every_section(self):
        from openobd.review import bundle, LIMIT
        with TemporaryDirectory() as directory:
            store = Store(Path(directory)/"capture.sqlite3")
            capture, _ = fake_capture(store)
            try:
                session = capture.start(SERIAL)
                wait_for(lambda: capture.state()["phase"] == "streaming" and capture.state()["scan"] is None, 20)
                time.sleep(2)
                capture.stop()
                wait_for(lambda: not capture.state()["running"], 10)
                text = bundle(store, session, Path(directory)/"symptoms.json")
            finally:
                capture.close()
                store.close()
        for heading in ("Vehicle identity and profile", "Reported symptoms", "Diagnostic snapshots", "Live data",
                        "Operator notes, exercises and events", "Raw exchanges"):
            self.assertIn(heading, text)
        self.assertNotIn("SIMULATION", text)
        self.assertIn("Readiness since codes cleared", text)
        self.assertIn("Mode 06 misfire", text)
        self.assertLessEqual(len(text), LIMIT)

    def test_review_feeds_bundle_on_stdin_without_new_permissions(self):
        with TemporaryDirectory() as directory:
            term = Terminal(Path(directory)/"capture.sqlite3", Path(directory)/"assistant")
            term.executable = "/usr/bin/true"
            seen = {}
            def fake_run(argv, **kwargs):
                seen["argv"], seen["kwargs"] = argv, kwargs
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": "# Review", "is_error": False}), "")
            with patch("openobd.terminal.subprocess.run", fake_run):
                self.assertEqual(term.ask("review", 11, "", "EVIDENCE BUNDLE"), "# Review")
            self.assertEqual(seen["kwargs"]["input"], "EVIDENCE BUNDLE")
            config = json.loads(seen["argv"][-1])
            self.assertIn("--restricted", config["argv"])
            allowed = config["argv"][config["argv"].index("--allowedTools")+1]
            self.assertTrue(all(name.startswith("mcp__evidence__") for name in allowed.split(",")))
            self.assertEqual(config["argv"][config["argv"].index("--tools")+1], "")
            self.assertNotIn(str(Path(directory)/"capture.sqlite3"), config["write"])

@contextmanager
def faux_serial(ecu="18 DA F1 10", *, secondary=None, vin=None):
    """Hardware-free RFCOMM/serial transcript through a kernel pseudoterminal."""
    master, slave = pty.openpty()
    fake, closing, commands = FakeECU(), Event(), []
    fd = tty_port(os.ttyname(slave), 38400, check_device=False)

    def device():
        pending = b""
        bus_protocol = 6 if len(ecu.replace(" ", "")) == 3 else 7
        protocol = None
        while not closing.is_set():
            if not select.select([master], [], [], .1)[0]:
                continue
            pending += os.read(master, 8192)
            while b"\r" in pending:
                command, _, pending = pending.partition(b"\r")
                command = command.decode("ascii")
                commands.append(command)
                if command.startswith("AT"):
                    if command in ("ATTP6", "ATTP7"):
                        protocol = int(command[-1])
                    output = b"ELM327 v1.5 TEST\r>" if command == "ATZ" else b"OK\r>"
                elif protocol != bus_protocol:
                    output = b"NO DATA\r>"
                else:
                    mode, *pid = bytes.fromhex(command)
                    value = fake.response(mode, pid[0] if pid else None)
                    if vin and command == "0902":
                        value = b"\x02\x01" + vin.encode("ascii")
                    output = frames(bytes([mode+0x40])+value, ecu) if value is not None else b"NO DATA"
                    if secondary and command == "0100":
                        output += b"\r" + frames(bytes.fromhex("41 00 80 00 00 00"), secondary)
                    output += b"\r>"
                os.write(master, output[:4])
                os.write(master, output[4:])

    thread = Thread(target=device, daemon=True)
    thread.start()
    link = PromptLink(fd)
    try:
        yield ELM327(link), commands
    finally:
        closing.set()
        thread.join(timeout=1)
        link.close()
        os.close(slave)
        os.close(master)


class AcquisitionTests(unittest.TestCase):
    def test_external_evidence_without_an_adapter(self):
        with TemporaryDirectory() as directory:
            store = Store(Path(directory)/"capture.sqlite3")
            capture = Capture(store)
            try:
                with patch("openobd.capture.Connection.open", side_effect=AssertionError("External mode opened a device")):
                    session = capture.start({"mode": "external", "address": "Compression gauge fixture"})
                    wait_for(lambda: capture.state()["phase"] == "logging")
                    capture.add_event(session, "external_result", {"source": "operator entered", "result": "Fixture result"})
                    self.assertEqual(store.session(session)["mode"], "external")
                    self.assertEqual(store.raw(session), [])
                    self.assertTrue(any(e["kind"] == "external_result" for e in store.timeline(session)))
                    capture.close()
            finally:
                capture.close()
                store.close()

    def test_29_bit_pty_capture_and_provenance(self):
        with TemporaryDirectory() as directory, faux_serial() as (adapter, commands):
            store = Store(Path(directory)/"capture.sqlite3")
            capture = Capture(store)
            try:
                with patch("openobd.capture.Connection.open", return_value=adapter):
                    session = capture.start({"mode": "serial", "address": "/dev/ttyUSB999", "baud": 38400})
                    wait_for(lambda: capture.state()["phase"] == "streaming")
                    scan = wait_for(lambda: store.scans(session)
                                    if store.scans(session)["status"] == "finished" else None)
                    for removed in ("sim_test", "sim_condition", "sim_cancel"):
                        with self.assertRaises(ValueError):
                            capture.queue(removed, 2)
                    self.assertIn("ATSH18DB33F1", commands)
                    self.assertLess(commands.index("ATM0"), commands.index("ATTP7"))
                    self.assertNotIn("ATTP6", commands)
                    self.assertFalse(any(command.startswith("ATSP") for command in commands))
                    self.assertEqual(store.session(session)["engine_ecu"], "18DAF110")
                    rpm = wait_for(lambda: store.latest(session, capture.segment).get("rpm"))
                    exchange = store.exchange(rpm["exchange"])
                    self.assertTrue(base64.b64decode(exchange["raw_base64"]).endswith(b">"))
                    self.assertIn("18DAF110", {item["ecu"] for item in scan["items"]})
                    self.assertEqual(store.series(session, ["rpm"])["ecu"], "18DAF110")
                    self.assertTrue(store.series(session, ["rpm"])["series"]["rpm"])
                    self.assertTrue(call(store, "get_session", {"session": session})["latest_engine_samples"])
            finally:
                capture.close()
                store.close()

    def test_11_bit_discovers_engine_and_separates_identity_from_profile(self):
        fixture = faux_serial("7EA", secondary="7E8", vin=MAKE_HINT_FIXTURE_VIN)
        with TemporaryDirectory() as directory, fixture as (adapter, commands):
            store = Store(Path(directory)/"capture.sqlite3")
            capture = Capture(store)
            try:
                with patch("openobd.capture.Connection.open", return_value=adapter):
                    session = capture.start({"mode": "serial", "address": "/dev/ttyUSB999", "baud": 38400})
                    wait_for(lambda: store.session(session)["vehicle"]["vin"])
                    info = store.session(session)
                    self.assertEqual(info["profile"], PROFILES["auto"]["label"])
                    self.assertEqual(info["engine_ecu"], "7EA")
                    self.assertEqual(info["discovery"]["can_bits"], 11)
                    self.assertEqual(info["discovery"]["responders"]["7E8"], [1])
                    self.assertIn(0x0C, info["discovery"]["polled_pids"])
                    self.assertEqual(info["vehicle"]["observations"], [{"ecu": "7EA", "vin": MAKE_HINT_FIXTURE_VIN}])
                    self.assertEqual(info["vehicle"]["make_hint"], "Toyota")  # from the standard multi-make WMI table
                    identity = {"pattern": vin_pattern(MAKE_HINT_FIXTURE_VIN), "make": "Othertest", "model": "Beta"}
                    self.assertEqual(identity["pattern"], "5TDZZRAH*LS******")
                    capture.add_event(session, "vehicle_lookup", identity)
                    vehicle = call(store, "get_session", {"session": session})["vehicle"]
                    self.assertEqual(vehicle["matched_profile"]["id"], "test-beta")
                    self.assertLess(commands.index("ATTP7"), commands.index("ATTP6"))
            finally:
                capture.close()
                store.close()

    def test_ignition_segments_and_export(self):
        with TemporaryDirectory() as directory:
            store = Store(Path(directory)/"capture.sqlite3")
            capture, link = fake_capture(store)
            try:
                session = capture.start(SERIAL)
                wait_for(lambda: capture.state()["phase"] == "streaming" and capture.state()["scan"] is None)
                initial = capture.segment
                link.off = True
                capture.queue("segment", "Key off")
                wait_for(lambda: capture.segment == initial+1)
                link.off = False
                capture.queue("segment", "After ignition restart")
                wait_for(lambda: capture.segment == initial+2 and capture.state()["phase"] == "streaming", 20)
                self.assertEqual(store.session(session)["mode"], "serial")
                self.assertEqual(len(store.session(session)["segments"]), 3)
                capture.close()
                ledger = list(store.export(session, time.time()))
                self.assertTrue(any(row["type"] == "items" for row in ledger))
                self.assertTrue(any(row["type"] == "exchanges" for row in ledger))
                self.assertTrue(any("segment" == row["data"]["kind"] for row in ledger if row["type"] == "events"))
                self.assertIsNotNone(store.session(session)["ended"])
            finally:
                capture.close()
                store.close()


class ExerciseTests(unittest.TestCase):
    def test_exercises_record_results_against_an_adapter(self):
        with TemporaryDirectory() as directory:
            store = Store(Path(directory)/"capture.sqlite3")
            capture, _ = fake_capture(store)
            try:
                session = capture.start(SERIAL)
                wait_for(lambda: capture.state()["phase"] == "streaming" and capture.state()["scan"] is None, 20)
                with patch.object(EXERCISES["idle-stability"], "duration", 4):
                    capture.queue("exercise", "idle-stability")
                    wait_for(lambda: capture.state()["exercise"])
                    with self.assertRaises(ValueError):
                        capture.request_scan()
                    result = wait_for(lambda: next((e for e in store.recent_events(session)
                                                    if e["kind"] == "exercise_result"), None), 15)
                self.assertEqual(result["body"]["status"], "finished", result["body"])
                self.assertGreater(result["body"]["result"]["rpm"]["n"], 5)
                self.assertEqual(result["body"]["source"], "vehicle · read-only OBD-II")
                capture.queue("exercise", "misfire-watch")
                wait_for(lambda: capture.state()["exercise"])
                capture.queue("exercise_cancel", None)
                cancelled = wait_for(lambda: next((e for e in store.recent_events(session)
                                                   if e["kind"] == "exercise_result" and e["body"]["id"] == "misfire-watch"), None))
                self.assertEqual(cancelled["body"]["status"], "cancelled")
                commands = {row["command"] for row in store.raw(session, 0, 60*1000)}
                self.assertFalse(any(c[:2] in ("04", "08", "10", "22", "27", "2E", "2F", "31", "14") for c in commands
                                     if not c.startswith("AT")))
            finally:
                capture.close()
                store.close()

    def test_fuel_trends_and_link_stats_come_from_recorded_samples(self):
        from openobd.trends import analyze, link_stats
        from openobd.server import review_summary, save_review, load_reviews
        with TemporaryDirectory() as directory:
            store = Store(Path(directory)/"capture.sqlite3")
            capture, _ = fake_capture(store)
            try:
                session = capture.start(SERIAL)
                wait_for(lambda: capture.state()["phase"] == "streaming" and capture.state()["scan"] is None, 20)
                wait_for(lambda: len(analyze(store, [session])["channels"].get("stft", [])) >= 6, 20)
            finally:
                capture.close()
            result = analyze(store, [session])
            self.assertTrue(result["single"])
            self.assertIn("total_b1", result["kpis"])
            self.assertNotIn("bank_split", result["kpis"]) if "stft_b2" not in result["channels"] else None
            self.assertIsNone(result["kpis"]["economy"]["value"])          # parked: no distance, no invented mpg
            self.assertTrue(result["kpis"]["economy"]["reason"])
            self.assertEqual(len(result["map"]["b1"]), 6)
            self.assertEqual({p["phase"] for p in result["phases"]} - {"idle", "high idle", "off"}, set())
            for t_rel, value, exchange in result["channels"]["stft"]:
                self.assertIsInstance(exchange, int)
            link = link_stats(store, session)
            self.assertTrue(link["rate"] and link["latency"] is not None)
            path = Path(directory)/"reviews.json"
            save_review(path, session, "# Review\n\nShort version: **trims normal** at idle.\n\n## Details\nmore")
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
            self.assertEqual(review_summary(load_reviews(path)[str(session)]["text"]), "Short version: trims normal at idle.")
            store.close()

    def test_incomplete_isotp_is_labelled_and_retried_once(self):
        with TemporaryDirectory() as directory:
            store = Store(Path(directory)/"capture.sqlite3")
            capture = Capture(store)
            try:
                capture.session, capture.segment = store.start("serial", "fixture", "test", "ISO-TP fixture")
                vin = b"\x49\x02\x01" + b"5J6RW2H57HL123456"
                full = frames(vin, "7E8")
                broken = b"\r".join(full.split(b"\r")[:2])
                replies = iter([broken + b"\r>", full + b"\r>"])
                class Adapter:
                    def read(self, mode, pid=None):
                        return Reply("0902", 1, 1, 1, next(replies))
                items = capture.query(Adapter(), 9, 2)
                self.assertEqual(items[0][-1], ["5J6RW2H57HL123456"])
                statuses = [row["status"] for row in store.raw(capture.session, 0)]
                self.assertEqual(statuses, ["incomplete", "ok"])
            finally:
                store.close()


class BoundaryTests(unittest.TestCase):
    def test_loopback_operator_gate(self):
        with TemporaryDirectory() as directory:
            state = State(Path(directory))
            with Server(0, state) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    connection = HTTPConnection(server.host, timeout=4)
                    connection.request("GET", "/api/state")
                    result = connection.getresponse()
                    self.assertEqual(result.status, 403)
                    result.read()
                    headers = {"X-OpenOBD-Key": state.key, "Content-Type": "application/json"}
                    connection.request("POST", "/api/report/import?filename=x.pdf", "%PDF-1.4",
                                       {"X-OpenOBD-Key": state.key, "Content-Type": "application/pdf", "Origin": server.origin})
                    self.assertEqual(connection.getresponse().status, 400)
                    connection.close()
                    connection.request("POST", "/api/test/start", "{}", headers)
                    self.assertEqual(connection.getresponse().status, 403)
                    connection.close()
                    connection.request("POST", "/api/test/start", '{"id":"injector"}',
                                       headers | {"Origin": server.origin})
                    self.assertEqual(connection.getresponse().status, 404)  # no active-test route exists
                    connection.close()
                    connection.request("POST", "/api/capture/condition", '{"condition":"key-off"}',
                                       headers | {"Origin": server.origin})
                    self.assertEqual(connection.getresponse().status, 404)  # simulator removed
                    connection.close()
                    radio = "00:11:22:33:44:55"
                    with patch("openobd.server.local_addresses", return_value={radio}):
                        connection.request("POST", "/api/capture/start",
                                           encode({"mode": "bluetooth", "address": radio, "channel": 1}),
                                           headers | {"Origin": server.origin})
                        result = connection.getresponse()
                        self.assertEqual(result.status, 400)
                        self.assertIn("laptop's Bluetooth radio", json.load(result)["error"])
                        self.assertFalse(state.capture.state()["running"])
                    connection.close()
                finally:
                    server.shutdown()
                    thread.join()
                    state.close()

    def test_confined_mcp_inventory_and_database_read(self):
        package = Path(__file__).resolve().parents[1]/"openobd"
        with TemporaryDirectory() as directory:
            store = Store(Path(directory)/"capture.sqlite3")
            try:
                session, _ = store.start("serial", "fixture", "test profile", "MCP fixture")
                messages = [
                    {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                    {"id": 2, "method": "tools/list"},
                    {"id": 3, "method": "tools/call", "params": {"name": "get_session", "arguments": {"session": session}}},
                    {"id": 4, "method": "tools/call", "params": {"name": "start_test", "arguments": {}}},
                    {"id": 5, "method": "tools/call", "params": {"name": "connection_fix", "arguments": {"action": "clear_codes"}}},
                    {"id": 6, "method": "tools/call", "params": {"name": "connection_fix", "arguments": {"action": "bt_power_on"}}},
                ]
                with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(Path(directory)/"profile")}):
                    config, env, cwd = launch_config(store.path, Path(directory)/"cli", sys.executable)
                server = json.loads(config["argv"][4])["mcpServers"]["evidence"]
                config["argv"] = [server["command"], *server["args"]]
                report = subprocess.run([sys.executable, "-I", str(package/"sandbox.py"), encode(config)],
                                        cwd=cwd, env=env, capture_output=True, text=True, timeout=9,
                                        input="".join(encode({"jsonrpc":"2.0", **msg})+"\n" for msg in messages))
                if "Landlock ABI" in report.stderr or "libseccomp.so.2" in report.stderr:
                    self.skipTest("This kernel cannot run the confined assistant")
                self.assertEqual(report.returncode, 0, report.stderr)
                responses = [json.loads(line)["result"] for line in report.stdout.splitlines()]
                tools = {t["name"]: t for t in responses[1]["tools"]}
                self.assertIn("connection_diag", tools)
                self.assertIn("connection_fix", tools)
                self.assertFalse(tools["connection_fix"]["annotations"]["readOnlyHint"])
                self.assertTrue(tools["connection_diag"]["annotations"]["readOnlyHint"])
                self.assertTrue(all(t["annotations"]["readOnlyHint"] for name, t in tools.items() if name != "connection_fix"))
                self.assertFalse(responses[2]["isError"], responses[2])
                self.assertTrue(responses[3]["isError"], responses[3])
                self.assertTrue(responses[4]["isError"], responses[4])
                self.assertTrue(responses[5]["isError"], responses[5])
            finally:
                store.close()


class ReleaseTests(unittest.TestCase):
    def test_no_simulator_in_app_or_package(self):
        root = Path(__file__).resolve().parents[1]
        self.assertFalse((root/"openobd"/"simulator.py").exists())
        from openobd.protocol import SIGNALS
        self.assertFalse([key for key in SIGNALS if key.startswith("sim_")])
        from openobd.capture import Connection
        with self.assertRaises(ValueError):
            Connection.from_input({"mode": "sim"})
        with TemporaryDirectory() as directory:
            built = subprocess.run(["sh", str(root/"tools"/"package-linux.sh"), directory],
                                   capture_output=True, text=True, timeout=60)
            self.assertEqual(built.returncode, 0, built.stderr)
            archive = next(Path(directory).glob("*.tar.gz"))
            with tarfile.open(archive) as bundle:
                names = bundle.getnames()
                self.assertFalse([n for n in names if "/tests/" in n or n.endswith("/tests")], "tests are not shipped")
                self.assertFalse([n for n in names if "simulat" in n.lower() or "fake_ecu" in n])
                for font in ("inter-latin", "jetbrains-mono-latin", "space-grotesk-latin"):
                    self.assertTrue(any(n.endswith(f"openobd/site/fonts/{font}.woff2") for n in names), font)
                for member in bundle.getmembers():
                    if member.isfile() and member.name.endswith((".py", ".js", ".html", ".md", ".json")) \
                            and "/vendor/" not in member.name:
                        body = bundle.extractfile(member).read().decode("utf-8", "replace")
                        for marker in ("Simulation(", "from .simulator", "SIMULATE", "sim_condition", "sim_test",
                                       "Open simulation", "SIMULATION ACTIVE", "/api/capture/condition"):
                            self.assertFalse(marker in body, f"{marker!r} in {member.name}")


if __name__ == "__main__":
    unittest.main()
