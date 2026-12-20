"""Data definitions and decoders for SAE J1979 on ISO 15765-4 CAN."""

from dataclasses import dataclass
import re


def unsigned(data):
    return int.from_bytes(data, "big")


def trim(byte):
    return (byte - 128) * 100 / 128


@dataclass(frozen=True)
class Signal:
    key: str
    title: str
    unit: str
    group: str
    size: int
    interval: float
    decode: object
    note: str = ""
    origin: str = "SAE J1979"

    def public(self):
        return {key: getattr(self, key) for key in (
            "key", "title", "unit", "group", "interval", "note", "origin"
        )}


FUEL_STATUS = {
    0: "Not reported", 1: "Open loop · warm-up", 2: "Closed loop · oxygen feedback",
    4: "Open loop · load or deceleration", 8: "Open loop · system fault",
    16: "Closed loop · feedback fault",
}


def fuel_status(data):
    return FUEL_STATUS.get(data[0], f"Unrecognized status 0x{data[0]:02X}")


PERCENT = lambda b: b[0] * 100 / 255
TEMPERATURE = lambda b: b[0] - 40

LIVE = {
    0x03: Signal("fuel_status", "Fuel System 1 Status", "", "Fuel", 2, 2, fuel_status,
                 "System 1 only; verify feedback is active before interpreting trims."),
    0x04: Signal("load", "Calculated Engine Load", "%", "Engine", 1, 1, PERCENT),
    0x05: Signal("coolant", "Engine Coolant Temperature", "°C", "Engine", 1, 3, TEMPERATURE),
    0x06: Signal("stft", "Short-Term Fuel Trim (STFT)", "%", "Fuel", 1, .6, lambda b: trim(b[0])),
    0x07: Signal("ltft", "Long-Term Fuel Trim (LTFT)", "%", "Fuel", 1, 1, lambda b: trim(b[0])),
    0x08: Signal("stft_b2", "Short-Term Fuel Trim (STFT), Bank 2", "%", "Fuel", 1, 2, lambda b: trim(b[0])),
    0x09: Signal("ltft_b2", "Long-Term Fuel Trim (LTFT), Bank 2", "%", "Fuel", 1, 2, lambda b: trim(b[0])),
    0x0A: Signal("fuel_gauge", "Fuel Pressure (Gauge, PID 0A)", "kPa", "Fuel", 1, 1, lambda b: b[0]*3,
                 "Generic low-range gauge pressure. Verify what the vehicle reports."),
    0x0B: Signal("map", "Intake Manifold Absolute Pressure", "kPa", "Air", 1, .8, lambda b: b[0],
                 "Absolute pressure. Gauge boost requires a valid barometric reference."),
    0x0C: Signal("rpm", "Engine Speed", "rpm", "Engine", 2, .45, lambda b: unsigned(b)/4),
    0x0D: Signal("speed", "Vehicle Speed", "km/h", "Engine", 1, 1, lambda b: b[0]),
    0x0E: Signal("spark", "Ignition Timing Advance, Cylinder 1", "°", "Timing", 1, .8, lambda b: b[0]/2-64,
                 "Spark advance relative to TDC. This is not camshaft position or lobe lift."),
    0x0F: Signal("iat", "Intake Air Temperature", "°C", "Air", 1, 3, TEMPERATURE),
    0x10: Signal("maf", "Mass Air Flow", "g/s", "Air", 2, 1, lambda b: unsigned(b)/100),
    0x11: Signal("throttle", "Absolute Throttle Position", "%", "Air", 1, 1, PERCENT),
    0x13: Signal("o2_locations", "Oxygen Sensor Locations", "", "Air", 1, 15,
                 lambda b: ", ".join(f"B{i//4+1}S{i%4+1}" for i in range(8) if b[0] & 1 << i) or "None reported"),
    0x14: Signal("o2_narrow", "Oxygen Sensor 1 Voltage (Narrowband PID)", "V", "Air", 2, 3,
                 lambda b: b[0]/200, "Second byte is bank trim metadata; see raw response."),
    0x15: Signal("o2_downstream", "Oxygen Sensor B1S2 Voltage", "V", "Air", 2, 3,
                 lambda b: b[0]/200, "Downstream narrowband; do not substitute for upstream lambda."),
    0x1F: Signal("runtime", "Engine Run Time", "s", "Engine", 2, 4, unsigned),
    0x22: Signal("rail_relative", "Rail Pressure Relative to Manifold Vacuum", "kPa", "Fuel", 2, 2,
                 lambda b: unsigned(b)*.079, "PID 22 is distinct from direct-injection gauge or absolute rail readings."),
    0x23: Signal("rail_gauge", "Fuel Rail Gauge Pressure (Direct Injection)", "MPa", "Fuel", 2, .65,
                 lambda b: unsigned(b)*.01, "PID 23: actual reported rail pressure, not a target or injector flow test."),
    0x24: Signal("lambda_v", "Wideband Sensor 1 Lambda (Voltage PID)", "λ", "Air", 4, 1,
                 None, "Sensor-side ratio that uses the ECU's PID 4F scale when configured."),
    0x2C: Signal("egr_cmd", "Commanded EGR", "%", "Air", 1, 4, PERCENT),
    0x2D: Signal("egr_error", "EGR Error", "%", "Air", 1, 4, lambda b: trim(b[0])),
    0x2E: Signal("purge", "Commanded EVAP Purge", "%", "Air", 1, 3, PERCENT),
    0x2F: Signal("fuel_level", "Fuel Tank Level Input", "%", "Fuel", 1, 6, PERCENT),
    0x33: Signal("barometer", "Absolute Barometric Pressure", "kPa", "Air", 1, 8, lambda b: b[0]),
    0x34: Signal("lambda_i", "Wideband Sensor 1 Lambda (Current PID)", "λ", "Air", 4, 1,
                 None, "Sensor-side ratio that uses the ECU's PID 4F scale when configured."),
    0x42: Signal("volts", "Control Module Voltage", "V", "Engine", 2, 3, lambda b: unsigned(b)/1000),
    0x43: Signal("load_abs", "Absolute Load Value", "%", "Engine", 2, 3, lambda b: unsigned(b)*100/255),
    0x44: Signal("lambda_cmd", "Commanded Lambda", "λ", "Fuel", 2, 1, lambda b: unsigned(b)/32768,
                 "Commanded ratio. Compare contemporaneous sensor-side lambda in the correct operating mode."),
    0x45: Signal("throttle_rel", "Relative Throttle Position", "%", "Air", 1, 2, PERCENT),
    0x46: Signal("ambient", "Ambient Air Temperature", "°C", "Air", 1, 8, TEMPERATURE),
    0x47: Signal("throttle_b", "Absolute Throttle Position B", "%", "Air", 1, 3, PERCENT),
    0x49: Signal("pedal_d", "Accelerator Pedal Position D", "%", "Air", 1, 2, PERCENT),
    0x4A: Signal("pedal_e", "Accelerator Pedal Position E", "%", "Air", 1, 3, PERCENT),
    0x4C: Signal("throttle_cmd", "Commanded Throttle Actuator", "%", "Air", 1, 2, PERCENT),
    0x52: Signal("ethanol", "Ethanol Fuel Percentage", "%", "Fuel", 1, 8, PERCENT),
    0x55: Signal("stft_secondary", "Secondary O₂ Short-Term Trim, Bank 1", "%", "Fuel", 2, 3,
                 lambda b: trim(b[0]), "Secondary feedback trim; distinct from primary STFT."),
    0x56: Signal("ltft_secondary", "Secondary O₂ Long-Term Trim, Bank 1", "%", "Fuel", 2, 3,
                 lambda b: trim(b[0]), "Secondary feedback trim; distinct from primary LTFT."),
    0x59: Signal("rail_abs", "Fuel Rail Absolute Pressure", "MPa", "Fuel", 2, .65,
                 lambda b: unsigned(b)*.01, "PID 59 is absolute; do not substitute it for target or low-side pressure."),
    0x5A: Signal("pedal_rel", "Relative Accelerator Pedal Position", "%", "Air", 1, 3, PERCENT),
    0x5B: Signal("traction_soc", "Hybrid/EV Battery Pack Remaining Charge", "%", "Engine", 1, 3, PERCENT,
                 "Generic SAE value if advertised; not a battery health or cell balance test."),
    0x5C: Signal("oil_temp", "Engine Oil Temperature", "°C", "Engine", 1, 4, TEMPERATURE),
    0x5D: Signal("inj_timing", "Fuel Injection Timing", "°", "Timing", 2, 2, lambda b: unsigned(b)/128-210,
                 "Injection timing if advertised; not injection duration or delivery."),
    0x5E: Signal("fuel_rate", "Engine Fuel Rate", "L/h", "Fuel", 2, 3, lambda b: unsigned(b)*.05),
}

