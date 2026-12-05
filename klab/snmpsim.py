"""Made-up SNMP for every device on the host: each one answers v1 and v2c on its own address, UDP 161.

Ported from Brian's vxlanlab (vxlanlab/snmp.py) and cut down for routers: the system group, IF-MIB's ifTable and
ifXTable with counters taken from the traffic the device really carried, and a Cisco-style CPU and memory so NMS
has something to chart. Read-only. Also one SNMPv2c trap encoder, for the Branch outage site's linkDown and linkUp.

A wrong community string gets no answer at all, as on a real router.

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
CISCO_CPU = (1, 3, 6, 1, 4, 1, 9, 9, 109, 1, 1, 1, 1)       # CISCO-PROCESS-MIB cpmCPUTotalEntry
CISCO_MEM = (1, 3, 6, 1, 4, 1, 9, 9, 48, 1, 1, 1)           # CISCO-MEMORY-POOL-MIB ciscoMemoryPoolEntry
SNMP_TRAP_OID = (1, 3, 6, 1, 6, 3, 1, 1, 4, 1, 0)
LINK_DOWN, LINK_UP = (1, 3, 6, 1, 6, 3, 1, 1, 5, 3), (1, 3, 6, 1, 6, 3, 1, 1, 5, 4)

# Cisco's enterprise number, so a poller picks a Cisco router profile (Kentik SE team: confirm which profile
# Kentik NMS chooses). Everything a device says about itself admits it is made up.
SYS_OBJECT_ID = (1, 3, 6, 1, 4, 1, 9, 1, 1861)
SYS_DESCR = {"router": "Cisco IOS XE Software, router (simulated by the Kentik training labs)",
             "switch": "Cisco NX-OS Software, switch (simulated by the Kentik training labs)"}
MEMORY = 2147483648          # 2 GiB of processor memory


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
    description)}. The engine fills the three dicts as it runs, and the answers read them when asked:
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
    m.set(SYSTEM + (2, 0), OID, SYS_OBJECT_ID)
    m.set_fn(SYSTEM + (3, 0), lambda: (TIMETICKS, ticks(time.time())))
    m.set(SYSTEM + (4, 0), OCTET_STRING, "netops@example.com")
    m.set(SYSTEM + (5, 0), OCTET_STRING, name)
    m.set(SYSTEM + (6, 0), OCTET_STRING, dev.get("site", ""))
    m.set(SYSTEM + (7, 0), INTEGER, 6 if dev["kind"] == "router" else 2)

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
        if req.version not in (0, 1) or req.community != self.community:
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
