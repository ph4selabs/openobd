"""Plain-language explanations for recorded exchanges and trouble codes.

Everything here is derived from the recorded request, the exact adapter bytes and
the decoded items already stored with each exchange. Nothing here talks to an
adapter. Unknown meanings are reported as unknown rather than guessed.
"""

from functools import lru_cache
from pathlib import Path
import json
import re

from .protocol import BASES, INFO, LIVE, PID_SIGNALS, can_payloads


REFERENCE = Path(__file__).with_name("reference")

# ELM327 v1.x datasheet command meanings for the setup commands this app sends.
AT_COMMANDS = {
    "ATZ": "Reset the adapter (the reply normally includes its ELM327 version)",
    "ATM0": "Memory off: do not store the protocol in the adapter",
    "ATE0": "Echo off: the adapter does not repeat each command",
    "ATL0": "Linefeeds off",
    "ATS1": "Spaces on between bytes",
    "ATH1": "Headers on, so each reply shows which ECU answered",
    "ATD0": "Do not show the CAN data length byte",
    "ATCAF1": "CAN auto-formatting on (adapter adds/strips ISO-TP length bytes)",
    "ATCFC1": "CAN flow control on, needed for multi-frame replies such as the VIN",
    "ATAT1": "Adaptive response timing on",
    "ATAT2": "Adaptive response timing, aggressive (faster polling; adapter setting only)",
    "ATST64": "Response timeout about 400 ms (0x64 × 4 ms)",
    "ATTP6": "Try protocol 6: ISO 15765-4 CAN, 11-bit IDs, 500 kbit/s (not saved)",
    "ATTP7": "Try protocol 7: ISO 15765-4 CAN, 29-bit IDs, 500 kbit/s (not saved)",
    "ATSH7DF": "Send requests to the 11-bit functional (all-ECU) address 7DF",
    "ATSH18DB33F1": "Send requests to the 29-bit functional (all-ECU) address",
    "ATSHDB33F1": "Send requests to the 29-bit functional address (older adapter form)",
    "ATCP18": "Set the 29-bit CAN priority byte to 18",
}

MODES = {
    0x01: "Mode 01 · current powertrain data",
    0x02: "Mode 02 · freeze frame (conditions stored when a code set)",
    0x03: "Mode 03 · confirmed (stored) emission trouble codes",
    0x06: "Mode 06 · onboard monitor test results",
    0x07: "Mode 07 · pending trouble codes (this or last drive cycle)",
    0x09: "Mode 09 · vehicle information",
    0x0A: "Mode 0A · permanent trouble codes",
}

DTC_STATUS = {
    "Confirmed": ("Confirmed (stored). The ECU matured this fault and normally turns the check-engine "
                  "light on for emission faults. Mode 03."),
    "Pending": ("Pending. The fault was seen on the current or last drive cycle but has not been "
                "confirmed yet; it may clear on its own or mature into a confirmed code. Mode 07."),
    "Permanent": ("Permanent. Cannot be erased with a scan tool; the ECU clears it itself after its "
                  "monitor runs and passes. Mode 0A."),
}

READINESS = {
    "since_clear": ("Readiness since codes were last cleared (Mode 01 PID 01). Clearing codes or disconnecting "
                    "the battery resets every monitor to Incomplete; each one completes on its own once the "
                    "ECU has seen its enabling conditions (temperatures, speeds, steady cruise, cool-down)."),
    "this_cycle": ("Monitor status for this drive cycle only (Mode 01 PID 41). Most monitors need a real drive, so "
                   "'not complete this cycle' after a short idle capture is normal and is not a fault."),
    "EGR and/or VVT": "Newer J1979 revisions define this bit as 'EGR and/or VVT system'; on many gasoline engines it is the VVT/cam phasing monitor.",
    "EGR/VVT": "Same bit as 'EGR and/or VVT' (older label stored by OpenOBD 0.1.7 and earlier).",
    "Misfire": "Runs continuously while the engine runs.",
    "Fuel system": "Runs continuously in closed loop.",
    "Comprehensive components": "Continuous circuit and rationality checks of sensors and actuators.",
}

