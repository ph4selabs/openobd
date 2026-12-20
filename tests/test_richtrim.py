"""Rich running / negative fuel trim guided suite: read-only, fixture-driven (no simulator in the app)."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rich_fixture import ScenarioECU, load  # noqa: E402  (test-only fixtures, not shipped)

from openobd import richtrim
from openobd.capture import Capture, decode_items
from openobd.elm import ADAPTER_SETTINGS, read_request
from openobd.review import bundle, case_profile_id
from openobd.richtrim import (HEURISTIC, NUMBER, RUN_ORDER, STEPS, RichTrimSuite, build_summary, decay_metrics, rank_causes,
                          to_markdown)
from openobd.store import Store
from openobd import mcp
from openobd.server import oil_symptom_text

T0 = 1000.0


def mode06_items(ecu, pid, now):
    payload = ecu.response(6, pid)
    return [(k, key, "7E8", v) for k, key, v in decode_items(6, pid, payload[1:], None)]


class Person:
    """What the operator does at the car, driven by the suite's own prompts."""

    def __init__(self, ecu, *, cruise=False, load=False, oil=("not_above", "no"), decay_idle=12, cold_wait=5):
        self.load = load
        self.ecu, self.cruise, self.oil, self.decay_idle, self.cold_wait = ecu, cruise, oil, decay_idle, cold_wait
        self.pressed = set()

    def __call__(self, suite, now):
        step = suite.step
        if step is None or step.done:
            return
        ecu, sid = self.ecu, step.id
        if step.state == "intro":
            if sid not in ("baseline",):
                ecu.mode = "idle"
            if step.start_problem() is None:
                suite.act("go", None, now)
            return
        if step.state == "question":
            suite.act("answer", {"level": self.oil[0], "smell": self.oil[1]}, now)
            return
        spec = step.spec
        if spec is None:
            return
        elapsed = now - step.stage_t0.get(spec.key, now) if step.state == "recording" else 0
        if sid == "baseline":
            if spec.key == "idle":
                ecu.mode = "idle"
            elif spec.key == "hold2500":
                ecu.mode = "hold"
            elif spec.key == "cruise":
                if self.cruise:
                    ecu.mode = "cruise"
                else:
                    ecu.mode = "idle"
                    if step.state == "waiting":
                        suite.act("skip", None, now)
        elif sid == "map":
            if spec.key in ("probe", "idle"):
                ecu.mode = "idle"
            elif spec.key == "hold2500":
                ecu.mode = "hold"
            elif spec.key == "load":
                if self.load:
                    ecu.mode = "load"
                else:
                    ecu.mode = "idle"
                    if step.state == "waiting":
                        suite.act("skip", None, now)
        elif sid in ("crankcase", "purge"):
            flag = "cap_off" if sid == "crankcase" else "purge_off"
            if spec.key == "before" and step.state == "recording" and elapsed >= 12:
                setattr(ecu, flag, True)
                suite.act("go", None, now)
            elif spec.key == "after":
                setattr(ecu, flag, False)
        elif sid == "decay":
            if spec.key == "idle" and step.state == "recording" and elapsed >= self.decay_idle and ecu.engine_on:
                ecu.stop_engine(now)
        elif sid == "coldstart":
            if spec.key == "pre" and step.state == "recording" and elapsed >= self.cold_wait and not ecu.engine_on:
                ecu.start_engine(now)


def drive(fixture, steps=None, *, cold=False, person=None, advertised=None, prior=None, history=None, limit=4000,
          stop_at=None):
    clock = [T0]
    ecu = ScenarioECU(fixture, cold=cold, clock=lambda: clock[0])
    ecu.misfire_started = T0
    ecu.at2, ecu.adapter_cmds = False, []
    adv = set(advertised) if advertised is not None else set(ecu.parameters())
    suite = RichTrimSuite(adv, "7E8", T0, steps=steps, prior=prior, history=history)
    person = person or Person(ecu)
    person.ecu = ecu
    now = T0
    while not suite.done and now < T0 + limit:
        request = suite.next_request(now)
        if request:
            mode, pid, *extra = request
            if mode == "adapter":
                assert pid in ADAPTER_SETTINGS, pid
                ecu.at2 = pid == "ATAT2"
                ecu.adapter_cmds.append(pid)
                now += .05
                clock[0] = now
                suite.feed(mode, pid, [("adapter_ack", pid, None, True)], now)
                person(suite, now)
                continue
            read_request(mode, pid, *extra)          # every read must pass the app's allowlist
            items = ecu.items(pid, now) if mode == 1 else mode06_items(ecu, pid, now)
            dt = .08
            if (mode, pid) == (1, 0x0B):            # the MAP-only polling modes differ in speed
                dt = (.07 if ecu.at2 else .10) if extra else .16
            now += dt
            clock[0] = now
            suite.feed(mode, pid, items, now)
        else:
            now += .1
            clock[0] = now
        person(suite, now)
        if stop_at and stop_at(suite, now):
            break
    for _, command in list(suite.adapter_queue):       # what Capture.restore_adapter does when the suite ends
        ecu.at2 = command == "ATAT2"
        ecu.adapter_cmds.append(command)
    suite.adapter_queue.clear()
    return suite, ecu, now