# Grouped standard PIDs: length, cadence, and fields indexed by their support bit.
GROUPED = {
    0x66: (5, 1, [
        ("maf_a", "Mass Air Flow A", "g/s", "Air", lambda b: unsigned(b[1:3])/32),
        ("maf_b", "Mass Air Flow B", "g/s", "Air", lambda b: unsigned(b[3:5])/32),
    ]),
    0x67: (3, 3, [
        ("coolant_1", "Engine Coolant Temperature 1", "°C", "Engine", lambda b: b[1]-40),
        ("coolant_2", "Engine Coolant Temperature 2", "°C", "Engine", lambda b: b[2]-40),
    ]),
    0x68: (7, 3, [
        (f"iat_{i+1}", f"Intake Air Temperature B{i//3+1}S{i%3+1}", "°C", "Air",
         lambda b, i=i: b[i+1]-40) for i in range(6)
    ]),
    0x6C: (5, 1, [
        ("throttle_a_cmd", "Throttle A Commanded Position", "%", "Air", lambda b: PERCENT(b[1:2])),
        ("throttle_a_pos", "Throttle A Relative Position", "%", "Air", lambda b: PERCENT(b[2:3])),
        ("throttle_b_cmd", "Throttle B Commanded Position", "%", "Air", lambda b: PERCENT(b[3:4])),
        ("throttle_b_pos", "Throttle B Relative Position", "%", "Air", lambda b: PERCENT(b[4:5])),
    ]),
    0x6D: (11, .8, [
        ("rail_a_cmd", "Commanded Rail Pressure A (PID 6D)", "MPa", "Fuel", lambda b: unsigned(b[1:3])*.01),
        ("rail_a_actual", "Reported Rail Pressure A (PID 6D)", "MPa", "Fuel", lambda b: unsigned(b[3:5])*.01),
        ("rail_a_temp", "Rail Fuel Temperature A (PID 6D)", "°C", "Fuel", lambda b: b[5]-40),
        ("rail_b_cmd", "Commanded Rail Pressure B (PID 6D)", "MPa", "Fuel", lambda b: unsigned(b[6:8])*.01),
        ("rail_b_actual", "Reported Rail Pressure B (PID 6D)", "MPa", "Fuel", lambda b: unsigned(b[8:10])*.01),
        ("rail_b_temp", "Rail Fuel Temperature B (PID 6D)", "°C", "Fuel", lambda b: b[10]-40),
    ]),
}
# Reply bytes (including the support byte) each grouped field needs, by field order.
GROUP_NEEDS = {0x66: (3, 5), 0x67: (2, 3), 0x68: (2, 3, 4, 5, 6, 7), 0x6C: (2, 3, 4, 5),
               0x6D: (3, 5, 6, 8, 10, 11)}