# Physical response addresses. J1979 fixes the ranges; which module sits at each
# address is a common convention, not a guarantee for every vehicle.
ECU_ROLES = {
    "7E8": "Engine control module (PCM/ECM)",
    "7E9": "Transmission control module (TCM)",
    "7EA": "ECU #3 · role varies by vehicle",
    "7EB": "ECU #4 · role varies by vehicle",
    "18DAF110": "Engine control module (PCM/ECM), 29-bit",
    "18DAF118": "Transmission control module (TCM), 29-bit",
    "18DAF11E": "29-bit address 1E · role varies by vehicle",
}

# SAE J1979 Mode 06 monitor IDs (OBD MID assignments).
MIDS = {
    **{0x01 + i: f"Oxygen sensor monitor B{i//4+1}S{i%4+1}" for i in range(8)},
    0x21: "Catalyst monitor Bank 1", 0x22: "Catalyst monitor Bank 2",
    0x23: "Catalyst monitor Bank 3", 0x24: "Catalyst monitor Bank 4",
    0x31: "EGR monitor Bank 1", 0x32: "EGR monitor Bank 2",
    0x35: "VVT monitor Bank 1", 0x36: "VVT monitor Bank 2",
    0x39: "EVAP monitor (cap off / 0.150\")", 0x3A: "EVAP monitor (0.090\")",
    0x3B: "EVAP monitor (0.040\")", 0x3C: "EVAP monitor (0.020\")", 0x3D: "Purge flow monitor",
    **{0x41 + i: f"Oxygen sensor heater monitor B{i//4+1}S{i%4+1}" for i in range(8)},
    0x61: "Heated catalyst monitor Bank 1", 0x62: "Heated catalyst monitor Bank 2",
    0x71: "Secondary air monitor 1", 0x72: "Secondary air monitor 2",
    0x81: "Fuel system monitor Bank 1", 0x82: "Fuel system monitor Bank 2",
    0xA1: "Misfire, all cylinders",
    **{0xA2 + i: f"Misfire cylinder {i+1}" for i in range(12)},
}


@lru_cache(maxsize=1)
def dtc_table():
    data = json.loads((REFERENCE/"dtc_generic.json").read_text(encoding="utf-8"))
    return data["codes"], data["source"]


SYSTEMS = {"P": "Powertrain", "C": "Chassis", "B": "Body", "U": "Network/communication"}


def dtc_meaning(code, make=None):
    """Return the generic SAE description, or say plainly that it is not known."""
    if not isinstance(code, str) or not re.fullmatch(r"[PCBU][0-3][0-9A-F]{3}", code):
        return {"code": code, "meaning": None, "known": False, "note": "Not a valid trouble code"}
    codes, source = dtc_table()
    system = SYSTEMS[code[0]]
    generic = code[1] in "02" or (code[0] == "P" and code[1:3] == "34") or (code[0] == "U" and code[1] == "3")
    meaning = codes.get(code)
    if meaning:
        return {"code": code, "system": system, "meaning": meaning, "known": True,
                "scope": "Generic SAE J2012", "source": source}
    if not generic:
        return {"code": code, "system": system, "meaning": None, "known": False,
                "scope": "Manufacturer-specific",
                "note": "Manufacturer-specific code. Its meaning must come from "
                        + (f"{make} service information." if make else
                           "the vehicle manufacturer's service information.")}
    return {"code": code, "system": system, "meaning": None, "known": False, "scope": "Generic SAE J2012",
            "note": "Not in the bundled generic table. Meaning unknown here."}


def ecu_role(ecu, profile=None):
    """Generic module label. A transmission type (for example CVT) is added only when
    `profile` is the VIN-matched profile that states it — never a mismatched selection."""
    role = ECU_ROLES.get(ecu, "Responder role unknown")
    transmission = profile.get("transmission") if isinstance(profile, dict) else None
    if transmission and ecu in ("7E9", "18DAF118"):
        suffix = ", 29-bit" if role.endswith("29-bit") else ""
        return f"Transmission control module (TCM/{transmission}){suffix}"
    return role


