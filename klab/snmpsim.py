"""Made-up SNMP for every device on the host: each one answers v1 and v2c on its own address, UDP 161.

Ported from Brian's vxlanlab (vxlanlab/snmp.py) and cut down for routers: the system group, IF-MIB's ifTable and
ifXTable with counters taken from the traffic the device really carried, a Cisco-style CPU and memory so NMS
has something to chart, and LLDP-MIB neighbors so an NMS can draw the links inside a site. Read-only. Also one SNMPv2c trap encoder, for the Branch outage site's linkDown and linkUp.

A wrong community string gets no answer at all, as on a real router. The community with @ and a VLAN number
(public@1) is answered like the community itself, as a Cisco does for its per-VLAN bridge tables.

Python 3.4, standard library only. BER is encoded and decoded by hand.
"""
import bisect
import select
import socket
import threading
import time
import zlib
from typing import Callable, Dict, List, Optional, Tuple

COMMUNITY = "public"

# ------------------------------------------------------------------ BER

INTEGER, OCTET_STRING, NULL, OID = 0x02, 0x04, 0x05, 0x06
SEQUENCE = 0x30
IP_ADDRESS, COUNTER32, GAUGE32, TIMETICKS, COUNTER64 = 0x40, 0x41, 0x42, 0x43, 0x46
NO_SUCH_OBJECT, NO_SUCH_INSTANCE, END_OF_MIB_VIEW = 0x80, 0x81, 0x82

GET, GET_NEXT, RESPONSE, SET, GET_BULK, TRAP_V2 = 0xA0, 0xA1, 0xA2, 0xA3, 0xA5, 0xA7

NO_ERROR, TOO_BIG, NO_SUCH_NAME, READ_ONLY, NOT_WRITABLE = 0, 1, 2, 4, 17

MAX_RESPONSE = 16000         # stop adding GETBULK repetitions past this many bytes


def _len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _len(len(body)) + body


def _int_body(v: int) -> bytes:
    return v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big", signed=True)


