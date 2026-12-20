"""Prompt-synchronized ELM327 I/O. The public acquisition API only reads."""

from dataclasses import dataclass
import errno
import fcntl
import os
import re
import select
import socket
import stat
import termios
import time

from .protocol import BASES, INFO, PID_INTERVALS


# Keep protocol memory off for this session. Headers preserve ECU identity;
# CAF1 inserts request PCI and CFC1 handles multi-frame response flow control.
SETUP = ("ATZ", "ATM0", "ATE0", "ATL0", "ATS1", "ATH1", "ATD0", "ATCAF1", "ATCFC1", "ATAT1",
         "ATST64")
REQUIRED_SETUP = {"ATZ", "ATM0", "ATH1", "ATD0", "ATCAF1", "ATCFC1"}
BAUDS = (9600, 19200, 38400, 57600, 115200)
DEVICE = r"/dev/(?:ttyUSB[0-9]+|ttyACM[0-9]+|rfcomm[0-9]+|serial/by-id/[^/\x00]+)"
MAX_REPLY = 128 * 1024


class LinkError(RuntimeError):
    pass


@dataclass(frozen=True)
class Reply:
    command: str
    sent: float
    received: float
    duration_ms: float
    raw: bytes
    fault: str | None = None


ADAPTER_SETTINGS = {"ATAT1", "ATAT2"}   # ELM327 adaptive timing only; nothing that reaches the vehicle


def read_request(mode, pid=None, count=None):
    """Render an allowlisted diagnostic read. No raw request entry point.

    `count` is the ELM327 response-count digit (e.g. 010B1): the adapter returns as soon as that many
    responses arrive instead of waiting out its timeout. It is only allowed on Mode 01.
    """
    if count is not None and not (mode == 0x01 and type(count) is int and 1 <= count <= 9):
        raise ValueError("Unsupported diagnostic read")
    if mode in (0x03, 0x07, 0x0A) and pid is None:
        return f"{mode:02X}"
    if mode == 0x01 and pid in {*PID_INTERVALS, *BASES, 0x01, 0x41, 0x4F}:
        return f"01{pid:02X}" + (f"{count:X}" if count else "")
    if mode == 0x02 and pid in {*PID_INTERVALS, *BASES, 2}:
        return f"02{pid:02X}00"
    if mode == 0x06 and isinstance(pid, int) and 0 <= pid <= 0xFF:
        return f"06{pid:02X}"
    if mode == 0x09 and pid in {*BASES, *INFO}:
        return f"09{pid:02X}"
    raise ValueError("Unsupported diagnostic read")


def tty_port(path, baud, *, check_device=True):
    if baud not in BAUDS:
        raise ValueError("Unsupported adapter baud rate")
    if check_device and not re.fullmatch(DEVICE, path):
        raise ValueError("Select a serial or RFCOMM device under /dev")
    target = os.path.realpath(path)
    if check_device and not re.fullmatch(DEVICE, target):
        raise ValueError("The serial alias does not point to a supported adapter device")
    fd = os.open(target, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        if not stat.S_ISCHR(os.fstat(fd).st_mode):
            raise ValueError("The selected path is not a serial character device")
        if not os.isatty(fd):
            raise ValueError("The selected character device is not a TTY")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.ioctl(fd, termios.TIOCEXCL)
        attrs = termios.tcgetattr(fd)
        speed = getattr(termios, f"B{baud}")
        attrs[:6] = [0, 0, termios.CS8 | termios.CLOCAL | termios.CREAD, 0, speed, speed]
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSAFLUSH, attrs)
    except (ValueError, OSError, termios.error):
        os.close(fd)
        raise
    return fd


