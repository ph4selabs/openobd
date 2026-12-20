"""TEST-ONLY vehicle profiles. Registered in memory by the tests; never shipped in the release.

They use invented makes so the profile matching, mismatch warnings and per-profile symptoms can be
tested without bundling any real vehicle profile.
"""
from openobd.vehicles import PROFILES, WMI_HINTS

TEST_PROFILES = [
    {"id": "test-alpha-2017-15", "label": "2017 Testmaker Alpha 1.5 (test-only)", "make": "Testmaker",
     "model": "Alpha", "year": 2017, "liters": "1.5", "transmission": "CVT", "wmi": ["ZZ1"]},
    {"id": "test-beta", "label": "Othertest Beta (test-only)", "make": "Othertest", "model": "Beta",
     "wmi": ["ZZ2"]},
]


def register():
    for profile in TEST_PROFILES:
        PROFILES[profile["id"]] = dict(profile)
        for code in profile["wmi"]:
            WMI_HINTS[code] = profile["make"]
    return {p["id"]: PROFILES[p["id"]] for p in TEST_PROFILES}


ALPHA = TEST_PROFILES[0]
BETA = TEST_PROFILES[1]
ALPHA_VIN = "ZZ1RW2H57HL000001"     # fabricated, not a real vehicle
BETA_VIN = "ZZ2ZZRAH5LS000001"      # fabricated, not a real vehicle
