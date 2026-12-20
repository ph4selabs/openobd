"""0.1.9: likely-cause reference, the 'worth a look' summary, and fuel-trend arithmetic checked against raw samples."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parent))
from openobd import codes_reference as ref  # noqa: E402
from openobd.elm import Reply  # noqa: E402
from openobd.explain import decoded_codes, dtc_meaning  # noqa: E402
from openobd.store import Store  # noqa: E402
from openobd.trends import LOAD_BINS, RPM_BINS, analyze, load_row, rpm_column  # noqa: E402

from profile_fixture import register  # noqa: E402

TEST_PROFILES = register()
ALPHA = {"id": "test-alpha-2017-15", "label": "2017 Testmaker Alpha 1.5 (test-only)", "make": "Testmaker"}
# A vehicle-specific cause entry that exists only inside this test.
TEST_ENTRY = {"causes": [{"text": "Test cause", "src": "j2012"}], "check": ["Check the test"], "sources": ["j2012"]}


class CauseReferenceTests(unittest.TestCase):
    def test_every_entry_is_sourced_and_has_checks(self):
        data = ref.data()
        entries = list(data["generic"].items()) + [(c, e) for v in data["vehicles"].values() for c, e in v["codes"].items()]
        for code, entry in entries:
            self.assertTrue(dtc_meaning(code)["known"], f"{code} has no J2012 meaning in the bundled table")
            self.assertTrue(entry["causes"] and entry["check"], code)
            for cause in entry["causes"]:
                self.assertIn(cause["src"], data["sources"], f"{code}: {cause['src']}")
            for source in entry["sources"]:
                self.assertIn(source, data["sources"])
        for source in data["sources"].values():
            self.assertTrue(source["url"].startswith("https://") and source["publisher"])

    def test_vehicle_tier_only_for_the_matched_profile(self):
        vehicles = ref.data()["vehicles"]
        vehicles.setdefault("test-alpha-2017-15", {"label": ALPHA["label"], "codes": {}})["codes"]["P0301"] = TEST_ENTRY
        try:
            self.assertEqual(ref.likely("P0301", ALPHA)["tier"], "vehicle")
            self.assertIn("Testmaker Alpha", ref.likely("P0301", ALPHA)["vehicle"])
        finally:
            vehicles.pop("test-alpha-2017-15", None)
        for profile in (None, {"id": "test-beta", "make": "Othertest"}):
            like = ref.likely("P0301", profile)
            self.assertEqual(like["tier"], "generic")
            self.assertNotIn("vehicle", like)
            self.assertIn("not specific", like["headline"])
        self.assertIn("VIN", ref.likely("P0301", None)["generic_reason"])

    def test_no_vehicle_specific_entries_are_bundled(self):
        self.assertEqual(ref.data()["vehicles"], {})
        like = ref.likely("P0300", ALPHA)
        self.assertEqual(like["tier"], "generic")
        self.assertTrue(any("flashing" in step for step in like["check"]))
        for source in ref.data()["sources"].values():
            self.assertTrue(source["url"].startswith("https://"))

    def test_vehicle_profile_without_an_entry_falls_back_to_generic_and_says_so(self):
        vehicles = ref.data()["vehicles"]
        vehicles["test-alpha-2017-15"] = {"label": ALPHA["label"], "codes": {}}
        try:
            like = ref.likely("P0128", ALPHA)
            self.assertEqual(like["tier"], "generic")
            self.assertIn("No 2017 Testmaker Alpha", like["generic_reason"])
        finally:
            vehicles.pop("test-alpha-2017-15", None)

    def test_unknown_code_gets_no_invented_causes(self):
        like = ref.likely("P1234", ALPHA)
        self.assertEqual(like["tier"], "none")
        self.assertNotIn("causes", like)
        self.assertEqual(ref.likely("P2A00", None)["tier"], "none")

    def test_rows_get_a_likely_block_only_when_there_is_a_code(self):
        items = [{"kind": "dtc", "key": "Confirmed", "ecu": "7E8", "exchange": 3, "value": ["P0301", "P0171"]},
                 {"kind": "dtc", "key": "Pending", "ecu": "7E8", "exchange": 4, "value": []}]
        rows = ref.with_causes(decoded_codes(items, ALPHA), ALPHA)
        coded = [r for r in rows if r["code"]]
        self.assertEqual([r["code"] for r in coded], ["P0301", "P0171"])
        self.assertTrue(all(r["likely"]["tier"] == "generic" for r in coded))
        self.assertNotIn("likely", [r for r in rows if not r["code"]][0])

    def test_worth_a_look_uses_only_real_snapshot_data(self):
        readiness = [
            {"kind": "readiness", "key": "since_clear", "ecu": "7E8", "exchange": 1,
             "value": {"mil": False, "dtc_count": 0, "monitors": {"Misfire": "Complete", "Catalyst": "Incomplete"}}},
            {"kind": "readiness", "key": "this_cycle", "ecu": "7E8", "exchange": 2,
             "value": {"monitors": {"Misfire": {"enabled": True, "complete": True}, "EVAP": {"enabled": True, "complete": False}}}}]
        mode06 = [{"kind": "mode06", "key": "x", "ecu": "7E8", "exchange": 5,
                   "value": {"mid": "21", "tid": "A1", "value": 1050, "min": 1000, "max": 0xFFFF, "limit_placeholder": False, "unit": ""}},
                  {"kind": "mode06", "key": "x", "ecu": "7E8", "exchange": 6,
                   "value": {"mid": "35", "tid": "00", "value": 10, "min": 0, "max": 0xFFFF, "limit_placeholder": True}}]
        notes = ref.attention(readiness + mode06, [], [{"id": 9, "command": "0601", "status": "unparsed"}], None, "rough idle")
        titles = " | ".join(n["title"] for n in notes)
        self.assertIn("not complete since codes were cleared", titles)
        self.assertIn("still to run this drive cycle", titles)
        self.assertIn("Mode 06 results at or near their limits", titles)
        self.assertIn("incomplete or unreadable", titles)
        self.assertIn("Reported symptoms", titles)
        near = next(n for n in notes if n["title"].startswith("Mode 06"))["detail"]
        self.assertIn("MID 21", near)          # 1050 against a real minimum of 1000
        self.assertNotIn("MID 35", near)       # placeholder bounds never count as near-limit
        self.assertEqual(ref.attention([], [], [], None, None), [])

    def test_placeholder_bounds_are_not_limits(self):
        self.assertFalse(ref._near(5, 0, 0xFFFF))
        self.assertTrue(ref._near(1020, 1000, 2000))
        self.assertTrue(ref._near(900, 1000, 2000))
        self.assertFalse(ref._near(1500, 1000, 2000))


class FixtureScanTests(unittest.TestCase):
    """The test-only fixture (tests/dtc_fixture.py) carries P0301 and P0171 through the same path /api/scan uses."""

    def scan(self, matched):
        from dtc_fixture import build
        from openobd.vehicles import applied_profile
        with TemporaryDirectory() as directory:
            session = build(directory, matched)
            store = Store(Path(directory)/"capture.sqlite3")
            result = store.scans(session, None, None, 0)
            profile = applied_profile(store.session(session)["vehicle"])
            store.close()
        codes = decoded_codes(result["items"], profile)
        return profile, ref.with_causes(codes, profile), ref.attention(result["items"], codes, result["problem_exchanges"], profile, "")

    def test_matched_vin_gets_codes_with_general_causes(self):
        profile, rows, notes = self.scan(True)
        self.assertEqual(profile["id"], "test-alpha-2017-15")
        coded = {r["code"]: r for r in rows if r["code"]}
        self.assertEqual(set(coded), {"P0301", "P0171"})
        self.assertTrue(all(r["likely"]["tier"] == "generic" for r in coded.values()))
        self.assertEqual(coded["P0301"]["status"], "Confirmed")
        self.assertIn("Misfire", coded["P0301"]["meaning"])
        self.assertTrue(any("incomplete or unreadable" in n["title"] for n in notes))

    def test_unmatched_vin_gets_only_general_causes(self):
        profile, rows, _ = self.scan(False)
        self.assertIsNone(profile)
        for row in (r for r in rows if r["code"]):
            self.assertEqual(row["likely"]["tier"], "generic")
            self.assertNotIn("vehicle", row["likely"])


class ScrollCheckTests(unittest.TestCase):
    """Real-browser scroll acceptance (CDP wheel/touch/pen/keyboard). Skipped where node or Chromium is absent."""

    def test_scroll_matrix_quick(self):
        import os, shutil, subprocess
        from threading import Thread
        from openobd.server import Server, State
        script = Path(__file__).parent/"scroll_check.mjs"
        chrome = next((c for c in (os.environ.get("CHROME_BIN"), shutil.which("google-chrome"), shutil.which("chromium")) if c), None)
        if not shutil.which("node") or not chrome or not os.environ.get("PUPPETEER_FROM"):
            self.skipTest("needs node, Chromium and PUPPETEER_FROM=<package.json of a folder that has puppeteer-core>")
        with TemporaryDirectory() as directory:
            from dtc_fixture import build
            build(directory)
            state = State(Path(directory))
            with Server(0, state) as server:
                Thread(target=server.serve_forever, daemon=True).start()
                try:
                    url = f"http://{server.host}/"
                    run = subprocess.run(["node", str(script), url, "1", "--quick"], capture_output=True, text=True, timeout=600,
                                         env=os.environ | {"CHROME_BIN": chrome})
                finally:
                    server.shutdown()
        self.assertEqual(run.returncode, 0, run.stdout[-3000:] + run.stderr[-1000:])


class TrendArithmeticTests(unittest.TestCase):
    def test_bin_edges_and_guards(self):
        self.assertEqual([rpm_column(v) for v in (0, 999.9, 1000, 1499, 2500, 4999, 5000, 9000)], [0, 0, 1, 1, 4, 6, 7, 7])
        self.assertEqual([load_row(v) for v in (0, 19.99, 20, 34, 35, 64.99, 65, 79.99, 80, 120)], [5, 5, 4, 4, 3, 2, 1, 1, 0, 0])
        for bad in (None, float("nan"), -1, "x"):
            self.assertIsNone(rpm_column(bad))
            self.assertIsNone(load_row(bad))

    def build(self, directory, samples):
        store = Store(Path(directory)/"capture.sqlite3")
        session, segment = store.start("serial", "fixture", "test", "trend fixture")
        for i, row in enumerate(samples):
            t = 1_700_000_000 + i
            items = [("sample", key, "7E8", value) for key, value in row.items()]
            store.record(session, segment, None, Reply("0105", t, t, 1.0, b"x"), "ok", "", items)
        store.finish(session)
        return store, session

    def fixture_samples(self):
        samples = []
        rpms = [700, 1000, 1250, 1500, 2600, 3500, 4999, 5200]
        loads = [10, 20, 34.9, 35, 64, 65, 80, 130]
        n = 0
        for rpm, load in zip(rpms, loads):
            for k in range(4):                       # 4 samples per (rpm, load) pair → every used cell has 4
                n += 1
                samples.append({"rpm": rpm, "load": load, "stft": 1.0 + k, "ltft": 2.0 + n % 3,
                                "stft_b2": -1.5 + k, "ltft_b2": 5.0 + n % 2})
        return samples

    def test_each_cell_mean_equals_mean_of_total_trim_of_its_samples(self):
        samples = self.fixture_samples()
        with TemporaryDirectory() as directory:
            store, session = self.build(directory, samples)
            result = analyze(store, [session])
            store.close()
        for bank, (s_key, l_key) in (("b1", ("stft", "ltft")), ("b2", ("stft_b2", "ltft_b2"))):
            expected = {}
            for row in samples:                      # independent binning, written out with plain comparisons
                col = max(i for i, edge in enumerate(RPM_BINS) if row["rpm"] >= edge)
                lrow = next(i for i, edge in enumerate(LOAD_BINS) if row["load"] >= edge)
                expected.setdefault((lrow, col), []).append(row[s_key] + row[l_key])
            grid = result["map"][bank]
            self.assertEqual(len(grid), len(LOAD_BINS))
            for (r, c), values in expected.items():
                cell = grid[r][c]
                self.assertIsNotNone(cell, f"{bank} cell {(r, c)} missing")
                self.assertAlmostEqual(cell["avg"], sum(values)/len(values), places=9)
                self.assertEqual(cell["n"], len(values))
            filled = {(r, c) for r, row in enumerate(grid) for c, cell in enumerate(row) if cell}
            self.assertEqual(filled, set(expected))
            self.assertEqual(result["map_info"][bank]["samples"], len(samples))
            self.assertEqual(result["map_info"][bank]["hidden"], 0)
        self.assertEqual(result["map_axes"]["load_ranges"][0], [80, None])
        self.assertEqual(result["map_axes"]["load_ranges"][1], [65, 80])

    def test_sparse_cells_are_hidden_but_counted_and_unmappable_samples_are_reported(self):
        samples = [{"stft": 2.0, "ltft": 1.0}]                                                          # no rpm or load yet
        samples += self.fixture_samples()[:8] + [{"rpm": 3500, "load": 50, "stft": 9.0, "ltft": 1.0}]  # one lonely sample in its own cell
        with TemporaryDirectory() as directory:
            store, session = self.build(directory, samples)
            info = analyze(store, [session])["map_info"]["b1"]
            store.close()
        self.assertEqual(info["unmapped"], 1)
        self.assertGreaterEqual(info["hidden"], 1)

    def test_bank_split_is_paired_and_signed_and_totals_match_raw(self):
        samples = self.fixture_samples()
        with TemporaryDirectory() as directory:
            store, session = self.build(directory, samples)
            result = analyze(store, [session])
            store.close()
        total_b1 = [r["stft"] + r["ltft"] for r in samples]
        total_b2 = [r["stft_b2"] + r["ltft_b2"] for r in samples]
        self.assertAlmostEqual(result["kpis"]["total_b1"]["value"], sum(total_b1)/len(total_b1), places=9)
        self.assertAlmostEqual(result["kpis"]["total_b2"]["value"], sum(total_b2)/len(total_b2), places=9)
        split = result["kpis"]["bank_split"]
        self.assertAlmostEqual(split["value"], sum(b - a for a, b in zip(total_b1, total_b2))/len(samples), places=9)
        self.assertLess(split["value"], 0)                      # B2 is richer in the fixture: negative, not an absolute value
        self.assertEqual(split["n"], len(samples))


if __name__ == "__main__":
    unittest.main()
