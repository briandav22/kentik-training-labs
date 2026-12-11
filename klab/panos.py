"""NetFlow v9 the way a Palo Alto Networks firewall (PAN-OS) sends it: the Grid offline site's firewall, dc-fw-01.

Ported from Brian's grid lab (presentation-hub, labs/grid-lab, from webinarlabs), which matched it to a capture of a
real PAN-OS firewall, byte for byte for the templates:

- All eight PAN-OS templates (256 to 263) go out together in their own packet, one template per flowset, in the order
  the firewall sends them: 740 bytes of payload. The records use 257, "IPv4 Enterprise".
- 257 has 20 fields and 155 bytes per record. IN_BYTES is 8 bytes and INPUT_SNMP and OUTPUT_SNMP are 4, longer than
  the defaults on Palo's NetFlow Templates page. It carries flowId (148), firewallEvent (233), the enterprise number
  25461 (346), App-ID (56701, 32 bytes) and User-ID (56702, 64 bytes), NUL-padded.
- Every data record is its own flowset (id 257, length 159), no padding, as many as fit in 1,400 bytes. The header's
  source ID is 1 and its sequence number counts export packets.
- The template packet goes out first, then after every 20 data packets or 30 minutes (PAN-OS profile defaults).

Kentik reads these into its Palo Alto dimensions when the device's type is Palo Alto Networks Firewall (subtype
paloalto, set by onboarding): Firewall Event, Application ID, User ID.

netflow.decode() reads these packets too (lab.py listen), since 257 has every field it looks for.
"""
import socket
import struct
import time
from typing import Dict, List, Optional, Tuple

ENTERPRISE = 25461
SOURCE_ID = 1

# firewallEvent (IE 233) values, as PAN-OS documents them
CREATED, DELETED, DENIED, ALERT, UPDATED = 1, 2, 3, 4, 5
EVENTS = {0: "-", 1: "created", 2: "deleted", 3: "denied", 4: "alert", 5: "update"}

_BASE4 = [(1, 8), (2, 4), (4, 1), (5, 1), (6, 1), (7, 2), (8, 4), (10, 4), (11, 2), (12, 4), (14, 4),
          (21, 4), (22, 4), (32, 2), (61, 1), (148, 8), (233, 1)]
_BASE6 = [(27, 16) if t == 8 else (28, 16) if t == 12 else (t, l) for t, l in _BASE4]
_NAT4 = [(225, 4), (226, 4), (227, 2), (228, 2)]
_NAT6 = [(281, 16), (282, 16), (227, 2), (228, 2)]
_ENT = [(346, 4), (56701, 32), (56702, 64)]
# template id -> fields, in the order the firewall sends them
TEMPLATES = [(256, _BASE4), (260, _BASE4 + _NAT4), (258, _BASE6), (262, _BASE6 + _NAT6), (257, _BASE4 + _ENT),
             (261, _BASE4 + _NAT4 + _ENT), (259, _BASE6 + _ENT), (263, _BASE6 + _NAT6 + _ENT)]
TEMPLATE_ID = 257
FIELDS = dict(TEMPLATES)[TEMPLATE_ID]
REC_FMT = "!QIBBBH4sIH4sIIIHBQBI32s64s"
REC_LEN = struct.calcsize(REC_FMT)      # 155
assert REC_LEN == sum(l for _, l in FIELDS)
MAX_PAYLOAD = 1400


def _s(text: str, n: int) -> bytes:
    return text.encode("ascii", "replace")[:n].ljust(n, b"\0")


def _header(count: int, seq: int, boot: float, now: float, source_id: int) -> bytes:
    up = max(0, int((now - boot) * 1000)) & 0xFFFFFFFF
    return struct.pack("!HHIIII", 9, count, up, int(now), seq, source_id)


def template_packet(seq: int, boot: float, now: float, source_id: int = SOURCE_ID) -> bytes:
    """All eight templates, one per flowset."""
    sets = b""
    for tid, fields in TEMPLATES:
        body = struct.pack("!HH", tid, len(fields)) + b"".join(struct.pack("!HH", t, l) for t, l in fields)
        sets += struct.pack("!HH", 0, 4 + len(body)) + body
    return _header(len(TEMPLATES), seq, boot, now, source_id) + sets