def finish(suite, now):
    events = suite.final_events(now)
    return {kind: body for kind, body in events if kind == "richtrim_result"}["richtrim_result"], events


class SuiteFlowTests(unittest.TestCase):
    def test_injector_leak_fixture_ranks_injector_first_and_every_step_runs(self):
        suite, ecu, now = drive("injector_leak", cold=True, person=None)
        self.assertTrue(suite.done, suite.public(now))
        body, events = finish(suite, now)
        statuses = {sid: r["status"] for sid, r in body["steps"].items()}
        self.assertEqual(statuses, {sid: "finished" for sid in STEPS}, statuses)
        steps = body["steps"]
        self.assertEqual(steps["baseline"]["verdict_code"], "all_loads", steps["baseline"]["verdict"])
        self.assertEqual(steps["decay"]["verdict_code"], "fast", steps["decay"]["verdict"])
        self.assertEqual(steps["crankcase"]["verdict_code"], "inconclusive_pegged")
        self.assertEqual(steps["misfire"]["verdict_code"], "one_cylinder")
        self.assertEqual(steps["coldstart"]["verdict_code"], "rich_throughout")
        ranked = body["summary"]["ranked"]
        self.assertEqual(ranked[0]["cause"], "injector_leak")
        self.assertGreaterEqual(ranked[0]["score"], 5)
        self.assertEqual(body["summary"]["severity"], "check soon")
        self.assertTrue(any("on its limit" in f for f in body["summary"]["flags"]))
        self.assertIn("Next:", body["markdown"])
        # Raw values are cited, not paraphrased.
        self.assertTrue(any("STFT mean -24.9" in line or "STFT mean -25" in line for line in steps["baseline"]["cite"]), steps["baseline"]["cite"])
        kinds = [k for k, _ in events]
        self.assertEqual(kinds.count("richtrim_result"), 1)
        self.assertIn("richtrim_step", kinds)

    def test_oil_vapor_fixture_is_idle_only_and_crankcase_positive(self):
        suite, ecu, now = drive("oil_vapor", cold=True, person=Person(None, oil=("above_full", "yes")))
        body, _ = finish(suite, now)
        steps = body["steps"]
        self.assertEqual(steps["baseline"]["verdict_code"], "idle_only", steps["baseline"]["verdict"])
        self.assertIn(steps["crankcase"]["verdict_code"], ("strong", "positive"))
        self.assertGreaterEqual(steps["crankcase"]["rise_pts"], 10)
        self.assertEqual(steps["decay"]["verdict_code"], "holds")
        self.assertEqual(steps["oil"]["verdict_code"], "dilution_likely")
        self.assertEqual(steps["coldstart"]["verdict_code"], "normal_early_rich_warm")
        ranked = body["summary"]["ranked"]
        self.assertEqual(ranked[0]["cause"], "oil_vapor")
        injector = next(r for r in ranked if r["cause"] == "injector_leak")
        self.assertLess(injector["score"], 0)
        self.assertTrue(any("can be the source of the fuel in the oil" in n for n in injector["neutral"]))
        self.assertTrue(any("change the oil soon" in f.lower() for f in body["summary"]["flags"]))

    def test_purge_fixture_points_at_the_purge_valve(self):
        suite, ecu, now = drive("purge_valve", cold=True)
        body, _ = finish(suite, now)
        steps = body["steps"]
        self.assertEqual(steps["purge"]["verdict_code"], "strong")
        self.assertGreaterEqual(steps["purge"]["rise_pts"], 10)
        self.assertTrue(steps["purge"]["purge_was_commanded"])
        self.assertEqual(body["summary"]["ranked"][0]["cause"], "purge_valve")

    def test_healthy_fixture_is_not_rich_and_nothing_is_flagged(self):
        suite, ecu, now = drive("healthy", cold=True)
        body, _ = finish(suite, now)
        self.assertEqual(body["steps"]["baseline"]["verdict_code"], "not_rich")
        self.assertEqual(body["summary"]["flags"], [])
        self.assertEqual(body["summary"]["severity"], "note")
        self.assertIn("No single cause", body["summary"]["headline"])

    def test_cold_start_step_is_skipped_when_the_engine_is_warm(self):
        suite, ecu, now = drive("injector_leak", steps=["coldstart"])
        body, _ = finish(suite, now)
        step = body["steps"]["coldstart"]
        self.assertEqual(step["status"], "skipped")
        self.assertIn("not cold", step["reason"])

    def test_single_step_run_and_earlier_results_are_merged_into_the_summary(self):
        suite, ecu, now = drive("injector_leak", steps=["baseline"])
        first, _ = finish(suite, now)
        prior = {"baseline": dict(first["steps"]["baseline"], recorded_at=1)}
        suite2, ecu2, now2 = drive("injector_leak", steps=["decay"], prior=prior)
        body, _ = finish(suite2, now2)
        self.assertEqual(set(body["steps"]), {"baseline", "decay"})
        self.assertTrue(body["steps"]["baseline"].get("from_earlier_run"))
        self.assertEqual(body["this_run"], {"decay": "finished"})
        top = body["summary"]["ranked"][0]
        self.assertEqual(top["cause"], "injector_leak")
        self.assertEqual(len(body["summary"]["not_run"]), 6)

    def test_steps_are_skipped_when_the_ecu_lacks_the_pids(self):
        suite, ecu, now = drive("injector_leak", steps=["decay", "baseline"], advertised={0x05, 0x06, 0x07, 0x0C, 0x0D})
        body, _ = finish(suite, now)
        self.assertIn("rail pressure", body["steps"]["decay"]["reason"])
        suite = RichTrimSuite({0x05, 0x0D}, "7E8", T0)
        self.assertTrue(suite.done)
        self.assertEqual(suite.status, "blocked")

    def test_cancelling_keeps_partial_results_and_marks_the_step(self):
        def stop(suite, now):
            return suite.step and suite.step.id == "crankcase" and suite.step.state == "recording" \
                and suite.step.spec.key == "during"
        suite, ecu, now = drive("oil_vapor", steps=["baseline", "crankcase"], stop_at=stop)
        suite.status, suite.reason = "cancelled", "Operator selected Stop"
        body, events = finish(suite, now)
        self.assertEqual(body["status"], "cancelled")
        self.assertEqual(body["steps"]["baseline"]["status"], "finished")
        self.assertEqual(body["steps"]["crankcase"]["status"], "cancelled")
        # A cancelled step never feeds the ranking.
        crank = next(r for r in body["summary"]["ranked"] if r["cause"] == "oil_vapor")
        self.assertFalse(any("Crankcase test" in text for text in crank["for"] + crank["against"]))

    def test_oil_answers_are_validated_and_stored_in_the_result(self):
        suite = RichTrimSuite(set(ScenarioECU("healthy").parameters()), "7E8", T0, steps=["oil"])
        suite.act("go", None, T0 + 1)
        suite.act("answer", {"level": "banana", "smell": "yes"}, T0 + 2)
        self.assertEqual(suite.step.state, "question")
        suite.act("answer", {"level": "above_full", "smell": "yes"}, T0 + 3)
        body, _ = finish(suite, T0 + 4)
        self.assertEqual(body["steps"]["oil"]["answers"], {"level": "above_full", "smell": "yes"})
        self.assertEqual(body["steps"]["oil"]["verdict_code"], "dilution_likely")