GROUP_SIGNALS = {pid: tuple(Signal(key, name, unit, group, size, interval, decoder,
                                  "Available only when this subfield's support bit is set.")
                            for key, name, unit, group, decoder in fields)
                 for pid, (size, interval, fields) in GROUPED.items()}
SENSOR_SIGNALS = {
    0x24: Signal("wideband_v", "Wideband Sensor 1 Output Voltage", "V", "Air", 4, 1, None),
    0x34: Signal("wideband_i", "Wideband Sensor 1 Pump Current", "mA", "Air", 4, 1, None),
}
PID_INTERVALS = {pid: signal.interval for pid, signal in LIVE.items()} | {
    pid: fields[0].interval for pid, fields in GROUP_SIGNALS.items()
}
CORE = {0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0B, 0x0C, 0x0D, 0x0E, 0x10, 0x11,
        0x1F, 0x23, 0x24, 0x34, 0x42, 0x44, 0x59, 0x5B, 0x66, 0x67, 0x6D}
PRIMARY_ECU = "7E8"
CAN_ENGINE = {7: "18DAF110", 6: PRIMARY_ECU}
BASES = range(0x00, 0x100, 0x20)
INFO = {0x02: "VIN", 0x04: "Calibration IDs", 0x06: "Calibration Verification Numbers", 0x0A: "ECU name"}