def record_flowset(r: Dict, boot: float) -> bytes:
    def up(x):
        return max(0, int((x - boot) * 1000)) & 0xFFFFFFFF
    body = struct.pack(REC_FMT, r["bytes"], r["pkts"], r["proto"], r.get("tos", 0), r["flags"], r["sport"],
                       socket.inet_aton(r["src"]), r["in_if"], r["dport"], socket.inet_aton(r["dst"]), r["out_if"],
                       up(r["last"]), up(r["first"]), 0, 0, r["flow_id"], r["event"], ENTERPRISE,
                       _s(r.get("app", ""), 32), _s(r.get("user", ""), 64))
    return struct.pack("!HH", TEMPLATE_ID, 4 + len(body)) + body


def data_packets(records: List[Dict], seq: int, boot: float, now: float, source_id: int = SOURCE_ID) -> List[bytes]:
    """One flowset per record, as many as fit in MAX_PAYLOAD bytes."""
    out, sets, n = [], b"", 0
    for r in records:
        fs = record_flowset(r, boot)
        if n and 20 + len(sets) + len(fs) > MAX_PAYLOAD:
            out.append(_header(n, seq + len(out), boot, now, source_id) + sets)
            sets, n = b"", 0
        sets += fs
        n += 1
    if n:
        out.append(_header(n, seq + len(out), boot, now, source_id) + sets)
    return out


def decode(pkt: bytes, templates: Dict) -> List[Dict]:
    """The firewall's records with every field, by name (App-ID and User-ID as text). For tests and lab.py listen."""
    sid = struct.unpack("!I", pkt[16:20])[0]
    out, off = [], 20
    while off + 4 <= len(pkt):
        fid, ln = struct.unpack("!HH", pkt[off:off + 4])
        if ln < 4:
            break
        body = pkt[off + 4:off + ln]
        if fid == 0:
            p = 0
            while p + 4 <= len(body):
                tid, n = struct.unpack("!HH", body[p:p + 4])
                templates[(sid, tid)] = [struct.unpack("!HH", body[p + 4 + 4 * i:p + 8 + 4 * i]) for i in range(n)]
                p += 4 + 4 * n
        elif fid == TEMPLATE_ID and (sid, fid) in templates:
            v = struct.unpack(REC_FMT, body[:REC_LEN])
            out.append({"bytes": v[0], "pkts": v[1], "proto": v[2], "flags": v[4], "sport": v[5],
                        "src": socket.inet_ntoa(v[6]), "in_if": v[7], "dport": v[8], "dst": socket.inet_ntoa(v[9]),
                        "out_if": v[10], "flow_id": v[15], "event": v[16], "pen": v[17],
                        "app": v[18].rstrip(b"\0").decode("ascii"), "user": v[19].rstrip(b"\0").decode("ascii")})
        off += ln
    return out


class Exporter(object):
    """The firewall: its own UDP socket, bound to the address it sends from, with the same send() as netflow's."""

    def __init__(self, name: str, ip: Optional[str], template_packets: int = 20, template_minutes: float = 30.0):
        self.name, self.ip = name, ip
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if ip:
            self.sock.bind((ip, 0))
        self.boot = time.time() - 86400 * 3
        self.seq = 0
        self.last_template = None
        self.since_template = 0
        self.template_packets, self.template_seconds = template_packets, template_minutes * 60
        self.sent_flows = 0

    def _due(self, now: float) -> bool:
        if self.last_template is None or now - self.last_template >= self.template_seconds:
            return True
        return bool(self.template_packets) and self.since_template >= self.template_packets

    def _put(self, pkt: bytes, collector: Tuple[str, int]) -> None:
        try:
            self.sock.sendto(pkt, collector)
        except OSError:
            pass                        # nothing listening: a real firewall wouldn't notice either

    def send(self, records: List[Dict], now: float, collector: Tuple[str, int]) -> None:
        if self._due(now):
            self._put(template_packet(self.seq, self.boot, now), collector)
            self.seq += 1
            self.last_template, self.since_template = now, 0
        for pkt in data_packets(records, self.seq, self.boot, now):
            if self._due(now):
                self._put(template_packet(self.seq, self.boot, now), collector)
                self.seq += 1
                self.last_template, self.since_template = now, 0
            pkt = pkt[:12] + struct.pack("!I", self.seq) + pkt[16:]
            self._put(pkt, collector)
            self.seq += 1
            self.since_template += 1
            self.sent_flows += struct.unpack("!H", pkt[2:4])[0]

    def close(self) -> None:
        self.sock.close()