class StepRuleTests(unittest.TestCase):
    def test_2500_timer_only_counts_while_rpm_is_in_range(self):
        ecu = ScenarioECU("injector_leak")
        suite = RichTrimSuite(set(ecu.parameters()), "7E8", T0, steps=["baseline"])
        step = suite.step
        now = T0
        ecu.mode = "idle"
        for _ in range(60):
            request = suite.next_request(now)
            now += .1
            if request:
                suite.feed(1, request[1], ecu.items(request[1], now), now)
        suite.act("go", None, now)

        def run(seconds, mode):
            nonlocal now
            ecu.mode = mode
            end = now + seconds
            while now < end:
                request = suite.next_request(now)
                if request:
                    now += .08
                    suite.feed(1, request[1], ecu.items(request[1], now), now)
                else:
                    now += .1
        run(30, "idle")                       # idle stage ends after 25 s of counted idle
        self.assertEqual(step.spec.key, "hold2500")
        run(12, "idle")                       # still idle: waiting, nothing counted
        self.assertEqual(step.state, "waiting")
        run(10, "hold")
        self.assertEqual(step.state, "recording")
        self.assertAlmostEqual(step.active, 10, delta=1.2)
        run(6, "idle")                        # out of range: timer does not advance
        self.assertLess(step.active, 12)
        run(40, "hold")
        self.assertEqual(step.spec.key, "cruise")

    def test_button_is_disabled_until_the_minimum_baseline_time(self):
        ecu = ScenarioECU("oil_vapor")
        suite = RichTrimSuite(set(ecu.parameters()), "7E8", T0, steps=["crankcase"])
        step = suite.step
        now = T0
        for _ in range(30):
            request = suite.next_request(now)
            now += .1
            if request:
                suite.feed(1, request[1], ecu.items(request[1], now), now)
        suite.act("go", None, now)
        self.assertEqual(step.spec.key, "before")
        view = step.view(now)
        self.assertFalse(view["button"]["enabled"])
        suite.act("go", None, now)              # too early: ignored
        self.assertEqual(step.spec.key, "before")
        now += 11
        suite.next_request(now)
        self.assertTrue(step.view(now)["button"]["enabled"])
        suite.act("go", None, now)
        self.assertEqual(step.spec.key, "during")

    def test_decay_metrics_and_classification_thresholds(self):
        curve = [(i*.5, 5.0*(0.5 ** (i*.5/20))) for i in range(0, 241)]
        metrics = decay_metrics(curve, 5.0)
        self.assertAlmostEqual(metrics["points"]["30"]["lost_pct"], 64.6, delta=0.5)
        self.assertAlmostEqual(metrics["half_pressure_after_s"], 20, delta=.6)
        self.assertLess(metrics["initial_rate_mpa_per_s"], 0)
        self.assertGreater(metrics["points"]["60"]["lost_pct"], metrics["points"]["30"]["lost_pct"])

    def test_decay_holds_vs_fast_vs_repeat_comparison(self):
        def run(fixture, history=None):
            suite, ecu, now = drive(fixture, steps=["decay"], history=history)
            return finish(suite, now)[0]["steps"]["decay"]
        fast = run("injector_leak")
        holds = run("oil_vapor")
        self.assertEqual(fast["verdict_code"], "fast")
        self.assertEqual(holds["verdict_code"], "holds")
        self.assertGreaterEqual(fast["lost_30s_pct"], HEURISTIC["decay_fast_30s_pct"])
        self.assertIn("not manufacturer specifications", fast["heuristic"])
        self.assertTrue(fast["curve"] and fast["curve"][0][0] >= 0)
        again = run("injector_leak", history=[{"session": 1, "time": 1, "lost_30s_pct": fast["lost_30s_pct"]}])
        self.assertTrue(again["compare_previous_run"]["repeatable"])
        shorter = run("injector_leak", history=[{"session": 1, "time": 1, "lost_by_time_pct": {"10": fast["lost_by_time_pct"]["10"]}}])
        self.assertEqual(shorter["compare_previous_run"]["compared_at_s"], 10)
        differs = run("injector_leak", history=[{"session": 1, "time": 1, "lost_30s_pct": 5.0}])
        self.assertFalse(differs["compare_previous_run"]["repeatable"])
        self.assertIn("different", " ".join(differs["cite"]))
        self.assertTrue(fast["notes"])           # no earlier run: told to repeat it

    def test_decay_manual_button_when_the_ecu_never_reports_rpm_zero(self):
        suite = RichTrimSuite(set(ScenarioECU("injector_leak").parameters()), "7E8", T0, steps=["decay"])
        ecu = ScenarioECU("injector_leak")
        now = T0
        for _ in range(60):
            request = suite.next_request(now)
            now += .1
            if request:
                suite.feed(1, request[1], ecu.items(request[1], now), now)
        suite.act("go", None, now)
        end = now + 20
        while now < end:
            request = suite.next_request(now)
            now += .1
            if request:
                suite.feed(1, request[1], ecu.items(request[1], now), now)
        self.assertEqual(suite.step.spec.key, "idle")
        suite.act("go", None, now)
        self.assertEqual(suite.step.spec.key, "decay")

    def test_pull_test_judgement_edges(self):
        step = Crankcase = STEPS["crankcase"]
        suite = RichTrimSuite(set(ScenarioECU("healthy").parameters()), "7E8", T0, steps=["crankcase"])
        judge = suite.step.judge
        out = {"cite": []}
        self.assertEqual(judge(out, 12.0, False, None)[0], "strong")
        self.assertEqual(judge(out, 5.0, False, None)[0], "positive")
        self.assertEqual(judge(out, 3.0, False, None)[0], "slight")
        self.assertEqual(judge(out, 0.5, False, None)[0], "none")
        self.assertEqual(judge(out, 0.0, True, None)[0], "inconclusive_pegged")
        self.assertEqual(judge(out, 0.0, True, 0.05)[0], "positive_lambda")

    def test_baseline_verdict_codes(self):
        def code(idle, load):
            suite = RichTrimSuite(set(ScenarioECU("healthy").parameters()), "7E8", T0, steps=["baseline"])
            step = suite.step
            rows = {"idle": {"total_trim_pct": idle, "stft": {"mean": idle, "min": idle, "max": idle, "n": 20},
                             "ltft": {"mean": 0, "min": 0, "max": 0, "n": 5}}}
            if load is not None:
                rows["hold2500"] = {"total_trim_pct": load, "stft": rows["idle"]["stft"], "ltft": rows["idle"]["ltft"]}
            with patch.object(type(step), "stage_row", lambda self, stage: rows[stage]), \
                    patch.object(type(step), "points", lambda self, stage, key: [(1, 1.0)] if stage in rows else []):
                return step.analyze()["verdict_code"]
        self.assertEqual(code(-38, -5), "idle_only")
        self.assertEqual(code(-38, -30), "all_loads")
        self.assertEqual(code(-38, -20), "mixed")
        self.assertEqual(code(-38, None), "idle_rich_load_untested")
        self.assertEqual(code(-4, -3), "not_rich")

    def test_every_request_is_a_read_only_mode_01_or_06(self):
        modes = set()
        orig = richtrim.RichTrimSuite.next_request

        def spy(self, now):
            request = orig(self, now)
            if request:
                modes.add(request[0])
            return request
        with patch.object(richtrim.RichTrimSuite, "next_request", spy):
            drive("oil_vapor", cold=True)
        self.assertEqual(modes, {1, 6, "adapter"})   # "adapter" = ATAT2/ATAT1 timing only, never a vehicle command

    def test_ranking_keeps_against_evidence_and_cites_values(self):
        suite, ecu, now = drive("oil_vapor", cold=True, person=Person(None, oil=("above_full", "yes")))
        body, _ = finish(suite, now)
        purge = next(r for r in body["summary"]["ranked"] if r["cause"] == "purge_valve")
        self.assertTrue(purge["against"] or purge["neutral"])
        top = body["summary"]["ranked"][0]
        self.assertTrue(any("STFT" in text and "%" in text for text in top["for"]))
        self.assertEqual(body["summary"]["links"], [])          # no bundled manufacturer bulletins
        self.assertNotIn("## References", body["markdown"])

    def test_catalog_lists_eight_numbered_steps_in_the_requested_numbering(self):
        catalog = richtrim.catalog()
        self.assertEqual([s["num"] for s in catalog["steps"]], list(range(1, 9)))
        self.assertEqual([s["id"] for s in catalog["steps"]],
                         ["baseline", "crankcase", "purge", "decay", "coldstart", "misfire", "oil", "map"])
        self.assertEqual(NUMBER["oil"], 7)
        self.assertEqual(set(RUN_ORDER), set(STEPS))
        self.assertTrue(all(s["safety"] for s in catalog["steps"]))


