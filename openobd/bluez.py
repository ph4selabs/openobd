"""Operator-directed Bluetooth discovery, pairing and Classic SPP setup on Linux."""

import ctypes
import logging
import re
import subprocess
import sys
import threading
import time

try:
    import dbus
    import dbus.service
    from dbus.mainloop.glib import DBusGMainLoop, threads_init
except ImportError:
    dbus = None
else:
    threads_init()


SERVICE = "org.bluez"
ADAPTER = "org.bluez.Adapter1"
DEVICE = "org.bluez.Device1"
SPP = "00001101-0000-1000-8000-00805f9b34fb"
OBD_NAME = re.compile(r"obd|elm\s*327|vgate|v[- ]?link|i-?car|viecar|carista|bafx|veepeak", re.I)
INNOVA_NAME = re.compile(r"innova|^scantool(?:0x)?0?42e$", re.I)


class BluetoothError(RuntimeError):
    pass


DBusError = dbus.DBusException if dbus else BluetoothError


def bus_connect(mainloop=None):
    if dbus is None:
        raise BluetoothError("Bluetooth discovery needs the system Python D-Bus binding. USB capture is available separately.")
    return dbus.SystemBus(private=True, mainloop=mainloop)


def interface(bus, path, name):
    return dbus.Interface(bus.get_object(SERVICE, path, introspect=False), name)


def objects(bus):
    return interface(bus, "/", "org.freedesktop.DBus.ObjectManager").GetManagedObjects(timeout=3)


def local_addresses():
    try:
        bus = bus_connect()
        try:
            return {str(interfaces[ADAPTER]["Address"]).upper() for interfaces in objects(bus).values()
                    if ADAPTER in interfaces and "Address" in interfaces[ADAPTER]}
        finally:
            bus.close()
    except (DBusError, BluetoothError, OSError):
        return set()


def find_adapters(nodes, radio):
    devices = {}
    local = str(nodes[radio].get(ADAPTER, {}).get("Address", "")).upper()
    for path, interfaces in nodes.items():
        props = interfaces.get(DEVICE)
        if not props or str(props.get("Adapter")) != radio:
            continue
        address = str(props.get("Address", "")).upper()
        label = str(props.get("Name") or props.get("Alias") or "").strip()
        paired = bool(props.get("Paired"))
        if not address or address == local or not label or label.replace("-", ":").upper() == address:
            continue
        if not paired and "RSSI" not in props:
            continue
        spp = SPP in [str(uuid).lower() for uuid in props.get("UUIDs", [])]
        classic = "org.bluez.Bearer.BREDR1" in interfaces or "Class" in props or spp
        low_energy = str(props.get("AddressType")) == "random" or (
            "org.bluez.Bearer.LE1" in interfaces and not classic)
        innova = bool(INNOVA_NAME.search(label))
        preferred = spp or innova or bool(OBD_NAME.search(label))
        if innova:
            reason = "Innova scanner · not an ELM327; this app supports ELM327 adapters only"
        elif low_energy:
            reason = "Bluetooth LE · this adapter has no verified ELM data transport"
        elif bool(props.get("Blocked")):
            reason = "Blocked by the Linux Bluetooth settings"
        else:
            reason = "Paired · Classic serial" if paired and spp else "Classic serial will be checked"
        devices[str(path)] = {
            "id": str(path), "name": label, "address": address, "radio_address": local,
            "paired": paired, "preferred": preferred,
            "connectable": not (innova or low_energy or props.get("Blocked")) and (classic or preferred),
            "description": reason,
        }
    return devices


if dbus is not None:
    class Rejected(dbus.DBusException):
        _dbus_error_name = "org.bluez.Error.Rejected"


    class PairAgent(dbus.service.Object):
        PATH = "/org/openobd/PairAgent"

        def __init__(self, bus, device, publish):
            super().__init__(bus, self.PATH)
            self.device = device
            self.publish = publish
            self.pending = None

        def request(self, device, kind, digits, accept, reject):
            if str(device) != self.device or self.pending:
                reject(Rejected("Only the selected adapter can request pairing"))
                return
            self.pending = (kind, accept, reject)
            self.publish(prompt={"kind": kind, "digits": digits})

        def answer(self, value):
            if self.pending is None:
                return
            kind, accept, reject = self.pending
            self.pending = None
            self.publish(prompt=None)
            if value is None:
                reject(Rejected("Pairing canceled"))
            elif kind == "pin":
                accept(value)
            elif kind == "passkey":
                accept(dbus.UInt32(int(value)))
            else:
                accept()

        @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="s",
                             async_callbacks=("accept", "reject"))
        def RequestPinCode(self, device, accept, reject):
            self.request(device, "pin", None, accept, reject)

        @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="u",
                             async_callbacks=("accept", "reject"))
        def RequestPasskey(self, device, accept, reject):
            self.request(device, "passkey", None, accept, reject)

        @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="",
                             async_callbacks=("accept", "reject"))
        def RequestConfirmation(self, device, passkey, accept, reject):
            self.request(device, "confirm", f"{int(passkey):06d}", accept, reject)

        @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="")
        def RequestAuthorization(self, device):
            raise Rejected("Incoming pairing requests are disabled")

        @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
        def AuthorizeService(self, device, uuid):
            raise Rejected("Incoming Bluetooth service requests are disabled")

        @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
        def DisplayPinCode(self, device, pincode):
            if str(device) == self.device:
                self.publish(prompt={"kind": "display", "digits": str(pincode)})

        @dbus.service.method("org.bluez.Agent1", in_signature="ouq", out_signature="")
        def DisplayPasskey(self, device, passkey, entered):
            if str(device) == self.device:
                self.publish(prompt={"kind": "display", "digits": f"{int(passkey):06d}"})

        @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
        def Cancel(self):
            self.answer(None)
            self.publish(prompt=None)

        @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
        def Release(self):
            self.Cancel()


