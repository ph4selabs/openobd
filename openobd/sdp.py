"""Resolve the Classic Serial Port channel of an operator-selected adapter."""

import ctypes as c
import re
import sys


ADDRESS = r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}"
SERIAL_PORT = 0x1101
PROTOCOL_DESCRIPTOR_LIST = 0x0004
RFCOMM = 0x0003
SDP_ATTR_REQ_INDIVIDUAL = 1


class SDPList(c.Structure):
    pass


List = c.POINTER(SDPList)
SDPList._fields_ = [("next", List), ("data", c.c_void_p)]


class UUID(c.Structure):
    # uuid_t: a type byte and a 16-byte union with 32-bit alignment.
    _fields_ = [("type", c.c_uint8), ("value", c.c_uint32 * 4)]


def channel(address, radio):
    if not re.fullmatch(ADDRESS, address) or not re.fullmatch(ADDRESS, radio) or address.upper() == radio.upper():
        raise ValueError("Expected a remote Bluetooth device and a separate local radio")
    lib = c.CDLL("libbluetooth.so.3")
    bdaddr = c.c_uint8 * 6
    lib.sdp_connect.argtypes = (c.POINTER(bdaddr), c.POINTER(bdaddr), c.c_uint32)
    lib.sdp_connect.restype = c.c_void_p
    lib.sdp_close.argtypes = (c.c_void_p,)
    lib.sdp_uuid16_create.argtypes = (c.POINTER(UUID), c.c_uint16)
    lib.sdp_uuid16_create.restype = c.POINTER(UUID)
    lib.sdp_service_search_attr_req.argtypes = (c.c_void_p, List, c.c_int, List, c.POINTER(List))
    lib.sdp_get_access_protos.argtypes = (c.c_void_p, c.POINTER(List))
    lib.sdp_get_proto_port.argtypes = (List, c.c_int)
    source = bdaddr(*reversed(bytes.fromhex(radio.replace(":", ""))))
    target = bdaddr(*reversed(bytes.fromhex(address.replace(":", ""))))
    session = lib.sdp_connect(c.byref(source), c.byref(target), 0)
    if not session:
        raise OSError("Couldn't reach the adapter's Bluetooth Classic service")
    try:
        service, attribute = UUID(), c.c_uint16(PROTOCOL_DESCRIPTOR_LIST)
        lib.sdp_uuid16_create(c.byref(service), SERIAL_PORT)
        search = SDPList(None, c.cast(c.byref(service), c.c_void_p))
        attrs = SDPList(None, c.cast(c.byref(attribute), c.c_void_p))
        records = List()
        if lib.sdp_service_search_attr_req(session, c.byref(search), SDP_ATTR_REQ_INDIVIDUAL,
                                           c.byref(attrs), c.byref(records)) < 0:
            raise OSError("The adapter did not answer the Classic Serial Port service lookup")
        ports = set()
        while records:
            protocols = List()
            if lib.sdp_get_access_protos(records.contents.data, c.byref(protocols)) == 0:
                port = lib.sdp_get_proto_port(protocols, RFCOMM)
                if 1 <= port <= 30:
                    ports.add(port)
            records = records.contents.next
        if not ports:
            raise ValueError("The Bluetooth device does not advertise a Classic Serial Port (SPP)")
        if len(ports) != 1:
            raise ValueError("The device advertises multiple serial ports; select its documented port in Advanced")
        return ports.pop()
    finally:
        lib.sdp_close(session)


if __name__ == "__main__":
    # Run in a short-lived subprocess so a silent adapter cannot stall the app.
    try:
        print(channel(*sys.argv[1:]))
    except (OSError, ValueError) as error:
        raise SystemExit(str(error))