class StorageAndAssistantTests(unittest.TestCase):
    def test_oil_symptom_line_is_replaced_not_appended(self):
        first = oil_symptom_text("Rough idle.", {"level": "above_full", "smell": "yes"}, "2026-12-06 08:00")
        second = oil_symptom_text(first, {"level": "not_above", "smell": "no"}, "2026-12-06 09:00")
        self.assertEqual(second.count("Oil check (rich-trim test"), 1)
        self.assertIn("Rough idle.", second)
        self.assertIn("does not smell like gasoline", second)
        self.assertIn("above the FULL mark", first)

    def test_results_reach_the_review_bundle_and_the_read_only_mcp_tool(self):
        suite, ecu, now = drive("oil_vapor", cold=True, person=Person(None, oil=("above_full", "yes")))
        body, events = finish(suite, now)
        with TemporaryDirectory() as directory:
            store = Store(Path(directory)/"capture.sqlite3")
            session, segment = store.start("serial", "fixture", "Auto-detect from VIN", "rich", None)
            for kind, payload in events:
                store.event(session, segment, kind, payload)
            text = bundle(store, session)
            self.assertIn("## 5b. Rich running / negative fuel trim guided tests", text)
            self.assertIn("Ranked likely causes", text)
            self.assertIn("not manufacturer specifications", text)
            self.assertIn("rich-trim step 2", text)
            self.assertIn("get_rich_trim_results", mcp.TOOLS)
            result = mcp.call(store, "get_rich_trim_results", {"session": session})
            self.assertEqual(result["latest"]["summary"]["ranked"][0]["cause"], "oil_vapor")
            self.assertLessEqual(len(result["latest"]["steps"]["decay"]["curve"]), 120)
            spec = mcp.TOOLS["get_rich_trim_results"][1]
            self.assertEqual(set(spec["properties"]), {"session"})
            tools = mcp.handle(store, {"method": "tools/list"})["tools"]
            entry = next(t for t in tools if t["name"] == "get_rich_trim_results")
            self.assertTrue(entry["annotations"]["readOnlyHint"])
            empty = mcp.call(store, "get_rich_trim_results", {"session": store.start("serial", "x", "Auto-detect from VIN", "n", None)[0]})
            self.assertEqual(empty["runs"], [])
            store.close()


