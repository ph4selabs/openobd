"""Single-owner, read-only ELM327 acquisition worker."""

from collections import deque
from dataclasses import dataclass
from pathlib import Path
from threading import Event, RLock, Thread
import logging
import re
import sqlite3
import time

from .exercises import EXERCISES
from .richtrim import RichTrimSuite, STEPS as RICH_STEPS
from .elm import ADAPTER_SETTINGS, BAUDS, DEVICE, ELM327, LinkError, PromptLink, bluetooth_port, tty_port
from .protocol import (BASES, CAN_ENGINE, CORE, INFO, PID_INTERVALS, can_payloads, dtc,
                       information, monitor_result, readiness, signal_values, supported, trouble_codes)
from .store import encode
from .vehicles import PROFILES


DTC_TYPES = {3: "Confirmed", 7: "Pending", 10: "Permanent"}
CONTROLS = ("segment", "exercise", "exercise_cancel", "richtrim", "suite_action")
ISOTP_ISSUES = ("incomplete ISO-TP", "interrupted ISO-TP", "invalid ISO-TP", "unexpected ISO-TP")


def text(value, limit, required=True):
    if not isinstance(value, str):
        raise ValueError("Expected text")
    value = value.strip()
    if (required and not value) or len(value) > limit or "\x00" in value:
        raise ValueError(f"Enter valid text up to {limit} characters")
    return value


@dataclass(frozen=True)
class Connection:
    mode: str
    address: str
    option: int
    scope: str

    @classmethod
    def from_input(cls, body):
        mode, scope = body.get("mode"), body.get("scope", "wide")
        if scope not in ("core", "wide"):
            raise ValueError("Select a valid acquisition scope")
        address = text(body.get("address", ""), 250)
        if mode == "external":
            return cls(mode, address, 0, "evidence")
        if mode == "serial" and re.fullmatch(DEVICE, address) and body.get("baud") in BAUDS:
            return cls(mode, address, int(body["baud"]), scope)
        channel = body.get("channel", 2)
        if (mode == "bluetooth" and re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", address)
                and type(channel) is int and 1 <= channel <= 30):
            return cls(mode, address.upper(), channel, scope)
        raise ValueError("Select a serial adapter path and baud, or a paired Bluetooth Classic MAC/channel")

    def source(self):
        if self.mode == "external":
            return f"Operator-entered · {self.address}"
        return f"ELM327 {self.mode} {self.address} ({self.option})"

    def open(self):
        fd = tty_port(self.address, self.option) if self.mode == "serial" else bluetooth_port(
            self.address, self.option
        )
        return ELM327(PromptLink(fd))


def interpret(reply, mode, pid, scales=None):
    if reply.fault:
        return "link_error", reply.fault, []
    responses, issues = can_payloads(reply.raw, reply.command)
    items = []
    negatives = []
    accepted = 0
    for ecu, payload in responses:
        if payload[:2] == bytes([0x7F, mode]):
            negatives.append(f"{ecu}: negative response {payload.hex(' ').upper()}")
            continue
        prefix = bytes([mode+0x40])
        if pid is not None:
            prefix += bytes([pid])
        if mode == 2:
            prefix += b"\x00"
        if not payload.startswith(prefix):
            issues.append(f"{ecu}: service, PID or freeze-frame echo mismatch")
            continue
        body = payload[len(prefix):]
        try:
            scale = scales.get(ecu, (0, 0, 0, 0)) if scales else (0, 0, 0, 0)
            decoded = decode_items(mode, pid, body, scale)
            items.extend((kind, key, ecu, value) for kind, key, value in decoded)
            accepted += 1
        except (ValueError, KeyError) as error:
            issues.append(f"{ecu}: {error}")
    if accepted:
        detail = "; ".join([*issues, *negatives]) or None
        return "partial" if detail else "ok", detail, items
    if negatives:
        return "negative", "; ".join(negatives+issues), []
    if not responses and issues == ["NO DATA"]:
        return "no_data", "No diagnostic response from the ECU", []
    return "unparsed", "; ".join(issues) or "Empty or unexpected adapter response", []


