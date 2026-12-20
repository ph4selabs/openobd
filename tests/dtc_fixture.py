"""TEST-ONLY fixture: a recording that contains real-format trouble codes (P0301, P0171).

Not shipped and not real car data. The VIN is a made-up pattern, the lookup event is hand-written, and every
value below exists only so the Codes page can be exercised. Build it with:
    python3 tests/dtc_fixture.py /tmp/openobd-fixture [--generic]
"""
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from openobd.elm import Reply  # noqa: E402
from openobd.store import Store  # noqa: E402
from openobd.vehicles import vin_pattern  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from profile_fixture import register  # noqa: E402

register()

VIN = "ZZ1RW2H57HL000000"        # fabricated, not a real vehicle
PROFILE = "2017 Testmaker Alpha 1.5 (test-only)"


def build(directory, matched=True):
    store = Store(Path(directory)/"capture.sqlite3")
    session, segment = store.start("serial", "FIXTURE (not real data)", PROFILE, "FIXTURE · test codes P0301 and P0171")
    scan = store.start_scan(session, segment)
    t = time.time() - 600

    def rec(command, items, status="ok", n=[0]):
        n[0] += 1
        return store.record(session, segment, scan, Reply(command, t+n[0], t+n[0], 90.0, b"fixture"), status, "", items)

    rec("0902", [("info", "VIN", "7E8", [VIN])])
    rec("03", [("dtc", "Confirmed", "7E8", ["P0301", "P0171"])])
    rec("07", [("dtc", "Pending", "7E8", [])])
    rec("0A", [("dtc", "Permanent", "7E8", [])])
    rec("0101", [("readiness", "since_clear", "7E8", {"mil": True, "dtc_count": 2, "monitors": {
        "Misfire": "Complete", "Fuel system": "Complete", "Components": "Complete", "Catalyst": "Incomplete"}})])
    rec("0141", [("readiness", "this_cycle", "7E8", {"mil": True, "monitors": {
        "Misfire": {"enabled": True, "complete": True}, "Catalyst": {"enabled": True, "complete": False}}})])
    rec("0601", [], status="unparsed")
    store.finish_scan(scan, "finished")
    if matched:
        store.event(session, segment, "vehicle_lookup", {"make": "Testmaker", "model": "Alpha", "year": 2017, "liters": "1.5",
                    "engine": "1.5L turbo (fixture)", "pattern": vin_pattern(VIN), "source": "FIXTURE lookup, not NHTSA"})
    store.finish(session)
    store.close()
    return session


if __name__ == "__main__":
    print(build(sys.argv[1], "--generic" not in sys.argv))