def bluetooth_port(address, channel):
    if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", address) or not 1 <= channel <= 30:
        raise ValueError("Enter a paired Bluetooth Classic address and an RFCOMM channel from 1 to 30")
    try:
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    except (AttributeError, OSError) as error:
        raise LinkError("Linux Bluetooth Classic RFCOMM is unavailable on this system") from error
    with sock:
        sock.settimeout(6)
        try:
            sock.connect((address, channel))
        except OSError as error:
            if getattr(error, "errno", None) == errno.ECONNREFUSED:
                raise LinkError("The adapter refused its serial connection. Close any other OBD app and try again.") from error
            raise LinkError(f"Couldn't open the adapter’s Bluetooth serial connection: {error.strerror or error}. "
                            "Check its power, pairing and distance from the laptop.") from error
        sock.setblocking(False)
        return sock.detach()


class PromptLink:
    def __init__(self, fd):
        self.fd = fd

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _write(self, value, deadline):
        while value:
            if not select.select([], [self.fd], [], max(0, deadline-time.monotonic()))[1]:
                raise TimeoutError("Adapter did not accept the command")
            try:
                value = value[os.write(self.fd, value):]
            except BlockingIOError:
                continue

    def exchange(self, command, timeout):
        sent, start = time.time(), time.monotonic()
        deadline = start + timeout
        response = bytearray()
        fault = None
        try:
            self._write((command + "\r").encode("ascii"), deadline)
            while len(response) < MAX_REPLY:
                if not select.select([self.fd], [], [], max(0, deadline-time.monotonic()))[0]:
                    raise TimeoutError("No ELM327 prompt before deadline; link needs to be reopened")
                try:
                    chunk = os.read(self.fd, 4096)
                except BlockingIOError:
                    continue
                if not chunk:
                    raise LinkError("Adapter closed the connection")
                response.extend(chunk)
                if b">" in chunk:
                    if response.partition(b">")[2].strip():
                        fault = "Unexpected data after adapter prompt; link needs to be reopened"
                    break
            else:
                fault = "Adapter reply exceeded the capture limit"
        except (LinkError, OSError) as error:
            fault = str(error)
            if getattr(error, "errno", None) in (errno.EIO, errno.ENODEV):
                fault = "Adapter was removed or lost power"
        return Reply(command, sent, time.time(), (time.monotonic()-start)*1000, bytes(response), fault)


class ELM327:
    def __init__(self, link):
        self.link = link

    def initialize(self, record, stopped):
        for step in SETUP:
            if stopped():
                return
            if not self.setup(step, record) and step in REQUIRED_SETUP:
                raise LinkError(f"Adapter did not acknowledge {step}")

    def setup(self, step, record):
        reply = self.link.exchange(step, 4 if step == "ATZ" else 2.5)
        rows = {row.strip().upper() for row in re.split(rb"\r|\n|>", reply.raw)}
        acknowledged = reply.fault is None and (b"OK" in rows or (
            step == "ATZ" and any(row.removeprefix(b"OK").strip().startswith((b"ELM327", b"STN", b"OBDLINK")) for row in rows)
        ))
        problem = None if acknowledged else (reply.fault or f"Adapter did not acknowledge {step}")
        record(reply, "adapter_ready" if acknowledged else "adapter_error", problem, [])
        if reply.fault:
            raise LinkError(reply.fault)
        return acknowledged

    def configure_can(self, protocol, record, stopped):
        if protocol not in (6, 7):
            raise ValueError("Unsupported CAN format")
        # Try Protocol is temporary with M0. Set Protocol writes to EEPROM.
        if stopped() or not self.setup(f"ATTP{protocol}", record) or stopped():
            return False
        if protocol == 6:
            return self.setup("ATSH7DF", record)
        if self.setup("ATSH18DB33F1", record):
            return True
        # Older ELM versions accept the priority byte as a separate setting.
        return not stopped() and self.setup("ATCP18", record) and not stopped() and self.setup("ATSHDB33F1", record)

    def read(self, mode, pid=None, count=None):
        return self.link.exchange(read_request(mode, pid, count), 2.5)

    def close(self):
        self.link.close()