def decode_items(mode, pid, body, scale):
    if mode in DTC_TYPES:
        return [("dtc", DTC_TYPES[mode], trouble_codes(body))]
    if pid in BASES:
        return [("support", f"{mode:02X}:{pid:02X}", supported(pid, body))]
    if mode == 1 and pid == 1:
        return [("readiness", "since_clear", readiness(body))]
    if mode == 1 and pid == 0x41:
        return [("readiness", "this_cycle", readiness(body, this_cycle=True))]
    if mode == 1 and pid == 0x4F and len(body) == 4:
        return [("scale", "4F", list(body))]
    if mode == 2 and pid == 2 and len(body) == 2:
        return [("freeze", "trigger", dtc(body) if body != b"\0\0" else None)]
    if mode in (1, 2):
        return [("sample" if mode == 1 else "freeze", key, value) for key, value in signal_values(pid, body, scale)]
    if mode == 9:
        return [("info", INFO[pid], information(pid, body))]
    if mode == 6:
        payload = bytes([pid])+body
        if len(payload) % 9:
            raise ValueError("Incomplete Mode 06 monitor record")
        return [("mode06", f"{pid:02X}", monitor_result(pid, payload[i:i+9]))
                for i in range(0, len(payload), 9)]
    raise ValueError("Unknown response")