def request_meaning(command):
    command = (command or "").strip().upper()
    if command.startswith("AT"):
        return AT_COMMANDS.get(command, "Adapter setting (ELM327 AT command)")
    if re.fullmatch(r"01[0-9A-F]{2}[1-9]", command):
        return request_meaning(command[:4]) + " · fast poll: the adapter stops waiting after the first reply"
    if not re.fullmatch(r"(?:[0-9A-F]{2})+", command):
        return "Unrecognized request"
    mode = int(command[:2], 16)
    pid = int(command[2:4], 16) if len(command) >= 4 else None
    base = MODES.get(mode, f"Mode {mode:02X}")
    if pid is None:
        return base
    if pid in BASES and mode in (1, 2, 6, 9):
        upper = 0xFF if pid == 0xE0 else pid + 0x20
        return f"{base} · which items {pid+1:02X}–{upper:02X} are supported"
    if mode in (1, 2):
        if pid == 1:
            return f"{base} · PID 01 · check-engine light, code count and readiness monitors"
        if pid == 2:
            return f"{base} · PID 02 · which code triggered the freeze frame"
        if pid == 0x41:
            return f"{base} · PID 41 · monitor status this drive cycle"
        if pid == 0x4F:
            return f"{base} · PID 4F · scaling for lambda/oxygen/MAP values"
        fields = PID_SIGNALS.get(pid)
        if fields:
            return f"{base} · PID {pid:02X} · " + ", ".join(f.title for f in fields[:3])
        return f"{base} · PID {pid:02X} · not in this app's catalog"
    if mode == 6:
        return f"{base} · MID {pid:02X} · {MIDS.get(pid, 'monitor ID not in the bundled J1979 list')}"
    if mode == 9:
        return f"{base} · {INFO.get(pid, f'item {pid:02X}')}"
    return base


def _value_text(item):
    kind, key, value = item["kind"], item["key"], item["value"]
    if kind in ("sample", "freeze"):
        signal = next((s for fields in PID_SIGNALS.values() for s in fields if s.key == key), None)
        if key == "trigger":
            return f"Freeze frame trigger code: {value}" if value else "No freeze frame stored"
        if signal is None:
            return f"{key}: {value}"
        if isinstance(value, float):
            value = round(value, 3)
        return f"{signal.title}: {value}{(' ' + signal.unit) if signal.unit else ''}"
    if kind == "dtc":
        if not value:
            return f"{key}: no codes stored in this module"
        return f"{key}: " + "; ".join(f"{code} {dtc_meaning(code).get('meaning') or '(meaning unknown)'}"
                                     for code in value)
    if kind == "support":
        return f"Supports {len(value)} item(s): " + (" ".join(f"{p:02X}" for p in value) or "none")
    if kind == "readiness":
        monitors = value.get("monitors", {})
        if key == "since_clear":
            incomplete = [name for name, state in monitors.items() if state == "Incomplete"]
            return (f"Since codes were last cleared: check-engine light commanded {'ON' if value.get('mil') else 'OFF'}, "
                    f"{value.get('dtc_count', 0)} confirmed emission code(s); "
                    + (f"not yet complete: {', '.join(incomplete)}" if incomplete else "all supported monitors complete")
                    + ". Monitors reset when codes are cleared and complete once their enabling conditions are met.")
        pending = [name for name, state in monitors.items()
                   if isinstance(state, dict) and state.get("enabled") and not state.get("complete")]
        return ("This drive cycle: " + (f"not complete yet: {', '.join(pending)}" if pending else
                                        "every enabled monitor has completed")
                + ". After a short idle capture, 'not complete this drive cycle' is normal.")
    if kind == "mode06":
        mid = int(value["mid"], 16)
        label = MIDS.get(mid, f"MID {value['mid']}")
        if "value" in value:
            limits = ("no limit reported (placeholder)" if value.get("limit_placeholder")
                      else f"ECU limits {value['min']}–{value['max']}")
            return f"{label} · TID {value['tid']}: {value['value']} {value.get('unit', '')} ({limits}) · {value['status']}"
        return (f"{label} · TID {value['tid']}: raw {value['value_raw']} (limits {value['min_raw']}–{value['max_raw']}, "
                f"scaling ID {value['scaling_id']} not decoded here)")
    if kind == "info":
        return f"{key}: {', '.join(value)}"
    if kind == "scale":
        return "Scaling bytes: " + " ".join(f"{b:02X}" for b in value)
    if kind == "identity_check":
        return f"Identity check {key}: {value}"
    return f"{kind} {key}: {value}"