def scaled_stage(scale):
    original = richtrim.Stage.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        for name in ("seconds", "min_seconds", "max_seconds", "wait_timeout"):
            value = getattr(self, name)
            if value:
                setattr(self, name, value*scale)
    return init


def wait_for(check, seconds=40):
    deadline = time.monotonic()+seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.03)
    raise AssertionError("Expected condition did not arrive before the deadline")


class CaptureIntegrationTests(unittest.TestCase):
    """The real acquisition worker, wire decoding and storage against the scenario ECU (time-compressed)."""

    def run_steps(self, fixture, steps, operate, check, *, drop=False, cold=False):
        with TemporaryDirectory() as directory:
            store = Store(Path(directory)/"capture.sqlite3")
            ecu = ScenarioECU(fixture, cold=cold)
            ecu.drop_on_shutoff = drop
            capture = Capture(store, link_factory=lambda connection: ecu)
            try:
                with patch.object(richtrim.Stage, "__init__", scaled_stage(.12)):
                    session = capture.start({"mode": "serial", "address": "/dev/ttyUSB999", "baud": 38400})
                    wait_for(lambda: capture.state()["phase"] == "streaming" and capture.state()["scan"] is None, 30)
                    capture.queue("richtrim", {"steps": steps})
                    wait_for(lambda: capture.state()["exercise"])
                    deadline = time.monotonic() + 60
                    while capture.state()["exercise"] and time.monotonic() < deadline:
                        view = (capture.state()["exercise"] or {}).get("suite", {}).get("step")
                        if view:
                            operate(capture, ecu, view)
                        time.sleep(.03)
                    result = wait_for(lambda: next(iter(store.events_of(session, "richtrim_result", 1)), None), 10)
                    commands = [c for c in ecu.commands if not c.startswith("AT")]
                    return check(result["body"], commands, store, session, capture, ecu)
            finally:
                capture.close()

    def test_pull_steps_through_the_real_worker(self):
        def operate(capture, ecu, view):
            stage = (view.get("stage") or {}).get("key")
            if view["state"] == "intro" and view["button"] and view["button"]["enabled"]:
                capture.queue("suite_action", {"action": "go", "value": None})
            elif view["id"] == "crankcase" and stage == "before" and view["state"] == "recording" \
                    and view["button"] and view["button"]["enabled"]:
                ecu.cap_off = True
                capture.queue("suite_action", {"action": "go", "value": None})
            elif view["id"] == "crankcase" and stage == "after":
                ecu.cap_off = False
        def check(body, commands, store, session, capture, ecu):
            step = body["steps"]["crankcase"]
            self.assertEqual(step["status"], "finished", step)
            self.assertIn(step["verdict_code"], ("strong", "positive"))
            self.assertGreaterEqual(step["rise_pts"], 10)
            # Read-only: Mode 01/06/09 requests (plus the app's usual startup reads) and nothing that writes.
            issued = {c[:2] for c in commands}
            self.assertTrue(issued <= {"01", "02", "03", "06", "07", "09", "0A"}, issued)
            self.assertFalse(any(c[:2] in ("04", "08", "10", "14", "22", "27", "2E", "2F", "31") for c in commands))
            events = {e["kind"] for e in store.recent_events(session)}
            self.assertTrue({"richtrim_step", "richtrim_result", "exercise_started"} <= events)
        self.run_steps("oil_vapor", ["crankcase"], operate, check)

    def test_decay_survives_a_dropped_adapter_session_at_shutoff(self):
        def operate(capture, ecu, view):
            stage = (view.get("stage") or {}).get("key")
            if view["state"] == "intro" and view["button"] and view["button"]["enabled"]:
                capture.queue("suite_action", {"action": "go", "value": None})
            elif view["id"] == "decay" and stage == "idle" and view["state"] == "recording" and ecu.engine_on \
                    and view["countdown"] and view["countdown"]["elapsed"] >= 1.2:
                ecu.stop_engine()
        def check(body, commands, store, session, capture, ecu):
            step = body["steps"]["decay"]
            self.assertEqual(step["status"], "finished", step)
            self.assertEqual(step["verdict_code"], "fast", step["verdict"])
            self.assertTrue(any("dropped" in e["event"] for e in step["link_events"]), step["link_events"])
            self.assertTrue(any("reconnected" in e["event"] for e in step["link_events"]), step["link_events"])
            events = {e["kind"] for e in store.recent_events(session)}
            self.assertIn("link_restored", events)
            self.assertIn(capture.state()["phase"], ("streaming", "idle", "stopping", "waiting"))
            prior, history = capture.rich_context()
            self.assertIn("decay", prior)
            self.assertEqual(history[0]["session"], session)
        self.run_steps("injector_leak", ["decay"], operate, check, drop=True)

    def test_suite_cannot_start_twice_or_alongside_an_exercise_and_actions_need_a_running_suite(self):
        with TemporaryDirectory() as directory:
            store = Store(Path(directory)/"capture.sqlite3")
            ecu = ScenarioECU("healthy")
            capture = Capture(store, link_factory=lambda connection: ecu)
            try:
                capture.start({"mode": "serial", "address": "/dev/ttyUSB999", "baud": 38400})
                wait_for(lambda: capture.state()["phase"] == "streaming" and capture.state()["scan"] is None, 30)
                with self.assertRaises(ValueError):
                    capture.queue("suite_action", {"action": "go", "value": None})
                with self.assertRaises(ValueError):
                    capture.queue("richtrim", {"steps": ["write-everything"]})
                capture.queue("richtrim", {"steps": ["oil"]})
                with self.assertRaises(ValueError):
                    capture.queue("richtrim", {"steps": ["oil"]})
                wait_for(lambda: capture.state()["exercise"])
                with self.assertRaises(ValueError):
                    capture.queue("exercise", "idle-stability")
                with self.assertRaises(ValueError):
                    capture.queue("suite_action", {"action": "format-disk", "value": None})
                capture.queue("exercise_cancel", None)
                wait_for(lambda: not capture.state()["exercise"])
                self.assertEqual(store.events_of(capture.session, "richtrim_result", 1)[0]["body"]["status"], "cancelled")
            finally:
                capture.close()