PID_SIGNALS = {pid: (signal,) for pid, signal in LIVE.items()} | GROUP_SIGNALS
for pid, signal in SENSOR_SIGNALS.items():
    PID_SIGNALS[pid] += (signal,)
SIGNAL_PIDS = {signal.key: pid for pid, fields in PID_SIGNALS.items() for signal in fields}
SIGNALS = {signal.key: signal for fields in PID_SIGNALS.values() for signal in fields}


def signal_values(pid, body, scale):
    if pid in GROUP_SIGNALS:
        fields = GROUP_SIGNALS[pid]
        # Some ECUs (some vehicles on PID 68) return fewer sensor bytes than the
        # full J1979 layout. Fields are positional, so decode only those whose bytes
        # actually arrived and whose support bit is set; never read past the reply.
        if not 2 <= len(body) <= fields[0].size:
            raise ValueError("Unexpected grouped PID data length")
        values = []
        for bit, field in enumerate(fields):
            if body[0] & 1 << bit and len(body) >= GROUP_NEEDS[pid][bit]:
                values.append((field.key, field.decode(body)))
        if not values:
            raise ValueError("Grouped PID reply carried no supported field")
        return values
    signal = LIVE.get(pid)
    if signal is None or len(body) not in ({1, 2} if pid in (6, 7, 8, 9) else {signal.size}):
        raise ValueError("Unexpected PID data length")
    if pid not in (0x0B, 0x24, 0x34, 0x44):
        return [(signal.key, signal.decode(body))]
    if scale is None:
        raise ValueError("ECU advertised PID 4F but its scale configuration could not be read")
    if pid == 0x0B:
        return [(signal.key, body[0]*scale[3]*10/255 if scale[3] else body[0])]
    a, b = unsigned(body[:2]), unsigned(body[2:])
    values = [(signal.key, a*scale[0]/65535 if scale[0] else a/32768)]
    if pid == 0x24:
        values.append(("wideband_v", b*scale[1]/65535 if scale[1] else b/8192))
    elif pid == 0x34:
        values.append(("wideband_i", (b-32768)*scale[2]/32768 if scale[2] else b/256-128))
    return values


def supported(base, data):
    if len(data) != 4:
        raise ValueError("Expected a four-byte support bitmap")
    mask = unsigned(data)
    return [base + i for i in range(1, 33) if base+i <= 0xFF and mask & (1 << (32-i))]


def dtc(data):
    if len(data) != 2:
        raise ValueError("Expected two trouble-code bytes")
    return "PCBU"[data[0] >> 6] + f"{(data[0] >> 4) & 3}{data[0] & 15:X}{data[1]:02X}"


def trouble_codes(data):
    if not data or len(data) != 1 + data[0]*2:
        raise ValueError("CAN DTC count does not match the payload length")
    return [dtc(data[i:i+2]) for i in range(1, len(data), 2) if data[i:i+2] != b"\x00\x00"]


CONTINUOUS = ("Misfire", "Fuel system", "Comprehensive components")
SPARK = ("Catalyst", "Heated catalyst", "EVAP", "Secondary air", "A/C refrigerant",
         "Oxygen sensor", "Oxygen sensor heater", "EGR and/or VVT")
COMPRESSION = ("NMHC catalyst", "NOx/SCR", None, "Boost pressure", None,
               "Exhaust gas sensor", "Particulate filter", "EGR and/or VVT")


def readiness(data, this_cycle=False):
    if len(data) != 4:
        raise ValueError("Malformed monitor status payload")
    a, b, c, d = data
    compression = bool(b & 8)
    result = {"ignition": "Compression" if compression else "Spark", "monitors": {}}
    if not this_cycle:
        result |= {"mil": bool(a & 128), "dtc_count": a & 127}
    for names, enabled, incomplete in ((CONTINUOUS, b & 7, b >> 4),
                                       (COMPRESSION if compression else SPARK, c, d)):
        for bit, name in enumerate(names):
            if name and (enabled & 1 << bit or this_cycle):
                complete = not bool(incomplete & 1 << bit)
                result["monitors"][name] = ({"enabled": bool(enabled & 1 << bit), "complete": complete}
                                            if this_cycle else "Complete" if complete else "Incomplete")
    return result