def _uint_body(v: int) -> bytes:
    b = v.to_bytes(max(1, (v.bit_length() + 7) // 8), "big")
    return b"\x00" + b if b[0] & 0x80 else b


def _oid_body(oid: Tuple[int, ...]) -> bytes:
    arcs = [oid[0] * 40 + oid[1]] + list(oid[2:])
    out = bytearray()
    for a in arcs:
        chunk = [a & 0x7F]
        a >>= 7
        while a:
            chunk.append(0x80 | (a & 0x7F))
            a >>= 7
        out.extend(reversed(chunk))
    return bytes(out)


def encode(tag: int, v) -> bytes:
    if tag == INTEGER:
        return tlv(tag, _int_body(int(v)))
    if tag in (COUNTER32, GAUGE32, TIMETICKS):
        return tlv(tag, _uint_body(int(v) & 0xFFFFFFFF))
    if tag == COUNTER64:
        return tlv(tag, _uint_body(int(v) & 0xFFFFFFFFFFFFFFFF))
    if tag in (OCTET_STRING, IP_ADDRESS):
        return tlv(tag, v.encode() if isinstance(v, str) else bytes(v))
    if tag == OID:
        return tlv(tag, _oid_body(tuple(v)))
    if tag in (NULL, NO_SUCH_OBJECT, NO_SUCH_INSTANCE, END_OF_MIB_VIEW):
        return tlv(tag, b"")
    raise ValueError("can't encode tag 0x%02x" % tag)


def decode_tlv(buf: bytes, pos: int = 0) -> Tuple[int, bytes, int]:
    """-> (tag, body, position after this TLV)."""
    tag = buf[pos]
    n = buf[pos + 1]
    pos += 2
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(buf[pos:pos + k], "big")
        pos += k
    if pos + n > len(buf):
        raise ValueError("truncated")
    return tag, buf[pos:pos + n], pos + n


def decode_oid(body: bytes) -> Tuple[int, ...]:
    arcs, v = [], 0
    for b in body:
        v = (v << 7) | (b & 0x7F)
        if not b & 0x80:
            arcs.append(v)
            v = 0
    first = arcs[0]
    head = [min(first // 40, 2), first - 40 * min(first // 40, 2)]
    return tuple(head + arcs[1:])


def decode_int(body: bytes) -> int:
    return int.from_bytes(body, "big", signed=True)


def parse_oid(s: str) -> Tuple[int, ...]:
    return tuple(int(x) for x in s.strip(".").split("."))


# ------------------------------------------------------------------ messages

class Request(object):
    def __init__(self, version, community, pdu_type, request_id, non_repeaters, max_repetitions, oids):
        self.version, self.community, self.pdu_type = version, community, pdu_type
        self.request_id, self.oids = request_id, oids
        self.non_repeaters, self.max_repetitions = non_repeaters, max_repetitions


def decode_request(buf: bytes) -> Request:
    tag, msg, _ = decode_tlv(buf)
    if tag != SEQUENCE:
        raise ValueError("not an SNMP message")
    _, ver, p = decode_tlv(msg)
    _, community, p = decode_tlv(msg, p)
    pdu_type, pdu, _ = decode_tlv(msg, p)
    _, rid, p = decode_tlv(pdu)
    _, f1, p = decode_tlv(pdu, p)
    _, f2, p = decode_tlv(pdu, p)
    _, vbl, _ = decode_tlv(pdu, p)
    oids, q = [], 0
    while q < len(vbl):
        _, vb, q = decode_tlv(vbl, q)
        _, ob, _ = decode_tlv(vb)
        oids.append(decode_oid(ob))
    return Request(decode_int(ver), community, pdu_type, decode_int(rid), decode_int(f1), decode_int(f2), oids)


def encode_response(version: int, community: bytes, request_id: int, varbinds, error_status: int = 0,
                    error_index: int = 0, pdu_type: int = RESPONSE) -> bytes:
    vbs = b"".join(tlv(SEQUENCE, encode(OID, o) + encode(*v)) for o, v in varbinds)
    pdu = tlv(pdu_type, encode(INTEGER, request_id) + encode(INTEGER, error_status)
              + encode(INTEGER, error_index) + tlv(SEQUENCE, vbs))
    return tlv(SEQUENCE, encode(INTEGER, version) + encode(OCTET_STRING, community) + pdu)


def encode_request(version: int, community: bytes, pdu_type: int, request_id: int, oids,
                   non_repeaters: int = 0, max_repetitions: int = 0) -> bytes:
    """For tests: build a GET, GETNEXT or GETBULK."""
    return encode_response(version, community, request_id, [(o, (NULL, None)) for o in oids],
                           non_repeaters, max_repetitions, pdu_type)


def decode_response(buf: bytes) -> Tuple[int, int, List]:
    """-> (error status, error index, [(oid, (tag, value))]). Also reads a v2c trap. For tests."""
    _, msg, _ = decode_tlv(buf)
    _, _, p = decode_tlv(msg)
    _, _, p = decode_tlv(msg, p)
    _, pdu, _ = decode_tlv(msg, p)
    _, _, p = decode_tlv(pdu)
    _, es, p = decode_tlv(pdu, p)
    _, ei, p = decode_tlv(pdu, p)
    _, vbl, _ = decode_tlv(pdu, p)
    out, q = [], 0
    while q < len(vbl):
        _, vb, q = decode_tlv(vbl, q)
        _, ob, r = decode_tlv(vb)
        tag, body, _ = decode_tlv(vb, r)
        if tag == OID:
            val = decode_oid(body)
        elif tag == INTEGER:
            val = decode_int(body)
        elif tag in (COUNTER32, GAUGE32, TIMETICKS, COUNTER64):
            val = int.from_bytes(body, "big")
        elif tag == IP_ADDRESS:
            val = socket.inet_ntoa(body)
        else:
            val = body
        out.append((decode_oid(ob), (tag, val)))
    return decode_int(es), decode_int(ei), out


# ------------------------------------------------------------------ MIB

SYSTEM = (1, 3, 6, 1, 2, 1, 1)
SYS_UPTIME = SYSTEM + (3, 0)
IF_NUMBER = (1, 3, 6, 1, 2, 1, 2, 1, 0)
IF_ENTRY = (1, 3, 6, 1, 2, 1, 2, 2, 1)
IFX_ENTRY = (1, 3, 6, 1, 2, 1, 31, 1, 1, 1)
IP_ADDR_ENTRY = (1, 3, 6, 1, 2, 1, 4, 20, 1)                # IP-MIB ipAddrTable: each interface's address
CISCO_CPU = (1, 3, 6, 1, 4, 1, 9, 9, 109, 1, 1, 1, 1)       # CISCO-PROCESS-MIB cpmCPUTotalEntry
CISCO_MEM = (1, 3, 6, 1, 4, 1, 9, 9, 48, 1, 1, 1)           # CISCO-MEMORY-POOL-MIB ciscoMemoryPoolEntry
SNMP_TRAP_OID = (1, 3, 6, 1, 6, 3, 1, 1, 4, 1, 0)
# LLDP-MIB (IEEE 802.1AB-2005). NetMRI draws its topology from neighbor tables like these; with none, the labs'
# devices showed in no topology at all (Dec 16, 2026).
LLDP_LOCAL = (1, 0, 8802, 1, 1, 2, 1, 3)                    # lldpLocalSystemData
LLDP_LOC_PORT = LLDP_LOCAL + (7, 1)                         # lldpLocPortEntry, indexed by port number (the ifIndex)
LLDP_LOC_MAN_ADDR = LLDP_LOCAL + (8, 1)                     # lldpLocManAddrEntry
LLDP_REM = (1, 0, 8802, 1, 1, 2, 1, 4, 1, 1)                # lldpRemEntry: time mark, local port, index
LLDP_REM_MAN_ADDR = (1, 0, 8802, 1, 1, 2, 1, 4, 2, 1)       # lldpRemManAddrEntry
LLDP_MAC, LLDP_IFNAME, LLDP_IPV4 = 4, 5, 1                  # chassis ID a MAC, port ID an ifName, address IPv4
LLDP_CAPS = {"switch": b"\x28"}                            # bridge and router; the rest router only (BITS)
LLDP_ROUTER = b"\x08"
LINK_DOWN, LINK_UP = (1, 3, 6, 1, 6, 3, 1, 1, 5, 3), (1, 3, 6, 1, 6, 3, 1, 1, 5, 4)

# Cisco's enterprise number, so a poller picks a Cisco profile. Everything a device says about itself admits it is
# made up. Routers and firewalls say ASR 1001X, which Kentik's poller (ranger) names from the sysObjectID alone.
SYS_OBJECT_ID = (1, 3, 6, 1, 4, 1, 9, 1, 1861)
# Switches say "Cisco NX-OS", so ranger picks its Nexus profile. That profile reads the model, serial and version
# from ENTITY-MIB's chassis row and nothing else: with no entPhysicalTable it reports no system at all, and the
# portal shows the device's vendor and model as Unknown (seen on core-sw-01 and dup-core-01, Dec 15, 2026, ranger
# v1.190.0, cisco-nexus-oc-system). So a switch says it is a Nexus 3064 and answers with a chassis row.
SWITCH_OBJECT_ID = (1, 3, 6, 1, 4, 1, 9, 12, 3, 1, 3, 1060)   # cevChassisN3k3064, NEXUS 3064 in ranger's table
SYS_OBJECT_IDS = {"switch": SWITCH_OBJECT_ID}
ENT_PHYSICAL_ENTRY = (1, 3, 6, 1, 2, 1, 47, 1, 1, 1, 1)       # ENTITY-MIB entPhysicalEntry
ENT_SENSOR_ENTRY = (1, 3, 6, 1, 2, 1, 99, 1, 1, 1)             # ENTITY-SENSOR-MIB entPhySensorEntry
# The same sensors in CISCO-ENTITY-SENSOR-MIB, as a Cisco serves them in both: NetMRI's Environmental reads this
# one for the Nexus switches and the standard one for the routers (Dec 16, 2026).
CISCO_SENSOR_ENTRY = (1, 3, 6, 1, 4, 1, 9, 9, 91, 1, 1, 1, 1)  # entSensorValueEntry
# What the chassis holds, for NetMRI's Environmental: an ASR 1001-X or a Nexus 3064 lists its sensors, fans and
# power supplies here, and NetMRI marked Environmental Error on every device with only a chassis row (Dec 16,
# 2026). (index, name, class, contained in, sensor (type, value, units) or None). Classes: 6 power supply, 7 fan,
# 8 sensor. Sensor types: 8 celsius, 10 rpm. Each sits at parent position 2 or more, so Kentik's Nexus profile,
# which keeps rows at parent position 0 or 1, still finds the one chassis.
PARTS = [(2, "Temp: Inlet", 8, 1, (8, 24, "C")),
         (3, "Fan Tray 1", 7, 1, None),
         (4, "Fan Tray 1 Speed", 8, 3, (10, 7200, "RPM")),
         (5, "Power Supply 1", 6, 1, None)]
CHASSIS = {"switch": {"descr": "Nexus 3064 Chassis (simulated by the Kentik training labs)",
                      "model": "N3K-C3064PQ-10GX", "version": "7.0(3)I7(9)"}}
# Each says its software version the way the real one does: NetMRI reads the OS version from sysDescr and
# recorded none for any device until it did (Dec 16, 2026). The start of each stays what Kentik's poller matches
# its profile on ("Cisco NX-OS" for the Nexus profile).
VERSIONS = {"router": "17.9.4a", "switch": "7.0(3)I7(9)", "firewall": "9.16(4)"}
SYS_DESCR = {"router": "Cisco IOS XE Software, router, ASR1000 Software (X86_64_LINUX_IOSD-UNIVERSALK9-M), Version "
                       "17.9.4a, RELEASE SOFTWARE (simulated by the Kentik training labs)",
             "switch": "Cisco NX-OS Software, switch, n3000 Software (n3000-uk9), Version 7.0(3)I7(9), RELEASE "
                       "SOFTWARE (simulated by the Kentik training labs)",
             "firewall": "Cisco Adaptive Security Appliance Software, firewall, Version 9.16(4) (simulated by the "
                         "Kentik training labs)"}
IMAGES = {"router": ("X86_64_LINUX_IOSD-UNIVERSALK9-M", "ASR1000"), "switch": ("n3000-uk9", "N3000"),
          "firewall": ("asa9-16-4-smp-k8.bin", "ASA")}
CISCO_IMAGE = (1, 3, 6, 1, 4, 1, 9, 9, 25, 1, 1, 1, 2)       # System: CISCO-IMAGE-MIB ciscoImageString
CISCO_BUFFERS = (1, 3, 6, 1, 4, 1, 9, 2, 1)                 # OLD-CISCO-MEMORY-MIB buffer pools: total, free
BUFFER_POOLS = {18: 50, 19: 49, 26: 25, 27: 25, 34: 50, 35: 50, 42: 10, 43: 10, 66: 0, 67: 0}
BUFFER_FAIL = 47                                            # bufferFail: none
IF_TABLE_LAST_CHANGE = (1, 3, 6, 1, 2, 1, 31, 1, 5, 0)      # IF-MIB ifTableLastChanged
IF_STACK_LAST_CHANGE = (1, 3, 6, 1, 2, 1, 31, 1, 6, 0)
DOT3_STATS = (1, 3, 6, 1, 2, 1, 10, 7, 2, 1)                # EtherLike-MIB dot3StatsTable: errors, all none
MEMORY = 2147483648          # 2 GiB of processor memory
# Routers and firewalls get a chassis row too: NetMRI's Inventory table reads one from every Cisco device and
# fails without it (Dec 16, 2026: Error on every router, OK on the two switches).
CHASSIS["router"] = {"descr": "ASR 1001-X Chassis (simulated by the Kentik training labs)",
                     "model": "ASR1001-X", "version": "17.9.4a"}

# What else NetMRI collects from a Cisco device, each a table its discovery marks Error when it finds nothing
# (Dec 16, 2026, NetMRI 7.6.1, next to a real IOS router on the same NetMRI that answers all of them):
IP_FORWARDING = (1, 3, 6, 1, 2, 1, 4, 1, 0)                 # System: 1, forwarding
IP_DEFAULT_TTL = (1, 3, 6, 1, 2, 1, 4, 2, 0)
SNMP_ENGINE = (1, 3, 6, 1, 6, 3, 10, 2, 1)                  # System: SNMP-FRAMEWORK-MIB snmpEngine
CISCO_WHY_RELOAD = (1, 3, 6, 1, 4, 1, 9, 2, 1, 2, 0)        # System: OLD-CISCO-SYSTEM-MIB whyReload
CISCO_CCM_HISTORY = (1, 3, 6, 1, 4, 1, 9, 9, 43, 1, 1)      # System: CISCO-CONFIG-MAN-MIB ccmHistory
CISCO_ENVMON = (1, 3, 6, 1, 4, 1, 9, 9, 13, 1)              # CISCO-ENVMON-MIB (NetMRI doesn't ask for it)
# Environmental: what NetMRI asks a Cisco router for is OLD-CISCO-CHASSIS-MIB, next to ENTITY-MIB and its
# sensors (Dec 16, 2026, a capture of its hourly collection). A real c3725 on the same NetMRI answers the chassis
# scalars and no sensors, and is OK; the devices answered neither and were Error.
CISCO_CHASSIS = (1, 3, 6, 1, 4, 1, 9, 3, 6)                 # chassisType, chassisVersion, chassisId, romVersion
IP_ROUTE_ENTRY = (1, 3, 6, 1, 2, 1, 4, 21, 1)               # Route: RFC 1213 ipRouteTable
IP_CIDR_ROUTE_NUMBER = (1, 3, 6, 1, 2, 1, 4, 24, 3, 0)      # Route: IP-FORWARD-MIB ipCidrRouteTable
IP_CIDR_ROUTE_ENTRY = (1, 3, 6, 1, 2, 1, 4, 24, 4, 1)
IP_NET_TO_MEDIA = (1, 3, 6, 1, 2, 1, 4, 22, 1)              # ARP: ipNetToMediaTable
CDP = (1, 3, 6, 1, 4, 1, 9, 9, 23, 1)                       # Neighbor: CISCO-CDP-MIB, next to LLDP
CDP_CAPS = {"switch": b"\x00\x00\x00\x09"}                  # router and switch; the rest router (0x01)
CDP_ROUTER = b"\x00\x00\x00\x01"
VTP = (1, 3, 6, 1, 4, 1, 9, 9, 46, 1)                       # Vlans: CISCO-VTP-MIB, switches only
VM_VLAN = (1, 3, 6, 1, 4, 1, 9, 9, 68, 1, 2, 2, 1, 2)       # Vlans: CISCO-VLAN-MEMBERSHIP-MIB vmVlan


def _ip(s: str) -> Tuple[int, ...]:
    return tuple(int(o) for o in s.split("."))


def far_end(addr: str, mask: str) -> str:
    """The other address in a /30: the device on the far side of a point-to-point link."""
    a = int.from_bytes(socket.inet_aton(addr), "big")
    net = a & int.from_bytes(socket.inet_aton(mask), "big")
    return socket.inet_ntoa((net + (2 if a - net == 1 else 1)).to_bytes(4, "big"))


def _default_route(dev: Dict) -> Optional[Tuple[int, str]]:
    """(ifIndex, next hop) of the device's default route: the first internet link, else its WAN, uplink or
    outside interface. The next hop is the neighbor's address on a link in sites.LINKS, else the /30's far end."""
    addrs = dev.get("addrs") or {}
    picks = [i for i, (_, _, alias) in dev["ifs"].items() if alias.startswith("Transit:")]
    picks += [i for i, (_, _, alias) in dev["ifs"].items()
              if any(w in alias.lower() for w in ("wan", "uplink", "outside"))]
    for idx in picks:
        if idx in addrs:
            peer = (dev.get("lldp") or {}).get(idx)
            return idx, peer["addr"] if peer else far_end(*addrs[idx])
    return None


def short_name(name: str) -> str:
    """GigabitEthernet0/0/1 -> Gi0/0/1, as a Cisco ifName says it."""
    for long_, short in (("GigabitEthernet", "Gi"), ("Ethernet", "Eth")):
        if name.startswith(long_):
            return short + name[len(long_):]
    return name


def _seed(*parts) -> int:
    """A number that stays the same for the same device on every run (hash() changes between runs)."""
    return zlib.crc32(" ".join(str(p) for p in parts).encode()) & 0xFFFFFFFF


def mac(name: str, idx: int) -> bytes:
    s = _seed(name)
    return bytes([0x00, 0x1E, 0x7A, (s >> 16) & 0xFF, (s >> 8) & 0xFF, idx & 0xFF])


class Mib(object):
    """A sorted OID tree. Values are (tag, value), or a callable returning one."""

    def __init__(self):
        self._vals = {}     # oid -> (tag, value) or a callable
        self._keys = []     # sorted oids, once frozen

    def set(self, oid: Tuple[int, ...], tag: int, value) -> None:
        self._vals[oid] = (tag, value)

    def set_fn(self, oid: Tuple[int, ...], fn: Callable) -> None:
        self._vals[oid] = fn

    def freeze(self) -> "Mib":
        self._keys = sorted(self._vals)
        return self

    def _value(self, oid):
        v = self._vals[oid]
        return v() if callable(v) else v

    def get(self, oid):
        return self._value(oid) if oid in self._vals else None

    def get_next(self, oid):
        i = bisect.bisect_right(self._keys, oid)
        if i >= len(self._keys):
            return None
        k = self._keys[i]
        return k, self._value(k)

    def has_prefix(self, prefix) -> bool:
        i = bisect.bisect_left(self._keys, prefix)
        return i < len(self._keys) and self._keys[i][:len(prefix)] == prefix

    def __len__(self) -> int:
        return len(self._keys)

    def walk(self, prefix=()) -> List:
        i = bisect.bisect_left(self._keys, prefix)
        out = []
        while i < len(self._keys) and self._keys[i][:len(prefix)] == prefix:
            out.append((self._keys[i], self._value(self._keys[i])))
            i += 1
        return out


def build_mib(name: str, dev: Dict, boot: float, counters: Optional[Dict] = None, link: Optional[Dict] = None,
              load: Optional[Dict] = None) -> Mib:
    """Everything one device answers. dev is sites.devices()[name]: ip, kind, site, ifs {ifIndex: (name, speed,
    description)}, addrs {ifIndex: (address, mask)}. The engine fills the three dicts as it runs, and the answers read them when asked:
    counters {(device, ifIndex): [in octets, in packets, out octets, out packets]}, link {(device, ifIndex):
    (1 up or 2 down, when it last changed)} and load {device: bits per second}."""
    counters = counters if counters is not None else {}
    link = link if link is not None else {}
    load = load if load is not None else {}
    m = Mib()

    def ticks(t: float) -> int:
        return int(max(0.0, t - boot) * 100) & 0xFFFFFFFF

    # system
    m.set(SYSTEM + (1, 0), OCTET_STRING, SYS_DESCR.get(dev["kind"], SYS_DESCR["router"]))
    m.set(SYSTEM + (2, 0), OID, SYS_OBJECT_IDS.get(dev["kind"], SYS_OBJECT_ID))
    m.set_fn(SYSTEM + (3, 0), lambda: (TIMETICKS, ticks(time.time())))
    m.set(SYSTEM + (4, 0), OCTET_STRING, "netops@example.com")
    m.set(SYSTEM + (5, 0), OCTET_STRING, name)
    m.set(SYSTEM + (6, 0), OCTET_STRING, dev.get("site", ""))
    m.set(SYSTEM + (7, 0), INTEGER, 6 if dev["kind"] in ("router", "firewall") else 2)

    # ENTITY-MIB: one chassis row. Kentik's Nexus profile reads the switches'; NetMRI's Inventory reads every one.
    chassis = CHASSIS.get(dev["kind"], CHASSIS["router"])
    if chassis:
        e = ENT_PHYSICAL_ENTRY
        m.set(e + (2, 1), OCTET_STRING, chassis["descr"])
        m.set(e + (3, 1), OID, SYS_OBJECT_IDS.get(dev["kind"], SYS_OBJECT_ID))  # entPhysicalVendorType
        m.set(e + (4, 1), INTEGER, 0)                          # contained in nothing
        m.set(e + (5, 1), INTEGER, 3)                          # class: chassis
        m.set(e + (6, 1), INTEGER, 0)                          # parent position: ranger keeps 0 or 1 only
        m.set(e + (7, 1), OCTET_STRING, "Chassis")
        m.set(e + (8, 1), OCTET_STRING, "1.0")                 # hardware revision
        m.set(e + (9, 1), OCTET_STRING, "")                    # firmware revision
        m.set(e + (10, 1), OCTET_STRING, chassis["version"])   # software revision
        m.set(e + (11, 1), OCTET_STRING, "SIM%08X" % _seed(name, "serial"))
        m.set(e + (12, 1), OCTET_STRING, "Cisco Systems, Inc.")
        m.set(e + (13, 1), OCTET_STRING, chassis["model"])
        m.set(e + (14, 1), OCTET_STRING, "")
        m.set(e + (15, 1), OCTET_STRING, "")
        m.set(e + (16, 1), INTEGER, 2)                         # field-replaceable: false
        for pos, (idx, pname, cls, inside, sensor) in enumerate(PARTS, 2):
            m.set(e + (2, idx), OCTET_STRING, pname)
            m.set(e + (3, idx), OID, (0, 0))                   # no vendor type
            m.set(e + (4, idx), INTEGER, inside)
            m.set(e + (5, idx), INTEGER, cls)
            m.set(e + (6, idx), INTEGER, pos)                  # parent position 2 and up: not the chassis
            m.set(e + (7, idx), OCTET_STRING, pname)
            for col in (8, 9, 10, 11, 13, 14, 15):
                m.set(e + (col, idx), OCTET_STRING, "")
            m.set(e + (12, idx), OCTET_STRING, "Cisco Systems, Inc.")
            m.set(e + (16, idx), INTEGER, 1 if cls in (6, 7) else 2)   # fans and supplies are replaceable
            if sensor:
                kind, value, units = sensor
                sv = value + (_seed(name, pname) % 5 if kind == 8 else (_seed(name, pname) % 200))
                s_ = ENT_SENSOR_ENTRY
                m.set(s_ + (1, idx), INTEGER, kind)
                m.set(s_ + (2, idx), INTEGER, 9)               # scale: units
                m.set(s_ + (3, idx), INTEGER, 0)               # precision
                m.set(s_ + (4, idx), INTEGER, sv)
                m.set(s_ + (5, idx), INTEGER, 1)               # ok
                m.set(s_ + (6, idx), OCTET_STRING, units)
                m.set(s_ + (7, idx), TIMETICKS, 0)
                m.set(s_ + (8, idx), GAUGE32, 60000)           # updated every minute
                c_ = CISCO_SENSOR_ENTRY
                m.set(c_ + (1, idx), INTEGER, kind)
                m.set(c_ + (2, idx), INTEGER, 9)               # scale: units
                m.set(c_ + (3, idx), INTEGER, 0)
                m.set(c_ + (4, idx), INTEGER, sv)
                m.set(c_ + (5, idx), INTEGER, 1)               # ok
                m.set(c_ + (6, idx), TIMETICKS, 0)
                m.set(c_ + (7, idx), INTEGER, 60)              # seconds
                m.set(c_ + (8, idx), INTEGER, inside)          # what it measures

    # IF-MIB ifTable and ifXTable
    ifs = dev["ifs"]
    m.set(IF_NUMBER, INTEGER, len(ifs))

    def counter(idx: int, col: int, tag: int) -> Callable:
        return lambda: (tag, (counters.get((name, idx)) or (0, 0, 0, 0))[col])

    def oper(idx: int) -> Callable:
        return lambda: (INTEGER, link.get((name, idx), (1, boot))[0])

    def changed(idx: int) -> Callable:
        return lambda: (TIMETICKS, ticks(link.get((name, idx), (1, boot))[1]))

    for idx, (ifname, speed, alias) in sorted(ifs.items()):
        e, x = IF_ENTRY, IFX_ENTRY
        m.set(e + (1, idx), INTEGER, idx)
        m.set(e + (2, idx), OCTET_STRING, ifname)
        m.set(e + (3, idx), INTEGER, 6)                        # ethernetCsmacd
        m.set(e + (4, idx), INTEGER, 1500)
        m.set(e + (5, idx), GAUGE32, min(speed, 0xFFFFFFFF))
        m.set(e + (6, idx), OCTET_STRING, mac(name, idx))
        m.set(e + (7, idx), INTEGER, 1)                        # adminStatus up: nobody shut it
        m.set_fn(e + (8, idx), oper(idx))                      # operStatus: up, or down while a link is out
        m.set_fn(e + (9, idx), changed(idx))
        m.set_fn(e + (10, idx), counter(idx, 0, COUNTER32))
        m.set_fn(e + (11, idx), counter(idx, 1, COUNTER32))
        for col in (13, 14, 15, 19, 20):                       # discards, errors, unknown protocols
            m.set(e + (col, idx), COUNTER32, 0)
        m.set_fn(e + (16, idx), counter(idx, 2, COUNTER32))
        m.set_fn(e + (17, idx), counter(idx, 3, COUNTER32))
        m.set(x + (1, idx), OCTET_STRING, short_name(ifname))
        for col in (2, 3, 4, 5, 8, 9, 12, 13):                 # multicast and broadcast
            m.set(x + (col, idx), COUNTER32 if col < 6 else COUNTER64, 0)
        m.set_fn(x + (6, idx), counter(idx, 0, COUNTER64))
        m.set_fn(x + (7, idx), counter(idx, 1, COUNTER64))
        m.set_fn(x + (10, idx), counter(idx, 2, COUNTER64))
        m.set_fn(x + (11, idx), counter(idx, 3, COUNTER64))
        m.set(x + (14, idx), INTEGER, 1)                       # linkUpDownTrapEnable
        m.set(x + (15, idx), GAUGE32, speed // 1000000)        # ifHighSpeed, Mbps
        m.set(x + (16, idx), INTEGER, 2)                       # promiscuous: false
        m.set(x + (17, idx), INTEGER, 1)                       # connector present: true
        m.set(x + (18, idx), OCTET_STRING, alias)              # ifAlias: the description
        m.set(x + (19, idx), TIMETICKS, 0)

    # ipAddrTable, indexed by the address: Kentik shows it as the interface's IP, and can leave interfaces with
    # none out of interface classification.
    for idx, (ip, mask) in (dev.get("addrs") or {}).items():
        key = tuple(int(o) for o in ip.split("."))
        m.set(IP_ADDR_ENTRY + (1,) + key, IP_ADDRESS, socket.inet_aton(ip))
        m.set(IP_ADDR_ENTRY + (2,) + key, INTEGER, idx)
        m.set(IP_ADDR_ENTRY + (3,) + key, IP_ADDRESS, socket.inet_aton(mask))
        m.set(IP_ADDR_ENTRY + (4,) + key, INTEGER, 1)

    # LLDP-MIB: who the device is, its ports, and the device on the other end of each link it has (dev["lldp"]).
    # The neighbor's management address is the one the NMS knows it by, so the NMS can match the two.
    loc = LLDP_LOCAL
    m.set(loc + (1, 0), INTEGER, LLDP_MAC)
    m.set(loc + (2, 0), OCTET_STRING, mac(name, 0))
    m.set(loc + (3, 0), OCTET_STRING, name)
    m.set(loc + (4, 0), OCTET_STRING, SYS_DESCR.get(dev["kind"], SYS_DESCR["router"]))
    m.set(loc + (5, 0), OCTET_STRING, LLDP_CAPS.get(dev["kind"], LLDP_ROUTER))
    m.set(loc + (6, 0), OCTET_STRING, LLDP_CAPS.get(dev["kind"], LLDP_ROUTER))
    for idx, (ifname, _, alias) in sorted(ifs.items()):
        m.set(LLDP_LOC_PORT + (2, idx), INTEGER, LLDP_IFNAME)
        m.set(LLDP_LOC_PORT + (3, idx), OCTET_STRING, short_name(ifname))
        m.set(LLDP_LOC_PORT + (4, idx), OCTET_STRING, alias)
    own = (LLDP_IPV4, 4) + tuple(int(o) for o in dev["ip"].split("."))
    m.set(LLDP_LOC_MAN_ADDR + (3,) + own, INTEGER, 5)          # length: the subtype and the address
    m.set(LLDP_LOC_MAN_ADDR + (4,) + own, INTEGER, 1)          # interface subtype: unknown (it's a loopback)
    m.set(LLDP_LOC_MAN_ADDR + (5,) + own, INTEGER, 0)
    m.set(LLDP_LOC_MAN_ADDR + (6,) + own, OID, (0, 0))
    for idx, peer in sorted((dev.get("lldp") or {}).items()):
        row = (0, idx, 1)                                      # time mark, local port, the one neighbor on it
        r = LLDP_REM
        m.set(r + (4,) + row, INTEGER, LLDP_MAC)
        m.set(r + (5,) + row, OCTET_STRING, mac(peer["name"], 0))
        m.set(r + (6,) + row, INTEGER, LLDP_IFNAME)
        m.set(r + (7,) + row, OCTET_STRING, short_name(peer["port"]))
        m.set(r + (8,) + row, OCTET_STRING, peer["desc"])
        m.set(r + (9,) + row, OCTET_STRING, peer["name"])
        m.set(r + (10,) + row, OCTET_STRING, SYS_DESCR.get(peer["kind"], SYS_DESCR["router"]))
        m.set(r + (11,) + row, OCTET_STRING, LLDP_CAPS.get(peer["kind"], LLDP_ROUTER))
        m.set(r + (12,) + row, OCTET_STRING, LLDP_CAPS.get(peer["kind"], LLDP_ROUTER))
        addr = row + (LLDP_IPV4, 4) + tuple(int(o) for o in peer["ip"].split("."))
        m.set(LLDP_REM_MAN_ADDR + (3,) + addr, INTEGER, 1)     # interface subtype: unknown
        m.set(LLDP_REM_MAN_ADDR + (4,) + addr, INTEGER, 0)
        m.set(LLDP_REM_MAN_ADDR + (5,) + addr, OID, (0, 0))

    # The rest of what NetMRI collects from a Cisco device (the constants above say which table each is for).
    # System: forwarding, the SNMP engine, why it last reloaded and when its config last changed (a minute after
    # it booted, and saved then).
    m.set(IP_FORWARDING, INTEGER, 1)
    m.set(IP_DEFAULT_TTL, INTEGER, 255)
    m.set(SNMP_ENGINE + (1, 0), OCTET_STRING, b"\x80\x00\x00\x09\x03" + mac(name, 0))  # Cisco's, from a MAC
    m.set(SNMP_ENGINE + (2, 0), INTEGER, 1)
    m.set_fn(SNMP_ENGINE + (3, 0), lambda: (INTEGER, int(max(0.0, time.time() - boot))))
    m.set(SNMP_ENGINE + (4, 0), INTEGER, 1500)
    m.set(CISCO_WHY_RELOAD, OCTET_STRING, "power-on")
    kind = dev["kind"] if dev["kind"] in VERSIONS else "router"
    image, family = IMAGES[kind]
    for i, v in enumerate(("CW_BEGIN$-$", "CW_IMAGE$%s$" % image, "CW_FAMILY$%s$" % family,
                           "CW_FEATURE$IP|IPV6$", "CW_VERSION$%s$" % VERSIONS[kind], "CW_MEDIA$RAM$",
                           "CW_SYSDESCR$%s$" % SYS_DESCR[kind], "CW_END$%s$" % family), 1):
        m.set(CISCO_IMAGE + (i,), OCTET_STRING, v)
    for col in (1, 2, 3):                                      # running changed, running saved, startup changed
        m.set(CISCO_CCM_HISTORY + (col, 0), TIMETICKS, 6000)

    for col, v in BUFFER_POOLS.items():
        m.set(CISCO_BUFFERS + (col, 0), INTEGER, v)
    m.set(CISCO_BUFFERS + (BUFFER_FAIL, 0), INTEGER, 0)
    m.set(IF_TABLE_LAST_CHANGE, TIMETICKS, 0)
    m.set(IF_STACK_LAST_CHANGE, TIMETICKS, 0)
    for idx in sorted(ifs):
        m.set(DOT3_STATS + (1, idx), INTEGER, idx)             # dot3StatsIndex
        for col in range(2, 12):                               # alignment, FCS, collisions ... all none
            m.set(DOT3_STATS + (col, idx), COUNTER32, 0)
        m.set(DOT3_STATS + (19, idx), INTEGER, 3)              # duplex: full

    # Environmental: the old Cisco chassis scalars NetMRI reads, then CISCO-ENVMON-MIB's sensor, fan and supply.
    m.set(CISCO_CHASSIS + (1, 0), INTEGER, 1)                  # chassisType: unknown (no old value fits)
    m.set(CISCO_CHASSIS + (2, 0), OCTET_STRING, "1.0")
    m.set(CISCO_CHASSIS + (3, 0), OCTET_STRING, "SIM%08X" % _seed(name, "serial"))   # as entPhysicalSerialNum
    m.set(CISCO_CHASSIS + (4, 0), OCTET_STRING, "%s ROMMON" % VERSIONS.get(dev["kind"], VERSIONS["router"]))
    env = CISCO_ENVMON
    m.set(env + (3, 1, 2, 1), OCTET_STRING, "Inlet")
    m.set(env + (3, 1, 3, 1), GAUGE32, 24 + _seed(name, "temp") % 8)
    m.set(env + (3, 1, 4, 1), INTEGER, 60)
    m.set(env + (3, 1, 5, 1), INTEGER, 0)
    m.set(env + (3, 1, 6, 1), INTEGER, 1)                      # normal
    m.set(env + (4, 1, 2, 1), OCTET_STRING, "Fan 1")
    m.set(env + (4, 1, 3, 1), INTEGER, 1)
    m.set(env + (5, 1, 2, 1), OCTET_STRING, "Power Supply 1")
    m.set(env + (5, 1, 3, 1), INTEGER, 1)
    m.set(env + (5, 1, 4, 1), INTEGER, 2)                      # AC

    # ARP and Route: on each interface the device at the far end of its /30 (on a link in sites.LINKS, the
    # neighbor itself, with its interface's MAC), each interface's own network, and a default route.
    lldp = dev.get("lldp") or {}
    routes = []                                                # (dest, mask, ifIndex, next hop, direct)
    for idx, (ip, mask) in (dev.get("addrs") or {}).items():
        peer = lldp.get(idx)
        far, far_mac = (peer["addr"], mac(peer["name"], peer["ifindex"])) if peer else \
            (far_end(ip, mask), mac(name + " far end", idx))
        key = (idx,) + _ip(far)
        m.set(IP_NET_TO_MEDIA + (1,) + key, INTEGER, idx)
        m.set(IP_NET_TO_MEDIA + (2,) + key, OCTET_STRING, far_mac)
        m.set(IP_NET_TO_MEDIA + (3,) + key, IP_ADDRESS, socket.inet_aton(far))
        m.set(IP_NET_TO_MEDIA + (4,) + key, INTEGER, 3)        # dynamic
        net = socket.inet_ntoa(bytes(a & b for a, b in zip(socket.inet_aton(ip), socket.inet_aton(mask))))
        routes.append((net, mask, idx, ip, True))
    default = _default_route(dev)
    if default:
        routes.append(("0.0.0.0", "0.0.0.0", default[0], default[1], False))
    m.set(IP_CIDR_ROUTE_NUMBER, GAUGE32, len(routes))
    for dest, mask, idx, hop, direct in routes:
        r = IP_ROUTE_ENTRY
        k = _ip(dest)
        m.set(r + (1,) + k, IP_ADDRESS, socket.inet_aton(dest))
        m.set(r + (2,) + k, INTEGER, idx)
        m.set(r + (3,) + k, INTEGER, 0 if direct else 1)
        for col in (4, 5, 6, 12):
            m.set(r + (col,) + k, INTEGER, -1)
        m.set(r + (7,) + k, IP_ADDRESS, socket.inet_aton(hop))
        m.set(r + (8,) + k, INTEGER, 3 if direct else 4)      # direct or indirect
        m.set(r + (9,) + k, INTEGER, 2 if direct else 3)      # local or netmgmt (a static route)
        m.set(r + (10,) + k, INTEGER, 0)
        m.set(r + (11,) + k, IP_ADDRESS, socket.inet_aton(mask))
        m.set(r + (13,) + k, OID, (0, 0))
        c = IP_CIDR_ROUTE_ENTRY
        k = _ip(dest) + _ip(mask) + (0,) + _ip(hop)
        for col, tag, v in ((1, IP_ADDRESS, socket.inet_aton(dest)), (2, IP_ADDRESS, socket.inet_aton(mask)),
                            (3, INTEGER, 0), (4, IP_ADDRESS, socket.inet_aton(hop)), (5, INTEGER, idx),
                            (6, INTEGER, 3 if direct else 4), (7, INTEGER, 2 if direct else 3), (8, INTEGER, 0),
                            (9, OID, (0, 0)), (10, INTEGER, 0), (11, INTEGER, 0 if direct else 1),
                            (12, INTEGER, -1), (13, INTEGER, -1), (14, INTEGER, -1), (15, INTEGER, -1),
                            (16, INTEGER, 1)):
            m.set(c + (col,) + k, tag, v)

    # Neighbor: CDP as well as LLDP, as a Cisco runs both. The neighbor's address is the one the NMS knows it by.
    m.set(CDP + (3, 1, 0), INTEGER, 1)                         # cdpGlobalRun: true
    m.set(CDP + (3, 2, 0), INTEGER, 60)
    m.set(CDP + (3, 3, 0), INTEGER, 180)
    m.set(CDP + (3, 4, 0), OCTET_STRING, name)                 # cdpGlobalDeviceId
    for idx, (ifname, _, _) in sorted(ifs.items()):
        m.set(CDP + (1, 1, 1, 2, idx), INTEGER, 1)             # cdpInterfaceEnable
        m.set(CDP + (1, 1, 1, 6, idx), OCTET_STRING, ifname)   # cdpInterfaceName
    for idx, peer in sorted(lldp.items()):
        k = (idx, 1)
        cache = CDP + (2, 1, 1)
        plat = CHASSIS.get(peer["kind"], CHASSIS["router"])["model"]
        m.set(cache + (3,) + k, INTEGER, 1)                    # address type: IP
        m.set(cache + (4,) + k, OCTET_STRING, socket.inet_aton(peer["ip"]))
        m.set(cache + (5,) + k, OCTET_STRING, SYS_DESCR.get(peer["kind"], SYS_DESCR["router"]))
        m.set(cache + (6,) + k, OCTET_STRING, peer["name"])
        m.set(cache + (7,) + k, OCTET_STRING, peer["port"])
        m.set(cache + (8,) + k, OCTET_STRING, "cisco " + plat)
        m.set(cache + (9,) + k, OCTET_STRING, CDP_CAPS.get(peer["kind"], CDP_ROUTER))
        m.set(cache + (11,) + k, INTEGER, 1)                   # native VLAN
        m.set(cache + (12,) + k, INTEGER, 3)                   # full duplex

    # Vlans, on switches: VLAN 1 and one access VLAN per interface that isn't a link or an uplink.
    if dev["kind"] == "switch":
        m.set(VTP + (2, 1, 1, 2, 1), OCTET_STRING, "lab")      # managementDomainName
        vlans = [(1, "default")]
        for idx, (_, _, alias) in sorted(ifs.items()):
            if idx not in lldp and "uplink" not in alias.lower():
                vid = 10 * (len(vlans) + 1)
                vlans.append((vid, alias.split(":")[0].strip() or "vlan%d" % vid))
                m.set(VM_VLAN + (idx,), INTEGER, vid)
        for vid, vname in vlans:
            v = VTP + (3, 1, 1)
            m.set(v + (2, 1, vid), INTEGER, 1)                 # operational
            m.set(v + (3, 1, vid), INTEGER, 1)                 # ethernet
            m.set(v + (4, 1, vid), OCTET_STRING, vname)
            m.set(v + (5, 1, vid), INTEGER, 1500)

    # A Cisco-style CPU that follows the traffic, and memory that barely moves.
    base = 4 + _seed(name, "cpu") % 7

    def cpu() -> Tuple[int, int]:
        return GAUGE32, min(97, base + int(60 * load.get(name, 0) / 1e9))

    m.set(CISCO_CPU + (2, 1), INTEGER, 0)                      # cpmCPUTotalPhysicalIndex
    for col in (6, 7, 8):                                      # 5 seconds, 1 minute, 5 minutes
        m.set_fn(CISCO_CPU + (col, 1), cpu)
    used = int(MEMORY * (0.25 + (_seed(name, "mem") % 10) / 100.0))
    m.set(CISCO_MEM + (2, 1), OCTET_STRING, "Processor")
    m.set(CISCO_MEM + (3, 1), INTEGER, 0)                      # alternate pool: none
    m.set(CISCO_MEM + (4, 1), INTEGER, 1)                      # valid: true
    m.set(CISCO_MEM + (5, 1), GAUGE32, used)
    m.set(CISCO_MEM + (6, 1), GAUGE32, MEMORY - used)
    m.set(CISCO_MEM + (7, 1), GAUGE32, (MEMORY - used) // 2)
    return m.freeze()


# ------------------------------------------------------------------ the agent

class Agent(object):
    """Answers one device's SNMP requests. Pure logic, no sockets."""

    def __init__(self, name: str, mib: Mib, community: str = COMMUNITY):
        self.name, self.mib = name, mib
        self.community = community.encode()
        self.requests = 0

    def handle(self, buf: bytes) -> Optional[bytes]:
        try:
            req = decode_request(buf)
        except Exception:           # garbage on the port: ignore it, like a real agent
            return None
        if req.version not in (0, 1) or not self.knows(req.community):
            return None             # unknown version or wrong community: real agents stay silent
        self.requests += 1
        v1 = req.version == 0
        if req.pdu_type == GET:
            vbs = []
            for i, o in enumerate(req.oids):
                val = self.mib.get(o)
                if val is None:
                    if v1:
                        return self._error(req, NO_SUCH_NAME, i + 1)
                    val = (NO_SUCH_INSTANCE if self.mib.has_prefix(o[:-1]) else NO_SUCH_OBJECT, None)
                vbs.append((o, val))
            return encode_response(req.version, req.community, req.request_id, vbs)
        if req.pdu_type == GET_NEXT:
            vbs = []
            for i, o in enumerate(req.oids):
                nxt = self.mib.get_next(o)
                if nxt is None:
                    if v1:
                        return self._error(req, NO_SUCH_NAME, i + 1)
                    nxt = (o, (END_OF_MIB_VIEW, None))
                vbs.append(nxt)
            return encode_response(req.version, req.community, req.request_id, vbs)
        if req.pdu_type == GET_BULK and not v1:
            return self._bulk(req)
        if req.pdu_type == SET:
            return self._error(req, NO_SUCH_NAME if v1 else NOT_WRITABLE, 1)
        return None

    def knows(self, community: bytes) -> bool:
        """The community, or the community with @ and a VLAN number, as a Cisco takes it for the VLAN's bridge
        tables. NetMRI asks for those with public@1 (Dec 16, 2026); with no answer it waits out every request, and
        a poll of one device took many minutes. The device has no bridge tables, so it answers as for public."""
        if community == self.community:
            return True
        base, at, vlan = community.partition(b"@")
        return bool(at) and base == self.community and vlan.isdigit() and 1 <= int(vlan) <= 4094

    def _error(self, req: Request, status: int, index: int) -> bytes:
        return encode_response(req.version, req.community, req.request_id,
                               [(o, (NULL, None)) for o in req.oids], status, index)

    def _bulk(self, req: Request) -> bytes:
        nr = max(0, min(req.non_repeaters, len(req.oids)))
        reps = max(0, req.max_repetitions)
        vbs = []
        for o in req.oids[:nr]:
            vbs.append(self.mib.get_next(o) or (o, (END_OF_MIB_VIEW, None)))
        cursors = list(req.oids[nr:])
        size = 64
        for _ in range(reps):
            if not cursors:
                break
            row, done = [], True
            for j, o in enumerate(cursors):
                nxt = self.mib.get_next(o)
                if nxt is None:
                    row.append((o, (END_OF_MIB_VIEW, None)))
                else:
                    row.append(nxt)
                    cursors[j] = nxt[0]
                    done = False
            row_size = sum(len(encode(OID, o)) + len(encode(*v)) + 4 for o, v in row)
            if vbs and size + row_size > MAX_RESPONSE:
                break
            vbs.extend(row)
            size += row_size
            if done:
                break
        return encode_response(req.version, req.community, req.request_id, vbs)


class Server(object):
    """One UDP socket per device, bound to its address, all served from one thread.

    A device whose address can't be bound (no loopback alias, or something else holds port 161 on every address)
    is listed in problems and skipped; the rest still answer. listen_ip is for tests: one socket, as the first
    device."""

    def __init__(self, devices: Dict, boots: Dict, counters: Optional[Dict] = None, link: Optional[Dict] = None,
                 load: Optional[Dict] = None, port: int = 161, community: str = COMMUNITY,
                 listen_ip: Optional[str] = None):
        self.agents = {}            # socket -> Agent
        self.sockets = []
        self.addresses = {}         # device -> "ip:port"
        self.problems = []
        for name, dev in devices.items():
            ip = listen_ip or dev["ip"]
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((ip, port))
            except OSError as e:
                s.close()
                self.problems.append("%s can't answer on %s:%d (%s)" % (name, ip, port, e.strerror))
                continue
            mib = build_mib(name, dev, boots.get(name, time.time() - 86400), counters, link, load)
            self.agents[s] = Agent(name, mib, community)
            self.sockets.append(s)
            self.addresses[name] = "%s:%d" % (ip, s.getsockname()[1])
            if listen_ip:
                break
        self._stop = threading.Event()
        self._thread = None

    def serve_forever(self) -> None:
        while not self._stop.is_set():
            if not self.sockets:
                return
            try:
                ready, _, _ = select.select(self.sockets, [], [], 0.5)
            except (OSError, ValueError):
                return
            for s in ready:
                try:
                    buf, src = s.recvfrom(65535)
                except OSError:
                    continue
                reply = self.agents[s].handle(buf)
                if reply:
                    try:
                        s.sendto(reply, src)
                    except OSError:
                        pass

    def start(self) -> "Server":
        self._thread = threading.Thread(target=self.serve_forever, name="snmp", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()
        for s in self.sockets:
            s.close()

    def requests(self) -> Dict[str, int]:
        return {a.name: a.requests for a in self.agents.values()}


# ------------------------------------------------------------------ traps

def link_trap(idx: int, ifname: str, alias: str, up: bool, uptime: int, request_id: int,
              community: str = COMMUNITY) -> bytes:
    """An SNMPv2c linkDown or linkUp (IF-MIB), with the interface's name and description added, as many routers
    send them."""
    vbs = [(SYS_UPTIME, (TIMETICKS, uptime)),
           (SNMP_TRAP_OID, (OID, LINK_UP if up else LINK_DOWN)),
           (IF_ENTRY + (1, idx), (INTEGER, idx)),
           (IF_ENTRY + (7, idx), (INTEGER, 1)),
           (IF_ENTRY + (8, idx), (INTEGER, 1 if up else 2)),
           (IF_ENTRY + (2, idx), (OCTET_STRING, ifname)),
           (IFX_ENTRY + (18, idx), (OCTET_STRING, alias))]
    return encode_response(1, community.encode(), request_id, vbs, pdu_type=TRAP_V2)