class Capture:
    def __init__(self, store, link_factory=None):
        # link_factory exists only so the test suite can supply a fake transport.
        self.store = store
        self.link_factory = link_factory
        self.lock = RLock()
        self.worker = None
        self.stop_flag = Event()
        self.scan_flag = Event()
        self.control = deque(maxlen=24)
        self.session = None
        self.segment = None
        self.connection = None
        self.phase = "idle"
        self.message = "Choose a connection to begin."
        self.scan = None
        self.advertised = []
        self.last_response = None
        self.exercise = None
        self.live_adapter = None
        self.engine = None
        self.can_format = None
        self.profile = PROFILES["auto"]["label"]
        self.resume_vin = None
        self.capabilities = {}
        self.scales = {}

    def state(self):
        with self.lock:
            return {"phase": self.phase, "message": self.message, "session": self.session,
                    "segment": self.segment, "mode": self.connection.mode if self.connection else None,
                    "scan": self.scan, "advertised": self.advertised.copy(), "last_response": self.last_response,
                    "engine_ecu": self.engine, "can_bits": self.can_format,
                    "exercise": self.exercise.public(time.monotonic()) if self.exercise else None,
                    "running": bool(self.worker and self.worker.is_alive())}

    def set_phase(self, phase, message):
        with self.lock:
            self.phase, self.message = phase, message

    def start(self, body):
        connection = Connection.from_input(body)
        name = text(body.get("name", ""), 100, required=False)
        resume = body.get("resume")
        if resume is not None and (type(resume) is not int or resume < 1):
            raise ValueError("Select a valid session to resume")
        with self.lock:
            if self.worker and self.worker.is_alive():
                raise ValueError("Stop the current capture first")
            choice = body.get("profile", "auto")
            if not isinstance(choice, str) or choice not in PROFILES:
                raise ValueError("Select an available vehicle profile")
            prior = self.store.session(resume) if resume is not None else None
            if prior and prior["vehicle"]["conflicting_vins"]:
                raise ValueError("This session has conflicting ECU VINs. Create a new session.")
            if prior and choice != "auto" and prior["profile"] != PROFILES[choice]["label"]:
                raise ValueError("Resume uses the prior vehicle profile. Select Auto or its original profile.")
            self.profile = prior["profile"] if prior else PROFILES[choice]["label"]
            self.resume_vin = prior["vehicle"]["vin"] if prior and connection.mode in ("bluetooth", "serial") else None
            label = {"external": "External-tool observations"}.get(connection.mode,
                                                                                            "Vehicle capture")
            self.session, self.segment = self.store.start(connection.mode, connection.source(), self.profile,
                                                          name or label,
                                                          resume)
            self.connection = connection
            self.scan = self.last_response = self.exercise = None
            self.engine = self.can_format = None
            self.capabilities.clear()
            self.scales.clear()
            self.advertised = []
            self.control.clear()
            self.stop_flag.clear()
            self.scan_flag.clear()
            opening = ("Opening the evidence log." if connection.mode == "external"
                       else "Opening the adapter and configuring read-only capture.")
            self.set_phase("connecting", opening)
            self.worker = Thread(target=self.run, name="vehicle-capture", daemon=True)
            self.worker.start()
            return self.session

    def stop(self):
        with self.lock:
            if self.worker and self.worker.is_alive():
                self.set_phase("stopping", "Closing after the current transaction.")
                self.stop_flag.set()

    def close(self):
        self.stop()
        if self.worker:
            self.worker.join(timeout=11)
            if self.worker.is_alive():
                raise RuntimeError("Capture did not shut down within the adapter timeout")

    def request_scan(self):
        with self.lock:
            if self.phase != "streaming" or self.scan is not None or self.exercise:
                raise ValueError("Wait for a live ECU link and any current capture or exercise to finish")
            self.scan_flag.set()

    def queue(self, kind, value):
        with self.lock:
            if not self.worker or not self.worker.is_alive() or self.stop_flag.is_set():
                raise ValueError("Start a capture before adding an ignition segment")
            if kind not in CONTROLS:
                raise ValueError("Unknown capture control")
            if len(self.control) == self.control.maxlen:
                raise ValueError("Capture control queue is full")
            if kind == "exercise":
                if value not in EXERCISES:
                    raise ValueError("Unknown exercise")
                if self.connection.mode == "external":
                    raise ValueError("Exercises need a live ELM327 connection")
                if (self.exercise or self.scan or self.phase != "streaming" or self.scan_flag.is_set()
                        or any(action in ("exercise", "richtrim") for action, _ in self.control)):
                    raise ValueError("Wait for live data and any current exercise or snapshot to finish")
            if kind == "richtrim":
                steps = value.get("steps") if isinstance(value, dict) else None
                if steps is not None and (not isinstance(steps, list) or not steps
                                          or any(s not in RICH_STEPS for s in steps)):
                    raise ValueError("Choose available rich-trim steps")
                if self.connection.mode == "external":
                    raise ValueError("The rich-trim tests need a live ELM327 connection")
                if (self.exercise or self.scan or self.phase != "streaming" or self.scan_flag.is_set()
                        or any(action in ("exercise", "richtrim") for action, _ in self.control)):
                    raise ValueError("Wait for live data and any current exercise or snapshot to finish")
            if kind == "suite_action":
                if not isinstance(value, dict) or value.get("action") not in ("go", "skip", "answer"):
                    raise ValueError("Unknown test action")
                if not isinstance(self.exercise, RichTrimSuite) or self.exercise.done:
                    raise ValueError("No rich-trim test is running")
            self.control.append((kind, value))

    def add_event(self, session, kind, body):
        info = self.store.session(session)
        if not info["segments"]:
            raise ValueError("No capture segment exists")
        segment = info["segments"][-1]["id"]
        return self.store.event(session, segment, kind, body)

    def event(self, kind, body):
        self.store.event(self.session, self.segment, kind, body)

    def record(self, reply, status, detail, items):
        return self.store.record(self.session, self.segment, None, reply, status, detail, items)

    def query(self, adapter, mode, pid=None, *, snapshot=False, identity_check=False, retry=True, count=None):
        reply = adapter.read(mode, pid) if count is None else adapter.read(mode, pid, count)
        status, detail, items = interpret(reply, mode, pid, self.scales)
        if retry and not reply.fault and detail and any(issue in detail for issue in ISOTP_ISSUES):
            # A clone dropped frames mid-reply. Keep the exact bytes, label the exchange
            # incomplete (only fully reassembled responders were decoded), then retry once.
            self.store.record(self.session, self.segment, self.scan if snapshot else None, reply, "incomplete",
                              detail, [("identity_check", k, e, v) for _, k, e, v in items] if identity_check else items)
            again = self.query(adapter, mode, pid, snapshot=snapshot, identity_check=identity_check, retry=False)
            return again or items
        recorded = [("identity_check", key, ecu, value) for _, key, ecu, value in items] if identity_check else items
        self.store.record(self.session, self.segment, self.scan if snapshot else None, reply, status, detail, recorded)
        if reply.fault:
            raise LinkError(reply.fault)
        if any(ecu == self.engine for _, _, ecu, _ in items):
            with self.lock:
                self.last_response = reply.received
        return items

    def discover(self, adapter):
        first = []
        if not self.engine:
            configured = False
            for protocol in (7, 6):
                if self.stop_flag.is_set():
                    return set()
                if not adapter.configure_can(protocol, self.record, self.stop_flag.is_set):
                    continue
                configured = True
                width = 29 if protocol == 7 else 11
                expected_length = 8 if width == 29 else 3
                first = [item for item in self.query(adapter, 1, 0) if len(item[2]) == expected_length]
                candidates = {ecu: set(value) for kind, _, ecu, value in first if kind == "support" and value}
                if candidates:
                    # Prefer a responder advertising engine-speed data. The usual
                    # powertrain address is a tiebreaker, not a vehicle identity.
                    engine = max(candidates, key=lambda ecu: (
                        0x0C in candidates[ecu], ecu == CAN_ENGINE[protocol], len(candidates[ecu]), ecu,
                    ))
                    with self.lock:
                        self.engine = engine
                        self.can_format = width
                    break
            if not configured and not self.stop_flag.is_set():
                raise LinkError("Adapter could not configure 29-bit or 11-bit CAN at 500 kbit/s")
            if not self.engine:
                return set()
        self.capabilities.clear()
        self.scales.clear()
        responder_length = 8 if self.can_format == 29 else 3
        for pid in BASES:
            if self.stop_flag.is_set() or (pid and not any(pid in caps for caps in self.capabilities.values())):
                break
            for kind, _, ecu, value in (first if pid == 0 and first else self.query(adapter, 1, pid)):
                if kind == "support" and len(ecu) == responder_length:
                    self.capabilities.setdefault(ecu, set()).update(value)
        self.scales = {ecu: None for ecu, caps in self.capabilities.items() if 0x4F in caps}
        if self.scales and not self.stop_flag.is_set():
            for kind, _, ecu, value in self.query(adapter, 1, 0x4F):
                if kind == "scale":
                    self.scales[ecu] = value
        return self.capabilities.get(self.engine, set())

    def begin_scan(self):
        with self.lock:
            self.scan = self.store.start_scan(self.session, self.segment)
        self.event("scan_started", {"scan": self.scan})
        return self.scan_plan()

    def end_scan(self, status):
        with self.lock:
            if self.scan is None:
                return
            self.store.finish_scan(self.scan, status)
            self.event("scan_finished", {"scan": self.scan, "status": status})
            self.scan = None

    def scan_plan(self):
        yield 1, 1
        for mode in DTC_TYPES:
            yield mode, None
        if any(0x41 in caps for caps in self.capabilities.values()):
            yield 1, 0x41
        info = yield 9, 0
        advertised = {pid for kind, _, _, value in info if kind == "support" for pid in value}
        for pid in sorted(advertised & set(INFO) or ({2, 4, 6} if not info else set())):
            yield 9, pid
        trigger = yield 2, 2
        freeze_ecus = {ecu for kind, key, ecu, value in trigger if kind == "freeze" and key == "trigger" and value}
        if freeze_ecus:
            freeze = set()
            for base in BASES:
                if base and base not in freeze:
                    break
                values = yield 2, base
                freeze.update(pid for kind, _, ecu, value in values
                              if kind == "support" and ecu in freeze_ecus for pid in value)
            for pid in sorted(freeze & PID_INTERVALS.keys()):
                yield 2, pid
        monitors = set()
        for base in BASES:
            if base and base not in monitors:
                break
            values = yield 6, base
            monitors.update(mid for kind, _, _, value in values if kind == "support" for mid in value)
        for mid in sorted(monitors - set(BASES)):
            yield 6, mid

    def new_segment(self, label):
        self.finish_exercise("cancelled", "Capture segment changed")
        self.end_scan("interrupted")
        with self.lock:
            self.segment = self.store.segment(self.session, label)
            self.last_response = None
            self.event("segment", {"name": label})

    def finish_exercise(self, status=None, reason=None):
        with self.lock:
            exercise, self.exercise = self.exercise, None
        if not exercise:
            return
        if status:
            exercise.status, exercise.reason = status, reason
        for kind, body in exercise.final_events(time.monotonic()):
            self.event(kind, body)
        self.restore_adapter(exercise)

    def restore_adapter(self, exercise):
        """Put the adapter's own timing setting back (ELM327 AT command only) after a fast-poll step."""
        queue = getattr(exercise, "adapter_queue", None)
        while queue:
            _, command = queue.pop(0)
            adapter = self.live_adapter
            if adapter is None or command not in ADAPTER_SETTINGS:
                continue
            try:
                adapter.setup(command, self.record)
            except (LinkError, OSError, ValueError):
                logging.warning("Could not restore the adapter timing setting %s", command)

    def flush_exercise_events(self, exercise):
        for kind, body in exercise.drain_events():
            self.event(kind, body)

    def rich_context(self):
        """Earlier rich-trim step results for this recording and earlier decay runs of the same vehicle."""
        prior = {}
        for event in reversed(self.store.events_of(self.session, "richtrim_step", 80)):
            body = event["body"]
            if body.get("status") in ("finished", "incomplete") and body.get("step") in RICH_STEPS:
                prior[body["step"]] = dict(body.get("result") or {}, recorded_at=event["ts"])
        history = []
        try:
            vin = self.store.session(self.session)["vehicle"]["vin"]
            known = {}
            for event in self.store.events_kind("richtrim_step", 120):
                body = event["body"]
                result = body.get("result") or {}
                if body.get("step") != "decay" or body.get("status") != "finished" or not (
                        result.get("lost_by_time_pct") or result.get("lost_30s_pct") is not None):
                    continue
                if vin and known.setdefault(event["session"], self.store.session(event["session"])["vehicle"]["vin"]) != vin:
                    continue
                if not vin and event["session"] != self.session:
                    continue
                history.append({"session": event["session"], "time": event["ts"], "lost_30s_pct": result.get("lost_30s_pct"),
                                "lost_by_time_pct": result.get("lost_by_time_pct"),
                                "pre_shutoff_mpa": result.get("pre_shutoff_mpa")})
        except (ValueError, KeyError, sqlite3.Error):
            logging.exception("Could not read earlier rich-trim results")
        return prior, history[:5]

    def reconnect(self, adapter, exercise, reason):
        """The adapter session dropped mid-test (for example when the engine is switched off): reopen it."""
        exercise.link_lost(time.monotonic(), reason)
        self.event("link_lost_reconnecting", {"reason": str(reason)[:200]})
        self.set_phase("waiting", "The adapter link dropped. Reconnecting automatically.")
        try:
            adapter.close()
        except OSError:
            pass
        last = reason
        protocol = 7 if self.can_format == 29 else 6
        for attempt in range(1, 9):
            if self.stop_flag.wait(min(attempt, 4)):
                raise LinkError("Capture stopped while reconnecting")
            fresh = None
            try:
                fresh = (ELM327(self.link_factory(self.connection)) if self.link_factory
                         else self.connection.open())
                fresh.initialize(self.record, self.stop_flag.is_set)
                if not fresh.configure_can(protocol, self.record, self.stop_flag.is_set):
                    raise LinkError("The adapter would not accept the CAN settings again")
                self.live_adapter = fresh
                exercise.link_restored(time.monotonic())
                self.event("link_restored", {"attempt": attempt})
                self.set_phase("streaming", "Acquiring and recording read-only data.")
                return fresh
            except (LinkError, OSError, ValueError) as error:
                last = error
                if fresh is not None:
                    try:
                        fresh.close()
                    except OSError:
                        pass
        raise LinkError(f"Could not reconnect to the adapter after the link dropped: {last}")

    def step_exercise(self, adapter):
        exercise = self.exercise
        request = exercise.next_request(time.monotonic())
        self.flush_exercise_events(exercise)
        if request is None:
            if exercise.done:
                self.finish_exercise()
            else:
                self.stop_flag.wait(.05)
            return adapter
        mode, pid, *extra = request
        try:
            if mode == "adapter":
                if pid not in ADAPTER_SETTINGS:
                    raise ValueError("Unsupported adapter setting")
                items = [("adapter_ack", pid, None, bool(adapter.setup(pid, self.record)))]
            else:
                items = self.query(adapter, mode, pid, count=extra[0] if extra else None)
        except (LinkError, OSError) as error:
            if not getattr(exercise, "survives_link_loss", False):
                raise
            return self.reconnect(adapter, exercise, error)
        exercise.feed(mode, pid, items, time.monotonic())
        self.flush_exercise_events(exercise)
        if exercise.done:
            self.finish_exercise()
        return adapter

    def controls(self, adapter):
        while True:
            with self.lock:
                if not self.control:
                    return
                kind, value = self.control.popleft()
            if kind == "segment":
                self.new_segment(value)
                self.scan_flag.set()
            elif kind == "exercise":
                engine_caps = self.capabilities.get(self.engine, set())
                with self.lock:
                    self.exercise = EXERCISES[value](engine_caps, self.engine, time.monotonic())
                self.event("exercise_started", {"exercise": value, "title": self.exercise.title,
                                                "source": "vehicle · read-only OBD-II"})
                if self.exercise.done:
                    self.finish_exercise()
            elif kind == "richtrim":
                engine_caps = self.capabilities.get(self.engine, set())
                prior, history = self.rich_context()
                with self.lock:
                    self.exercise = RichTrimSuite(engine_caps, self.engine, time.monotonic(), steps=value.get("steps"),
                                                  prior=prior, history=history)
                self.event("exercise_started", {"exercise": "rich-trim", "title": self.exercise.title,
                                                "steps": self.exercise.plan, "source": "vehicle · read-only OBD-II"})
                self.flush_exercise_events(self.exercise)
                if self.exercise.done:
                    self.finish_exercise()
            elif kind == "suite_action":
                if isinstance(self.exercise, RichTrimSuite):
                    self.exercise.act(value["action"], value.get("value"), time.monotonic())
                    self.flush_exercise_events(self.exercise)
                    if self.exercise.done:
                        self.finish_exercise()
            elif kind == "exercise_cancel":
                self.finish_exercise("cancelled", "Operator selected Stop")

    def run(self):
        adapter = None
        result, due, losses = set(), {}, 0
        baseline, scan_step, scan_credit = True, None, 0
        failed = False
        try:
            if self.connection.mode == "external":
                self.set_phase("logging", "Evidence log open. Add readings from your scanner.")
                self.event("external_log_open", {"source": self.connection.source(), "profile": self.profile})
                while not self.stop_flag.is_set():
                    self.controls(None)
                    self.stop_flag.wait(.13)
                return
            self.event("link_open", {"source": self.connection.source(), "scope": self.connection.scope,
                                     "profile": self.profile})
            adapter = (ELM327(self.link_factory(self.connection)) if self.link_factory
                       else self.connection.open())
            self.live_adapter = adapter
            self.set_phase("connecting", "Adapter link opened. Checking the ELM327 response.")
            adapter.initialize(self.record, self.stop_flag.is_set)
            first_response_deadline = time.monotonic() + 20
            while not self.stop_flag.is_set():
                self.controls(adapter)
                if not result:
                    self.set_phase("waiting", "The ELM327 responded. Looking for the engine ECU; check that ignition is ON.")
                    result = self.discover(adapter)
                    if not result:
                        if baseline and not self.engine and time.monotonic() >= first_response_deadline:
                            raise LinkError("The ELM327 responded, but no compatible CAN engine ECU did. "
                                            "Check that the ignition is ON, not in accessory mode.")
                        self.stop_flag.wait(.8)
                        continue
                    if self.resume_vin and not self.stop_flag.is_set():
                        identity_items = self.query(adapter, 9, 2, identity_check=True)
                        got = {vin for kind, key, _, value in identity_items if kind == "info" and key == "VIN"
                               for vin in value}
                        if got != {self.resume_vin}:
                            raise LinkError("Resume could not verify the original vehicle VIN. Start a new session.")
                        self.event("resume_verified", {"method": "Matching ECU-reported VIN"})
                        self.resume_vin = None
                    with self.lock:
                        self.advertised = sorted(result - set(BASES))
                    due = {pid: 0 for pid in PID_INTERVALS if pid in result and
                           (self.connection.scope == "wide" or pid in CORE)}
                    self.event("pid_discovery", {"engine_ecu": self.engine, "can_bits": self.can_format,
                                                 "pids": self.advertised,
                                                 "polled_pids": sorted(due),
                                                 "responders": {ecu: sorted(caps - set(BASES))
                                                                for ecu, caps in self.capabilities.items()}})
                    losses = 0
                if ((baseline or self.scan_flag.is_set()) and not self.scan and
                        not self.exercise and not self.stop_flag.is_set()):
                    self.scan_flag.clear()
                    plan = self.begin_scan()
                    scan_step, scan_credit = next(plan), 2
                    baseline = False
                if self.stop_flag.is_set():
                    break
                pid = min(due, key=due.get) if due else None
                if self.scan and (scan_credit >= 2 or pid is None or time.monotonic() < due[pid]):
                    try:
                        scan_step = plan.send(self.query(adapter, *scan_step, snapshot=True))
                    except StopIteration:
                        self.end_scan("finished")
                    scan_credit = 0
                    self.stop_flag.wait(.04)
                    continue
                if self.exercise:
                    adapter = self.step_exercise(adapter)
                    continue
                if not due:
                    self.set_phase("waiting", "Engine ECU responded, but no catalog live PIDs were advertised.")
                    self.stop_flag.wait(.8)
                    continue
                if time.monotonic() < due[pid]:
                    self.stop_flag.wait(min(.1, due[pid]-time.monotonic()))
                    continue
                stamp = time.monotonic()
                items = self.query(adapter, 1, pid)
                due[pid] = stamp + PID_INTERVALS[pid]
                scan_credit += 1
                good = any(ecu == self.engine for _, _, ecu, _ in items)
                if good:
                    losses = 0
                    self.set_phase("streaming", "Acquiring and recording read-only data.")
                else:
                    losses += 1
                    if losses == 3:
                        self.event("ecu_silent", {"consecutive_unanswered": losses})
                    if losses >= 3:
                        self.set_phase("waiting", "No recent engine responses. Check ignition and adapter power.")
                    if losses >= 6:
                        self.end_scan("interrupted")
                        baseline = True
                        result = set()
                self.stop_flag.wait(.04)
        except (LinkError, OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            failed = True
            self.set_phase("error", str(error))
            try:
                self.event("capture_error", {"message": str(error)})
            except sqlite3.Error:
                logging.exception("Could not persist the capture error")
        finally:
            try:
                self.end_scan("interrupted")
                self.finish_exercise("cancelled", "Capture stopped or connection was lost")
                self.live_adapter = None
                self.event("capture_closed", {"error": failed})
            except sqlite3.Error:
                failed = True
                self.set_phase("error", "Could not write the capture to local storage.")
                logging.exception("Could not finalize the capture evidence")
            finally:
                if adapter:
                    adapter.close()
                with self.lock:
                    try:
                        self.store.finish(self.session)
                        if not failed:
                            self.set_phase("idle", "Capture saved locally.")
                    except sqlite3.Error:
                        self.set_phase("error", "Capture stopped; the final save did not complete.")
                        logging.exception("Could not close the capture session in storage")


def serial_devices():
    patterns = ("ttyUSB*", "ttyACM*", "rfcomm*", "serial/by-id/*")
    return sorted(str(path) for pattern in patterns for path in Path("/dev").glob(pattern)
                  if re.fullmatch(DEVICE, str(path)) and path.is_char_device())
