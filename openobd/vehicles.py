"""Vehicle identity sources and data-only diagnostic reference profiles."""

from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener
import json
import re


VIN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
AUTOMATIC = {"id": "auto", "label": "Automatic · standard OBD-II"}
PROFILE_FILES = Path(__file__).with_name("vehicle_profiles")
PROFILES = {AUTOMATIC["id"]: AUTOMATIC}
# Common world manufacturer identifiers (VIN characters 1-3), used only as an
# offline hint. A vehicle profile's own "wmi" list takes precedence.
WMI_MAKES = {
    "Honda": ("1HG", "JHM", "2HG", "19X", "5FN", "5J6", "2HK", "JHL", "7FA", "SHH", "SHS", "3HG", "3CZ"),
    "Acura": ("19U", "JH4", "5J8", "2HN"),
    "Toyota": ("4T1", "4T3", "4T4", "5TD", "5TF", "5TE", "JTD", "JTE", "JTM", "JTN", "2T1", "2T3", "JTK", "7MU"),
    "Lexus": ("JTH", "JTJ", "2T2", "58A"),
    "Nissan": ("1N4", "1N6", "JN1", "JN8", "3N1", "5N1"),
    "Ford": ("1FA", "1FM", "1FT", "3FA", "2FM"),
    "Chevrolet": ("1G1", "1GC", "2G1", "3GN", "1GN"),
    "Subaru": ("4S3", "4S4", "JF1", "JF2"),
    "Hyundai": ("5NP", "KMH", "KM8"),
    "Kia": ("KNA", "KND", "5XY"),
    "Mazda": ("JM1", "JM3", "3MZ"),
    "Volkswagen": ("3VW", "WVW", "1VW", "WVG"),
    "Tesla": ("5YJ", "7SA", "LRW"),
}
WMI_HINTS = {code: make for make, codes in WMI_MAKES.items() for code in codes}
# VIN position 10 model-year code (1980-2009 cycle shown; repeats every 30 years).
YEAR_CODES = "ABCDEFGHJKLMNPRSTVWXY123456789"


def vin_years(vin):
    """Both candidate model years for VIN position 10 (the code repeats every 30 years)."""
    if not isinstance(vin, str) or len(vin) != 17 or vin[9] not in YEAR_CODES:
        return []
    index = YEAR_CODES.index(vin[9])
    return [1980 + index, 2010 + index]
for path in sorted(PROFILE_FILES.glob("*.json")):
    profile = json.loads(path.read_text(encoding="utf-8"))
    PROFILES[profile["id"]] = profile
    for code in profile.get("wmi", []):
        WMI_HINTS[code] = profile["make"]


def vin_pattern(vin):
    if not isinstance(vin, str) or not VIN.fullmatch(vin):
        raise ValueError("A valid ECU-reported VIN is required")
    # NHTSA accepts encoded attributes alone. Do not send the unique serial
    # sequence or the check digit that includes it.
    return vin[:8]+"*"+vin[9:11]+"******"


def identity(profile_name, observations, lookup):
    vins = {row["vin"] for row in observations}
    vin = next(iter(vins)) if len(vins) == 1 else None
    profile = next((entry for entry in PROFILES.values() if entry["label"] == profile_name), AUTOMATIC)
    lookup = lookup if vin and lookup and lookup["pattern"] == vin_pattern(vin) else {}
    make = lookup.get("make") or (WMI_HINTS.get(vin[:3]) if vin else None)
    resolved = lookup | {"make": make}
    compared = ("make", "model", "year", "liters")
    mismatch = any(resolved.get(key) and profile.get(key) and
                   normalized(key, profile[key]) != normalized(key, resolved[key]) for key in compared)
    matches = [
        entry for entry in PROFILES.values() if entry.get("make") and entry.get("model") and
        all(resolved.get(key) and normalized(key, entry[key]) == normalized(key, resolved[key])
            for key in compared if key in entry)
    ]
    # An operator choice stays separate from any reference matched on the VIN attributes.
    matched = matches[0] if len(matches) == 1 else None
    warnings = []
    if vin and profile.get("make") and make and normalized("make", make) != normalized("make", profile["make"]):
        warnings.append(f"The selected profile is {profile['make']} {profile.get('model', '')}".rstrip() +
                        f", but the VIN this ECU reported (starting {vin[:3]}) belongs to {make}.")
    years = vin_years(vin) if vin else []
    if vin and profile.get("year") and years and int(profile["year"]) not in years:
        warnings.append(f"The selected profile is model year {profile['year']}, but the VIN encodes "
                        f"{' or '.join(str(y) for y in years if y <= 2039)}.")
    if not vin and profile.get("make"):
        warnings.append("No VIN has been read yet, so the selected profile is not confirmed by the vehicle.")
    mismatch = mismatch or bool(warnings and vin)
    return {"vin": vin, "observations": observations, "conflicting_vins": len(vins) > 1,
            "make_hint": make, "details": lookup, "profile": profile, "matched_profile": matched,
            "profile_mismatch": mismatch, "warnings": warnings,
            "vin_years": years}


def normalized(field, value):
    if field == "liters":
        try:
            return round(float(value), 1)
        except ValueError:
            pass
    return str(value).casefold()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def decode_vpic(vin):
    pattern = vin_pattern(vin)
    url = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/"
    request = Request(url+quote(pattern, safe="*")+"?format=json", headers={"Accept": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=6) as response:
            data = response.read(128_001)
        if len(data) > 128_000:
            raise ValueError("NHTSA returned an oversized response")
        row = json.loads(data)["Results"][0]
        if not isinstance(row, dict):
            raise ValueError("NHTSA returned an invalid vehicle record")
    except (URLError, TimeoutError, TypeError, KeyError, IndexError, ValueError) as error:
        raise ValueError("NHTSA vPIC lookup is unavailable or returned an unexpected response") from error
    fields = {
        "Make": "make", "Model": "model", "ModelYear": "year", "Trim": "trim",
        "EngineModel": "engine", "DisplacementL": "liters", "EngineCylinders": "cylinders",
        "FuelTypePrimary": "fuel", "ElectrificationLevel": "electrification", "ErrorCode": "vpic_codes",
    }
    details = {key: row[field].strip()[:100] for field, key in fields.items()
               if isinstance(row.get(field), str) and row[field].strip() not in ("", "Not Applicable")}
    if not details.get("make") or not details.get("model"):
        raise ValueError("NHTSA did not identify a make and model from this VIN pattern")
    return {"source": "NHTSA vPIC · partial VIN", "pattern": pattern, **details}


def applied_profile(vehicle):
    """The profile whose vehicle-specific wording may be used.

    Only a VIN-matched profile qualifies. A selected profile that disagrees with
    the VIN, a missing VIN, or conflicting VINs must not leak vehicle-specific
    assumptions such as a CVT onto the wrong vehicle.
    """
    if not isinstance(vehicle, dict) or vehicle.get("conflicting_vins"):
        return None
    return vehicle.get("matched_profile")