def information(pid, data):
    if not data or not data[0]:
        raise ValueError("Missing vehicle information item count")
    count, content = data[0], data[1:]
    widths = {0x02: 17, 0x04: 16, 0x06: 4, 0x0A: 20}
    width = widths[pid]
    if len(content) != count * width or (pid == 2 and count != 1):
        raise ValueError("Unexpected vehicle information length")
    if pid == 2 and not re.fullmatch(rb"[A-HJ-NPR-Z0-9]{17}", content):
        raise ValueError("Invalid VIN characters")
    if pid == 6:
        return [content[i:i+width].hex().upper() for i in range(0, len(content), width)]
    return [content[i:i+width].decode("ascii").strip("\x00\xff ")
            for i in range(0, len(content), width)]


def monitor_result(mid, data):
    """Decode the standard misfire count variant; retain every original word."""
    if len(data) != 9 or data[0] != mid:
        raise ValueError("Unexpected Mode 06 record")
    _, tid, scale, *values = data
    value, lower, upper = (unsigned(bytes(values[i:i+2])) for i in (0, 2, 4))
    result = {"mid": f"{mid:02X}", "tid": f"{tid:02X}", "scaling_id": f"{scale:02X}",
              "value_raw": value, "min_raw": lower, "max_raw": upper}
    if 0xA1 <= mid <= 0xAD and tid in (0x0B, 0x0C) and scale == 0x24:
        window = "weighted average over the last ten cycles" if tid == 0x0B else "last/current driving cycle"
        if mid == 0xA1:
            result |= {"cylinder": "all", "description": f"All cylinders (MID A1) misfires · {window}"}
        else:
            result |= {"cylinder": mid-0xA1, "description": f"Cylinder {mid-0xA1} misfires · {window}"}
        # 0xFFFF as a limit is a placeholder meaning no threshold was reported.
        result["limit_placeholder"] = upper == 0xFFFF
        if not (value or lower or upper):
            result["status"] = "No valid result reported"
        elif lower > upper:
            result["status"] = "Invalid ECU limits"
        else:
            result |= {"unit": "count", "value": value, "min": lower, "max": upper,
                       "status": ("No limit reported (placeholder 65535)" if upper == 0xFFFF else
                                  "Within ECU limits" if lower <= value <= upper else "Outside ECU limits")}
    return result


def can_payloads(raw, command):
    """Reassemble header-on, DLC-off ELM CAN output per responder.

    Never decode unheadered replies or incomplete/invalid ISO-TP messages.
    Adapter-level text and malformed rows are retained in the exchange record.
    """
    messages, pending, issues = [], {}, []
    clean = raw.decode("ascii", errors="replace").replace(">", "")
    for row in re.split(r"[\n\r]+", clean):
        line = row.strip().upper()
        if not line or line.replace(" ", "") == command:
            continue
        if line.startswith("SEARCHING..."):
            line = line.removeprefix("SEARCHING...").strip()
            if not line:
                continue
        compact = "".join(line.split())
        match = re.fullmatch(r"(7E[8-F]|18DAF1[0-9A-F]{2})((?:[0-9A-F]{2}){2,8})", compact)
        if not match:
            issues.append(line)
            continue
        ecu, content = match.groups()
        data = bytes.fromhex(content)
        kind, detail = data[0] >> 4, data[0] & 15
        if kind in (0, 1) and pending.pop(ecu, None) is not None:
            issues.append(f"{ecu}: interrupted ISO-TP response")
        if kind == 0 and 0 < detail <= len(data)-1:
            messages.append((ecu, data[1:1+detail]))
        elif kind == 1 and len(data) == 8:
            size = (detail << 8) | data[1]
            if 8 <= size <= 4095:
                pending[ecu] = (size, 1, data[2:])
            else:
                issues.append(f"{ecu}: invalid ISO-TP first frame length")
        elif kind == 2 and ecu in pending:
            size, seq, buffer = pending.pop(ecu)
            if seq != detail or len(data) < min(7, size-len(buffer))+1:
                issues.append(f"{ecu}: invalid ISO-TP sequence or length")
                continue
            buffer += data[1:]
            if len(buffer) >= size:
                messages.append((ecu, buffer[:size]))
            else:
                pending[ecu] = (size, (seq+1) & 15, buffer)
        else:
            issues.append(f"{ecu}: unexpected ISO-TP frame")
    issues.extend(f"{ecu}: incomplete ISO-TP response" for ecu in pending)
    return messages, issues