STATUS_TEXT = {
    "ok": "Decoded normally", "partial": "Some responders decoded; see the detail",
    "no_data": "The adapter said NO DATA: no ECU answered this request",
    "negative": "An ECU refused the request (negative response)",
    "unparsed": "Reply could not be decoded; raw bytes kept",
    "link_error": "Adapter link problem", "adapter_ready": "Adapter accepted the setting",
    "adapter_error": "Adapter did not acknowledge the setting",
}


def explain_exchange(exchange, profile=None):
    """Explain one stored exchange: request, each responder's bytes, and the decode."""
    command = exchange["command"]
    raw_text = exchange.get("raw_text", "")
    lines = {"request": request_meaning(command), "status": STATUS_TEXT.get(exchange["status"], exchange["status"]),
             "responders": []}
    if not command.startswith("AT"):
        try:
            payloads, issues = can_payloads(raw_text.encode("ascii", errors="replace"), command)
        except (ValueError, UnicodeError):
            payloads, issues = [], []
        items = exchange.get("items", [])
        for ecu, payload in payloads:
            decoded = [_value_text(item) for item in items if item.get("ecu") == ecu]
            entry = {"ecu": ecu, "role": ecu_role(ecu, profile), "payload_hex": payload.hex(" ").upper(),
                     "bytes": _byte_roles(payload, command), "decoded": decoded}
            if payload[:1] == b"\x7f":
                entry["decoded"] = [f"Negative response code {payload[2]:02X}" if len(payload) > 2 else "Negative response"]
            lines["responders"].append(entry)
        lines["issues"] = issues
    else:
        reply = re.sub(r"[\r\n>]+", " ", raw_text).strip()
        lines["reply"] = reply or "(empty)"
    return lines


# Standard SAE J1979 conversions, matching the decoders in protocol.py.
FORMULAS = {
    0x04: "A×100/255 %", 0x05: "A−40 °C", 0x06: "(A−128)×100/128 %", 0x07: "(A−128)×100/128 %",
    0x08: "(A−128)×100/128 %", 0x09: "(A−128)×100/128 %", 0x0A: "A×3 kPa", 0x0B: "A kPa",
    0x0C: "(256A+B)/4 rpm", 0x0D: "A km/h", 0x0E: "A/2−64 °", 0x0F: "A−40 °C", 0x10: "(256A+B)/100 g/s",
    0x11: "A×100/255 %", 0x14: "A/200 V", 0x15: "A/200 V", 0x1F: "256A+B s", 0x22: "(256A+B)×0.079 kPa",
    0x23: "(256A+B)×10 kPa", 0x2E: "A×100/255 %", 0x2F: "A×100/255 %", 0x33: "A kPa",
    0x42: "(256A+B)/1000 V", 0x44: "(256A+B)/32768 λ", 0x45: "A×100/255 %", 0x46: "A−40 °C",
    0x59: "(256A+B)×10 kPa", 0x5C: "A−40 °C", 0x5E: "(256A+B)/20 L/h",
}


