"""Test-only fake ELM327 + engine ECU. Lives under tests/ and is never shipped in the release.

It answers standard OBD-II reads with fixed, plausible warm-idle values so the acquisition,
storage, exercise and review code paths can be exercised without hardware.
"""

import math
import time

from openobd.elm import Reply
from openobd.protocol import BASES, LIVE


# Fixture VIN: position 10 "H" = model year 2017, clearly not a real car.
FIXTURE_VIN = b"FAKEECUTS00000001"


def buffer(number, width=1):
    return min((1 << (width*8))-1, max(0, round(number))).to_bytes(width, "big")


def support_payload(advertised, base):
    return sum(1 << (32-(pid-base)) for pid in advertised if base < pid <= base+32).to_bytes(4, "big")


def frames(payload, ecu="7E8"):
    if len(payload) <= 7:
        packets = [bytes([len(payload)]) + payload]
    else:
        packets = [(0x1000 | len(payload)).to_bytes(2, "big") + payload[:6]]
        packets += [bytes([0x20 | index & 15]) + payload[offset:offset+7]
                    for index, offset in enumerate(range(6, len(payload), 7), 1)]
    return "\r".join(f"{ecu} {packet.ljust(8, bytes(1)).hex(' ').upper()}" for packet in packets).encode("ascii")


class FakeECU:
    """Link-compatible fake: implements exchange(command, timeout) and close()."""

    def __init__(self):
        self.started = time.monotonic()
        self.off = False
        self.protocol = 6

    def values(self):
        elapsed = time.monotonic()-self.started
        rpm = 0 if self.off else 785 + 20*math.sin(elapsed*2)
        return elapsed, rpm, 84 + math.sin(elapsed/25)

    def parameters(self):
        elapsed, rpm, temp = self.values()
        stft = -1.7 + 3.2*math.sin(elapsed*2)
        return {
            0x03: bytes([2, 0]), 0x04: buffer(24*255/100), 0x05: buffer(temp+40),
            0x06: buffer(128+stft*1.28), 0x07: buffer(139), 0x0B: buffer(31), 0x0C: buffer(rpm*4, 2),
            0x0D: b"\0", 0x0E: buffer(146 + 5*math.sin(elapsed)), 0x0F: buffer(68),
            0x10: buffer(300+32*math.sin(elapsed*3), 2), 0x11: buffer(35),
            0x1F: buffer(elapsed, 2), 0x23: buffer(520, 2), 0x2E: buffer(33), 0x33: buffer(100),
            0x34: buffer(32768, 2) + b"\x80\x00", 0x42: buffer(14007 if rpm else 12450, 2),
            0x44: b"\x80\x00", 0x45: b"\x05", 0x5C: buffer(temp+43), 0x5E: buffer(26, 2),
            0x15: buffer((.65 + .04*math.sin(elapsed/3))*200) + b"\xFF",
        }

    def exchange(self, command, timeout):
        sent = time.time()
        time.sleep(.02)
        if command.startswith("AT"):
            if command in ("ATTP6", "ATTP7"):
                self.protocol = int(command[-1])
            answer = b"ELM327 v1.5 TEST" if command == "ATZ" else b"OK"
        elif self.off or self.protocol != 6:
            answer = b"NO DATA"
        else:
            mode, *parameters = bytes.fromhex(command)
            payload = self.response(mode, parameters[0] if parameters else None)
            answer = frames(bytes([mode + 0x40]) + payload) if payload is not None else b"NO DATA"
        received = time.time()
        return Reply(command, sent, received, (received-sent)*1000, answer+b"\r\r>")

    def response(self, mode, pid):
        pids = self.parameters()
        if mode in (1, 2):
            prefix = bytes([pid]) + (b"\0" if mode == 2 else b"")
            if pid in BASES:
                advertised = set(pids) | {1, 0x20, 0x40}
                return prefix + support_payload(advertised if mode == 1 else {2, 4, 5, 6, 7, 0x0C, 0x0D}, pid)
            if (mode, pid) == (1, 1):
                return prefix + bytes([2, 7, 0xED, 0x04])
            if (mode, pid) == (2, 2):
                return prefix + b"\x03\x02"
            if mode == 2:
                pids = {4: b"\x4E", 5: b"\x79", 6: b"\x96", 7: b"\x8B", 0x0C: b"\x0B\x5C", 0x0D: b"\x00"}
            val = pids.get(pid)
            return prefix + val if val is not None and len(val) == LIVE[pid].size else None
        if mode == 3:
            return b"\x02\x03\x00\x03\x02"
        if mode == 7:
            return b"\x01\x03\x02"
        if mode == 0x0A:
            return b"\x00"
        if mode == 6:
            if pid in BASES:
                return bytes([pid]) + support_payload({0x20, 0x40, 0x60, 0x80, 0xA0, 0xA2, 0xA3, 0xA4, 0xA5}, pid)
            if 0xA2 <= pid <= 0xA5:
                count = 12 if pid == 0xA3 else 0
                return (bytes([pid]) + b"\x0B\x24" + buffer(count//10, 2) + b"\x00\x00\xFF\xFF" +
                        bytes([pid]) + b"\x0C\x24" + buffer(count, 2) + b"\x00\x00\xFF\xFF")
        if mode == 9:
            result = {
                0x00: support_payload({0x02, 0x04, 0x06, 0x0A}, 0),
                0x02: b"\x01" + FIXTURE_VIN,
                0x04: b"\x01" + b"TEST-CAL-001".ljust(16, b"\0"),
                0x06: b"\x01\xDE\xAD\xBE\xEF",
                0x0A: b"\x01" + b"TEST:ENGINE".ljust(20, b"\0"),
            }.get(pid)
            if result is not None:
                return bytes([pid]) + result
        return None

    def close(self):
        pass