class MapSteadinessTests(unittest.TestCase):
    def test_count_suffix_and_adapter_settings_are_allowlisted_and_explained(self):
        from openobd.explain import request_meaning
        self.assertEqual(read_request(1, 0x0B, 1), "010B1")
        self.assertEqual(read_request(1, 0x0B), "010B")
        for bad in ((6, 0xA2, 1), (3, None, 1), (1, 0x0B, 0), (1, 0x0B, 10), (1, 0x0B, "1"), (1, 0x7F, 1)):
            with self.assertRaises(ValueError, msg=bad):
                read_request(*bad)
        self.assertEqual(ADAPTER_SETTINGS, {"ATAT1", "ATAT2"})
        self.assertIn("Intake Manifold Absolute Pressure", request_meaning("010B1"))
        self.assertIn("fast poll", request_meaning("010B1"))
        self.assertIn("Adaptive", request_meaning("ATAT2"))

    def test_steady_idle_map_is_reported_honestly_and_adapter_timing_is_restored(self):
        suite, ecu, now = drive("healthy", steps=["map"])
        body, _ = finish(suite, now)
        step = body["steps"]["map"]
        self.assertEqual(step["status"], "finished", step)
        self.assertEqual(step["verdict_code"], "steady", step["verdict"])
        probe = step["probe"]
        self.assertEqual(probe["chosen"], "count_at2")
        self.assertTrue(probe["count_suffix_worked"] and probe["at2_acknowledged"])
        self.assertGreater(probe["count_at2_hz"], probe["count_hz"])
        self.assertGreater(probe["count_hz"], probe["plain_hz"])
        self.assertGreaterEqual(step["achieved_hz"], 12)
        self.assertEqual(ecu.adapter_cmds, ["ATAT2", "ATAT1"])       # ATAT2 is always put back
        self.assertFalse(suite.adapter_at2)
        idle = step["rows"]["idle"]
        self.assertAlmostEqual(idle["baro_kpa"], 100, delta=1)
        self.assertLess(idle["vs_baro_kpa"], -60)                    # vacuum
        self.assertLessEqual(idle["map"]["swing_p90"], HEURISTIC["map_steady_kpa"])
        self.assertIn("hold2500", step["rows"])
        self.assertNotIn("load", step["rows"])                       # optional load part was skipped
        self.assertEqual(step["stages"]["load"]["skipped"], "Skipped by operator")
        text = step["verdict"]
        self.assertIn("cannot resolve individual valve events", text)
        self.assertIn("no sensor voltage", text)
        self.assertIn("oscilloscope", text)
        self.assertIn("never proof of a cam lobe problem", text)
        self.assertTrue(any("Polling trial" in c for c in step["cite"]))
        self.assertTrue(any("Misfire-count rises seen" in c for c in step["cite"]))

    def test_unsteady_idle_map_with_misfire_rises_on_cylinders_1_and_4_is_only_suggestive(self):
        suite, ecu, now = drive("valvetrain", person=Person(None, load=True), cold=True)
        body, _ = finish(suite, now)
        step = body["steps"]["map"]
        self.assertEqual(step["verdict_code"], "unsteady_with_misfire", step["verdict"])
        self.assertGreaterEqual(step["rows"]["idle"]["map"]["swing_p90"], HEURISTIC["map_unsteady_kpa"])
        cylinders = {e["cylinder"] for e in step["rows"]["idle"]["misfire_rises"]}
        self.assertEqual(cylinders, {1, 4})
        self.assertIn("suggestive", step["verdict"])
        self.assertIn("not proof of a cam lobe problem", step["verdict"])
        self.assertIn("load", step["rows"])
        self.assertEqual(body["steps"]["misfire"]["verdict_code"], "pair")
        self.assertIn("1 and 4", body["steps"]["misfire"]["verdict"])
        summary = body["summary"]
        cause = next(r for r in summary["ranked"] if r["cause"] == "valvetrain")
        self.assertGreaterEqual(cause["score"], 1)
        self.assertTrue(any("MAP" in n for n in cause["for"]))
        self.assertTrue(any("not proof" in n for n in cause["for"]))
        self.assertEqual(summary["idle_map"]["verdict_code"], "unsteady_with_misfire")
        self.assertIn("Do not drive under load", summary["safety_warning"])
        self.assertTrue(any("check-engine light is flashing, do not drive under load" in f for f in summary["flags"]))
        self.assertTrue(any("close to its own limit" in f for f in summary["flags"]))
        self.assertIn("Idle MAP: mean", body["markdown"])
        self.assertIn("**Safety:**", body["markdown"])
        self.assertIn("dealer or shop", cause["next"])
        # The live chart data is bounded and carries the rolling statistics.
        view = suite.live_view()["map_view"]
        self.assertLessEqual(len(view["series"]), 600)

    def test_polling_mode_falls_back_when_the_count_suffix_does_not_help(self):
        suite = RichTrimSuite({0x05, 0x06, 0x07, 0x0B, 0x0C, 0x0D}, "7E8", T0, steps=["map"])
        step = suite.step
        step.probe_times = {0: [T0 + i*.1 for i in range(30)], 1: [T0 + i*.1 for i in range(5)], 2: []}
        step.phase = 2
        step.on_end(richtrim.Stage("probe", "", ""), T0 + 9)
        self.assertEqual(step.chosen, "plain")
        self.assertIsNone(step.count)
        step.probe_times = {0: [T0 + i*.2 for i in range(15)], 1: [T0 + i*.1 for i in range(30)], 2: []}
        step.on_end(richtrim.Stage("probe", "", ""), T0 + 9)
        self.assertEqual(step.chosen, "count")
        self.assertEqual(step.count, 1)

    def test_map_step_needs_enough_readings_to_judge(self):
        suite = RichTrimSuite({0x05, 0x06, 0x07, 0x0B, 0x0C, 0x0D}, "7E8", T0, steps=["map"])
        step = suite.step
        step.data["idle"] = {"map": [(i*.5, 33 + (i % 2)) for i in range(8)]}
        result = step.analyze()
        self.assertEqual(result["verdict_code"], "insufficient")

    def test_requests_stay_read_only_during_the_map_step(self):
        suite, ecu, now = drive("valvetrain", steps=["map"])
        issued = set()
        suite2 = RichTrimSuite(set(ecu.parameters()), "7E8", T0, steps=["map"])
        n = T0
        for _ in range(800):
            request = suite2.next_request(n)
            if request:
                mode, pid, *extra = request
                if mode != "adapter":
                    read_request(mode, pid, *extra)
                issued.add(mode)
            n += .1
        self.assertTrue(issued <= {1, 6, "adapter"}, issued)

    def test_fast_poll_through_the_real_worker_restores_adapter_timing(self):
        def operate(capture, ecu, view):
            stage = (view.get("stage") or {}).get("key")
            if view["state"] == "intro" and view["button"] and view["button"]["enabled"]:
                capture.queue("suite_action", {"action": "go", "value": None})
            elif view["id"] == "map" and stage == "hold2500":
                ecu.mode = "hold"
            elif view["id"] == "map" and stage == "load":
                ecu.mode = "idle"
                if view["state"] == "waiting":
                    capture.queue("suite_action", {"action": "skip", "value": None})
        def check(body, commands, store, session, capture, ecu):
            step = body["steps"]["map"]
            self.assertEqual(step["status"], "finished", step)
            self.assertTrue(any(c.endswith("1") and len(c) == 5 and c.startswith("010B") for c in ecu.commands), "count suffix was used")
            at = [c for c in ecu.commands if c.startswith("ATAT")]
            self.assertEqual(at[-1], "ATAT1", at)                  # adaptive timing restored at the end
            if "ATAT2" in at:
                self.assertGreater(at.index("ATAT1", at.index("ATAT2")), at.index("ATAT2"))
            self.assertGreater(step["achieved_hz"] or 0, 2)
            allowed = {"01", "02", "03", "06", "07", "09", "0A"}
            self.assertTrue({c[:2] for c in commands} <= allowed)
        CaptureIntegrationTests.run_steps(self, "healthy", ["map"], operate, check)


class SymptomTests(unittest.TestCase):
    def test_symptoms_start_empty_and_keep_only_operator_text(self):
        from openobd.review import load_symptoms, symptoms_for
        from openobd.server import save_symptoms
        for profile in ("auto", "test-alpha-2017-15"):
            self.assertEqual(symptoms_for(None, profile), ("", None))
        with TemporaryDirectory() as directory:
            path = Path(directory)/"symptoms.json"
            self.assertEqual(symptoms_for(path, "auto"), ("", None))
            save_symptoms(path, "auto", "Stalls at stop lights")
            self.assertEqual(symptoms_for(path, "auto")[0], "Stalls at stop lights")
            self.assertEqual(symptoms_for(path, "test-alpha-2017-15"), ("", None))
            save_symptoms(path, "auto", "Only my own words")
            self.assertEqual(symptoms_for(path, "auto")[0], "Only my own words")
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")


if __name__ == "__main__":
    unittest.main()