class Bluetooth:
    def __init__(self):
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.devices = {}
        self.answer = None
        self.data = {"phase": "idle", "message": "Plug in the ELM327, then find it here.",
                     "prompt": None, "session": None, "name": None}

    def update(self, **values):
        with self.lock:
            self.data.update(values)

    def state(self):
        with self.lock:
            ordered = sorted(self.devices.values(), key=lambda row: (
                not row["preferred"], not row["connectable"], not row["paired"], row["name"].casefold()))
            return {**self.data, "devices": ordered[:60]}

    def busy(self):
        return bool(self.thread and self.thread.is_alive())

    def launch(self, phase, message, work, *args):
        with self.lock:
            if self.busy():
                raise ValueError("Wait for Bluetooth setup or cancel it first")
            self.stop.clear()
            self.answer = None
            if phase == "scanning":
                self.devices = {}
            self.update(phase=phase, message=message, prompt=None, session=None, name=None)
            self.thread = threading.Thread(target=self.run, args=(work, *args), name="bluetooth-setup", daemon=True)
            self.thread.start()

    def run(self, work, *args):
        try:
            work(*args)
        except (BluetoothError, DBusError, OSError, ValueError, subprocess.SubprocessError) as error:
            if self.stop.is_set():
                self.update(phase="idle", message="Bluetooth setup stopped.", prompt=None)
            else:
                self.update(phase="error", message=self.describe_error(error), prompt=None)
        except Exception:
            logging.exception("Bluetooth setup failed")
            self.update(phase="error", message="Bluetooth setup failed. Check the workstation log.", prompt=None)

    @staticmethod
    def describe_error(error):
        if isinstance(error, subprocess.TimeoutExpired):
            return "The adapter did not finish the serial service check. Check its power and close other scan apps."
        if dbus and isinstance(error, dbus.DBusException):
            name = error.get_dbus_name() or ""
            if "Authentication" in name:
                return "Pairing was rejected or timed out. Check the adapter PIN and try again."
            if name.endswith(("ServiceUnknown", "NameHasNoOwner")):
                return "Linux Bluetooth is not running. Start Bluetooth on the workstation before scanning."
            if name.endswith(("NotReady", "Blocked")):
                return "The Bluetooth radio is unavailable. Turn on Bluetooth in Linux and try again."
            if name.endswith(("ConnectionAttemptFailed", "NoReply")):
                return "Bluetooth could not reach the adapter. Keep it powered and close to the laptop."
            if name.endswith(("UnknownObject", "DoesNotExist")):
                return "The adapter is no longer in the Bluetooth list. Check its power and search again."
            return str(error.get_dbus_message() or name)
        return str(error)

    def scan(self):
        self.launch("scanning", "Looking for adapters nearby…", self.scan_worker)

    def scan_worker(self):
        bus = bus_connect()
        controller = None
        started = False
        try:
            nodes = objects(bus)
            radios = [str(path) for path, items in nodes.items() if items.get(ADAPTER, {}).get("Powered")]
            if not radios:
                raise BluetoothError("No powered Bluetooth radio. Check Bluetooth and airplane mode in Linux.")
            radio = min(radios)
            controller = interface(bus, radio, ADAPTER)
            controller.SetDiscoveryFilter(dbus.Dictionary({"Transport": dbus.String("auto")}, signature="sv"), timeout=3)
            controller.StartDiscovery(timeout=5)
            started = True
            deadline = time.monotonic() + 12
            seen = {}
            while not self.stop.is_set() and time.monotonic() < deadline:
                seen.update(find_adapters(objects(bus), radio))
                with self.lock:
                    self.devices = seen.copy()
                self.stop.wait(.65)
        finally:
            try:
                if started:
                    controller.StopDiscovery(timeout=3)
            except DBusError:
                pass
            bus.close()
        if not seen:
            message = "No named adapter found. Check the ELM327 power light, move closer, and try again."
        elif any(device["connectable"] and device["preferred"] for device in seen.values()):
            message = "Select your powered adapter to start a read-only capture."
        else:
            message = "No recognized Classic OBD adapter appeared. Check the device list and adapter power."
        self.update(phase="ready", message=message)

    def prepare(self, device_id, fields, start_capture):
        with self.lock:
            if not isinstance(device_id, str):
                raise ValueError("Choose a device from the adapter list")
            device = self.devices.get(device_id)
            if not device or not device["connectable"]:
                raise ValueError("Choose an available Classic OBD adapter from the list")
            self.launch("pairing", f"Checking pairing with {device['name']}…", self.prepare_worker,
                        device, fields, start_capture)

    def submit(self, value):
        with self.lock:
            prompt = self.data["prompt"]
            if not self.busy() or not prompt or self.answer is not None:
                raise ValueError("There is no Bluetooth pairing prompt")
            kind = prompt["kind"]
            if kind == "confirm" and value is True:
                self.answer = value
            elif kind == "pin" and isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9]{1,16}", value):
                self.answer = value
            elif kind == "passkey" and isinstance(value, str) and re.fullmatch(r"\d{1,6}", value, re.ASCII):
                self.answer = value
            else:
                raise ValueError("Enter the PIN or passkey supplied with the adapter")
            self.update(prompt=None)

    def cancel(self):
        with self.lock:
            self.stop.set()

    def prepare_worker(self, device, fields, start_capture):
        self.update(name=device["name"])
        bus = bus_connect(DBusGMainLoop() if dbus else None)
        try:
            properties = interface(bus, device["id"], "org.freedesktop.DBus.Properties")
            if not properties.Get(DEVICE, "Paired", timeout=4):
                self.pair(bus, device)
        finally:
            bus.close()
        if self.stop.is_set():
            self.update(phase="idle", message="Bluetooth setup stopped.", prompt=None)
            return
        self.update(phase="checking", message="Finding the adapter’s Bluetooth serial port…", prompt=None)
        checked = subprocess.run([sys.executable, "-m", "openobd.sdp", device["address"], device["radio_address"]],
                                 capture_output=True, text=True, timeout=10)
        if checked.returncode:
            raise BluetoothError(checked.stderr.strip()[:300] or "The adapter did not provide a Classic serial port.")
        channel = int(checked.stdout.strip())
        with self.lock:
            if self.stop.is_set():
                self.update(phase="idle", message="Bluetooth setup stopped.", prompt=None)
                return
            session = start_capture({**fields, "mode": "bluetooth", "address": device["address"], "channel": channel})
            self.update(phase="connected", message="Adapter found. Starting read-only OBD communication.", session=session)

    def pair(self, bus, device):
        # dbus-python dispatches incoming agent calls on the default GLib context.
        # Use the system GLib directly so pairing does not require PyGObject.
        iterate = ctypes.CDLL("libglib-2.0.so.0").g_main_context_iteration
        iterate.argtypes = (ctypes.c_void_p, ctypes.c_int)
        iterate.restype = ctypes.c_int
        agent = PairAgent(bus, device["id"], self.update)
        manager = interface(bus, "/org/bluez", "org.bluez.AgentManager1")
        peer = interface(bus, device["id"], DEVICE)
        replies = []

        def finished(error=None):
            replies.append(error)

        manager.RegisterAgent(dbus.ObjectPath(agent.PATH), dbus.String("KeyboardDisplay"), timeout=4)
        try:
            peer.Pair(reply_handler=finished, error_handler=finished, timeout=50)
            deadline = time.monotonic() + 52
            while not replies and not self.stop.is_set() and time.monotonic() < deadline:
                while iterate(None, 0) and not replies:
                    pass
                with self.lock:
                    value, self.answer = self.answer, None
                if value is not None:
                    agent.answer(value)
                if not replies:
                    self.stop.wait(.08)
            if self.stop.is_set() or not replies:
                agent.answer(None)
                try:
                    peer.CancelPairing(timeout=2)
                except DBusError:
                    pass
                if not self.stop.is_set():
                    raise BluetoothError("Pairing timed out. Check the adapter power and PIN, then try again.")
            elif replies[0] is not None:
                raise replies[0]
        finally:
            agent.Cancel()
            try:
                manager.UnregisterAgent(dbus.ObjectPath(agent.PATH), timeout=3)
            except DBusError:
                pass
            agent.remove_from_connection()

    def close(self):
        self.cancel()
        if self.thread:
            self.thread.join(timeout=15)