def _byte_roles(payload, command):
    if not payload:
        return ""
    mode = payload[0] - 0x40
    head = f"{payload[0]:02X} = reply to mode {mode:02X}"
    if mode in (3, 7, 0x0A) and len(payload) > 1:
        return f"{head}; {payload[1]:02X} = {payload[1]} code(s); then 2 bytes per code"
    if mode in (1, 9, 6) and len(payload) > 1:
        rest = " ".join(f"{b:02X}" for b in payload[2:])
        formula = FORMULAS.get(payload[1]) if mode == 1 else None
        return (f"{head}; {payload[1]:02X} = item echoed; data: {rest or '(none)'}"
                + (f" (A = first data byte, B = second; value = {formula})" if formula else ""))
    if mode == 2 and len(payload) > 2:
        rest = " ".join(f"{b:02X}" for b in payload[3:])
        return f"{head}; {payload[1]:02X} = PID; {payload[2]:02X} = frame; data: {rest or '(none)'}"
    return head


EMPTY_DTC_REPLY = {"Confirmed": "43 00", "Pending": "47 00", "Permanent": "4A 00"}
DTC_ORDER = ("Confirmed", "Pending", "Permanent")


def _and_list(words):
    words = [w for w in words if w]
    if not words:
        return ""
    if len(words) == 1:
        return words[0]
    return f"{', '.join(words[:-1])} and {words[-1]}"


def summarize_codes(rows):
    """Group decoded DTC rows so a clean scan is one sentence, not three 'none' rows.

    kind is 'no_response', 'all_clear' (every check empty) or 'codes' (at least one actual code).
    When codes are present, only statuses that have a code are listed; empty checks become one note.
    """
    present = [row for row in rows if row.get("code")]
    empty = [row for row in rows if not row.get("code")]
    modules, checked = [], []
    for row in rows:
        if row["ecu"] not in modules:
            modules.append(row["ecu"])
        if row["status"] in DTC_ORDER and row["status"] not in checked:
            checked.append(row["status"])
    checked = [status for status in DTC_ORDER if status in checked]

    def details(subset):
        result = []
        for status in DTC_ORDER:
            group = [row for row in subset if row["status"] == status]
            if not group:
                continue
            ecus, exchanges = [], []
            for row in group:
                if row["ecu"] not in ecus:
                    ecus.append(row["ecu"])
                if row.get("exchange") is not None and row["exchange"] not in exchanges:
                    exchanges.append(row["exchange"])
            result.append({"status": status, "ecus": ecus, "exchanges": exchanges,
                           "reply": EMPTY_DTC_REPLY.get(status, ""), "rows": group})
        return result

    if not rows:
        return {"kind": "no_response", "headline": "No trouble-code response was decoded (not the same as a clean scan).",
                "codes": [], "empty_note": "", "details": [], "modules": [], "checked": []}
    if not present:
        return {"kind": "all_clear",
                "headline": (f"No trouble codes: {_and_list(s.lower() for s in checked)} all checked on "
                             f"{_and_list(modules)}, all empty"),
                "codes": [], "empty_note": "", "details": details(empty), "modules": modules, "checked": checked}
    empty_statuses = [status for status in checked if status not in {row["status"] for row in present}]
    leftover = [row for row in empty if row["status"] in empty_statuses]
    leftover_modules = []
    for row in leftover:
        if row["ecu"] not in leftover_modules:
            leftover_modules.append(row["ecu"])
    note = (f"Other checks empty: {_and_list(s.lower() for s in empty_statuses)} on {_and_list(leftover_modules)}"
            if empty_statuses else "")
    return {"kind": "codes", "headline": "", "codes": present, "empty_note": note,
            "details": details(leftover), "modules": modules, "checked": checked}


def decoded_codes(items, profile=None):
    """Flatten DTC items into one row per code (or an explicit empty row per module and type)."""
    rows = []
    for item in items:
        if item.get("kind") != "dtc":
            continue
        status = item["key"]
        base = {"status": status, "status_meaning": DTC_STATUS.get(status, ""), "ecu": item["ecu"],
                "ecu_role": ecu_role(item["ecu"], profile), "exchange": item.get("exchange")}
        if not item["value"]:
            rows.append(base | {"code": None, "meaning": f"No {status.lower()} codes reported by this module"})
        for code in item["value"]:
            rows.append(base | dtc_meaning(code, (profile or {}).get("make")) | {"code": code})
    return rows
