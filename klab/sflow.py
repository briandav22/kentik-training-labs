"""sFlow version 5 (sflow.org/sflow_version_5.txt): encode, decode, and one agent per made-up device.

A device running sFlow keeps no flow cache and sends no template. It copies the start of one packet in N (here
128 bytes) and sends it at once, with N in every sample, and the collector multiplies back up. Every 20 seconds
it also sends its interface counters. Ported from Brian's vxlanlab (sflow.py, packets.py and engine.py's
Exporter), which sends sFlow to the Universal Agent the same way.

Encoded: the datagram (version 5, IPv4 agent address); flow_sample (enterprise 0, format 1) with one
sampled_header record (format 1: an Ethernet, IPv4 and TCP, UDP or ICMP header); counters_sample (format 2)
with generic interface counters (format 1).
"""
import math
import random
import socket
import struct
import time
import zlib
from typing import Dict, List, Optional, Tuple

VERSION = 5
FLOW_SAMPLE, COUNTERS_SAMPLE = 1, 2
SAMPLED_HEADER, GENERIC_IF = 1, 1
ETHERNET = 1                        # header_protocol: the header starts at the Ethernet frame
HEADER_BYTES = 128                  # what most switches copy of each sampled packet
MAX_DATAGRAM = 1400
COUNTERS_EVERY = 20.0               # seconds between interface counter samples

# One packet in N, by device: what a device carrying that much traffic might use, so that each sends a few tens
# of samples a second, about as many as its NetFlow records. The quiet lab network samples lightly, the 1 Gbps
# website link heavily. Onboarding sets the same rate on each device in the portal.
RATES = {"edge-rtr-01": 10, "core-sw-01": 10, "branch-rtr-01": 10,
         "slow-edge-01": 100, "dns-edge-01": 50, "web-edge-01": 500, "branch-edge-01": 100}

FIN, SYN, RST, PSH, ACK = 0x01, 0x02, 0x04, 0x08, 0x10


def rate(device: str) -> int:
    return RATES.get(device, 100)


def _record(fmt: int, body: bytes) -> bytes:
    return struct.pack("!II", fmt, len(body)) + body


# ------------------------------------------------------------------ the packet in a sample

def checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def ipv4(src: str, dst: str, proto: int, total_len: int, tos: int = 0, ttl: int = 64, ident: int = 0) -> bytes:
    hdr = struct.pack("!BBHHHBBH4s4s", 0x45, tos & 0xFF, total_len, ident & 0xFFFF, 0x4000, ttl, proto, 0,
                      socket.inet_aton(src), socket.inet_aton(dst))
    return hdr[:10] + struct.pack("!H", checksum(hdr)) + hdr[12:]


def l4(proto: int, sport: int, dport: int, length: int, flags: int, seq: int) -> bytes:
    """The TCP, UDP or ICMP header. Checksums stay zero: collectors don't check a sampled header."""
    if proto == 6:
        return struct.pack("!HHIIBBHHH", sport, dport, seq & 0xFFFFFFFF, (seq ^ 0x5A5A5A5A) & 0xFFFFFFFF,
                           5 << 4, flags & 0xFF, 65535, 0, 0)
    if proto == 17:
        return struct.pack("!HHHH", sport, dport, max(8, length) & 0xFFFF, 0)
    if proto == 1:
        return struct.pack("!BBHHH", 8, 0, 0, sport & 0xFFFF, dport & 0xFFFF)     # an echo request
    return b""


def neighbor_mac(ip: str) -> bytes:
    """Whoever handed the router this packet: a made-up, locally administered address."""
    return b"\x02\x00" + socket.inet_aton(ip)


def packet(r: Dict, ip_len: int, flags: int, own_mac: bytes) -> bytes:
    """The first HEADER_BYTES of one packet of flow record r, as it arrived at the router."""
    proto = r["proto"]
    hdr_len = {6: 20, 17: 8, 1: 8}.get(proto, 0)
    seq = zlib.crc32(("%s|%s|%d|%d|%d" % (r["src"], r["dst"], r["sport"], r["dport"], proto)).encode())
    frame = (own_mac + neighbor_mac(r["src"]) + struct.pack("!H", 0x0800)
             + ipv4(r["src"], r["dst"], proto, ip_len, r.get("tos", 0), 64, seq)
             + l4(proto, r["sport"], r["dport"], ip_len - 20, flags, seq))
    want = min(HEADER_BYTES, ip_len + 14)
    filler = bytes((i * 7 + 0x41) & 0xFF for i in range(max(0, want - len(frame))))
    return (frame + filler)[:want]


def packet_flags(flags: int, pkts: int, sport: int, dport: int, rng: random.Random) -> int:
    """One packet's TCP flags, from what the whole flow's flags add up to."""
    if pkts <= 1 or not flags & ACK:
        return flags                    # one packet, or a handshake that never finished: every packet alike
    k = rng.random() * pkts
    if k < 1 and flags & SYN:
        return SYN if sport > dport else SYN | ACK      # the first packet: the client's SYN or the server's answer
    if k >= pkts - 1 and flags & (FIN | RST):
        return ACK | (flags & (FIN | RST))
    return ACK | (flags & PSH) if k < pkts / 2.0 else ACK


# ------------------------------------------------------------------ samples and datagrams

def sampled_header(header: bytes, frame_length: int, stripped: int = 4) -> bytes:
    body = struct.pack("!IIII", ETHERNET, frame_length, stripped, len(header))
    return _record(SAMPLED_HEADER, body + header + b"\0" * (-len(header) % 4))


def flow_sample(seq: int, source_if: int, sampling_rate: int, sample_pool: int, drops: int,
                input_if: int, output_if: int, records: List[bytes]) -> bytes:
    body = struct.pack("!IIIIIIII", seq & 0xFFFFFFFF, source_if & 0xFFFFFF, sampling_rate, sample_pool & 0xFFFFFFFF,
                       drops, input_if, output_if, len(records))
    return _record(FLOW_SAMPLE, body + b"".join(records))


def generic_interface_counters(ifindex: int, speed: int, up: bool, in_octets: int, in_pkts: int,
                               out_octets: int, out_pkts: int) -> bytes:
    # ifIndex, ifType 6 (Ethernet), ifSpeed, full duplex, status (bit 0 admin up, bit 1 operationally up)
    body = struct.pack("!IIQII", ifindex, 6, speed, 1, 3 if up else 1)
    body += struct.pack("!QIIIIII", in_octets & 0xFFFFFFFFFFFFFFFF, in_pkts & 0xFFFFFFFF, 0, 0, 0, 0, 0)
    body += struct.pack("!QIIIIII", out_octets & 0xFFFFFFFFFFFFFFFF, out_pkts & 0xFFFFFFFF, 0, 0, 0, 0, 0)
    return _record(GENERIC_IF, body)        # the last 0 above is ifPromiscuousMode


def counters_sample(seq: int, source_if: int, records: List[bytes]) -> bytes:
    body = struct.pack("!III", seq & 0xFFFFFFFF, source_if & 0xFFFFFF, len(records))
    return _record(COUNTERS_SAMPLE, body + b"".join(records))


def datagram(agent_ip: str, seq: int, uptime_ms: int, samples: List[bytes], sub_agent: int = 0) -> bytes:
    return struct.pack("!II4sIIII", VERSION, 1, socket.inet_aton(agent_ip), sub_agent, seq & 0xFFFFFFFF,
                       uptime_ms & 0xFFFFFFFF, len(samples)) + b"".join(samples)


def poisson(lam: float, rng: random.Random) -> int:
    """How many of a flow's packets the device happens to sample: on average lam, sometimes more, often none."""
    if lam <= 0:
        return 0
    if lam > 30:
        return max(0, int(round(rng.gauss(lam, math.sqrt(lam)))))
    limit, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= limit:
            return k
        k += 1


# ------------------------------------------------------------------ decoding, for lab.py listen and the tests

def is_sflow(pkt: bytes) -> bool:
    return len(pkt) >= 28 and struct.unpack("!I", pkt[:4])[0] == VERSION


def decode(pkt: bytes) -> Dict:
    """One datagram: the agent, and its samples. Raises ValueError for anything that isn't sFlow v5 over IPv4."""
    if not is_sflow(pkt) or struct.unpack("!I", pkt[4:8])[0] != 1:
        raise ValueError("not sFlow v5")
    agent = socket.inet_ntoa(pkt[8:12])
    sub_agent, seq, uptime, n = struct.unpack("!IIII", pkt[12:28])
    off, samples = 28, []
    for _ in range(n):
        fmt, length = struct.unpack("!II", pkt[off:off + 8])
        body = pkt[off + 8:off + 8 + length]
        off += 8 + length
        if fmt == FLOW_SAMPLE:
            samples.append(_decode_flow(body))
        elif fmt == COUNTERS_SAMPLE:
            samples.append(_decode_counters(body))
    return {"agent": agent, "sub_agent": sub_agent, "seq": seq, "uptime": uptime, "samples": samples}


def _decode_flow(body: bytes) -> Dict:
    seq, source, rate_, pool, drops, in_if, out_if, n = struct.unpack("!IIIIIIII", body[:32])
    s = {"type": "flow", "seq": seq, "source_id": source, "rate": rate_, "pool": pool, "drops": drops,
         "in_if": in_if, "out_if": out_if}
    off = 32
    for _ in range(n):
        fmt, length = struct.unpack("!II", body[off:off + 8])
        rec = body[off + 8:off + 8 + length]
        off += 8 + length
        if fmt == SAMPLED_HEADER:
            _, s["frame_length"], s["stripped"], hlen = struct.unpack("!IIII", rec[:16])
            s.update(decode_packet(rec[16:16 + hlen]))
    return s


def decode_packet(data: bytes) -> Dict:
    out = {}
    if len(data) < 34 or struct.unpack("!H", data[12:14])[0] != 0x0800:
        return out
    ip = data[14:]
    ihl = (ip[0] & 0x0F) * 4
    out.update(ip_len=struct.unpack("!H", ip[2:4])[0], tos=ip[1], proto=ip[9],
               src=socket.inet_ntoa(ip[12:16]), dst=socket.inet_ntoa(ip[16:20]))
    if out["proto"] in (6, 17) and len(ip) >= ihl + 4:
        out["sport"], out["dport"] = struct.unpack("!HH", ip[ihl:ihl + 4])
        if out["proto"] == 6 and len(ip) >= ihl + 14:
            out["flags"] = ip[ihl + 13]
    return out


def _decode_counters(body: bytes) -> Dict:
    seq, source, n = struct.unpack("!III", body[:12])
    s = {"type": "counters", "seq": seq, "source_id": source, "interfaces": []}
    off = 12
    for _ in range(n):
        fmt, length = struct.unpack("!II", body[off:off + 8])
        rec = body[off + 8:off + 8 + length]
        off += 8 + length
        if fmt == GENERIC_IF:
            ifindex, _, speed, _, status = struct.unpack("!IIQII", rec[:24])
            in_oct, in_pkts = struct.unpack("!QI", rec[24:36])
            out_oct, out_pkts = struct.unpack("!QI", rec[56:68])
            s["interfaces"].append({"ifindex": ifindex, "speed": speed, "up": status == 3, "in_octets": in_oct,
                                    "in_pkts": in_pkts, "out_octets": out_oct, "out_pkts": out_pkts})
    return s


# ------------------------------------------------------------------ one device's sFlow agent

class Exporter:
    """One made-up device sending sFlow: its own UDP socket, bound to the address it sends from, which is also
    the agent address in every datagram. send() takes the same flow records as the NetFlow exporter."""

    def __init__(self, name: str, ip: Optional[str], agent_ip: str, sampling_rate: int,
                 own_mac=None, rng: Optional[random.Random] = None):
        self.name, self.ip, self.agent_ip, self.rate = name, ip, agent_ip, max(1, int(sampling_rate))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if ip:
            self.sock.bind((ip, 0))     # fails if the loopback alias is missing
        self.boot = time.time() - 86400
        self.rng = rng or random.Random()
        self.own_mac = own_mac or (lambda idx: b"\x00\x1e\x7a\x00\x00" + bytes([idx & 0xFF]))
        self.seq = 0                    # datagrams
        self.flow_seq, self.pool, self.counter_seq = {}, {}, {}
        self.last_counters = 0.0
        self.sent_flows = 0             # flow samples sent, so stats can count them as the NetFlow exporter does
        self.sent_datagrams = 0
        self.estimate_bits = 0          # what the collector will reckon from the last send: samples times rate

    def samples(self, records: List[Dict]) -> List[bytes]:
        """Sample one interval's flow records, one packet in rate, the way a switch's sFlow agent would."""
        out, bits = [], 0
        for r in records:
            src_if = r["in_if"] or r["out_if"]
            self.pool[src_if] = self.pool.get(src_if, 0) + r["pkts"]
            k = poisson(r["pkts"] / float(self.rate), self.rng)
            if not k:
                continue
            ip_len = max(28 if r["proto"] != 6 else 40, min(1500, r["bytes"] // max(1, r["pkts"])))
            for _ in range(k):
                flags = packet_flags(r["flags"], r["pkts"], r["sport"], r["dport"], self.rng) if r["proto"] == 6 else 0
                hdr = packet(r, ip_len, flags, self.own_mac(src_if))
                seq = self.flow_seq.get(src_if, 0) + 1
                self.flow_seq[src_if] = seq
                out.append(flow_sample(seq, src_if, self.rate, self.pool[src_if], 0, r["in_if"], r["out_if"],
                                       [sampled_header(hdr, ip_len + 18)]))
                bits += 8 * ip_len * self.rate
        self.estimate_bits = bits
        return out

    def counters(self, ifs: Dict[int, Tuple[int, bool, List[int]]]) -> List[bytes]:
        """One counter sample per interface: ifIndex -> (speed, up, [in octets, in packets, out octets, out packets])."""
        out = []
        for idx, (speed, up, c) in sorted(ifs.items()):
            seq = self.counter_seq.get(idx, 0) + 1
            self.counter_seq[idx] = seq
            out.append(counters_sample(seq, idx, [generic_interface_counters(idx, speed, up, c[0], c[1], c[2], c[3])]))
        return out

    def datagrams(self, samples: List[bytes], now: float) -> List[bytes]:
        out, batch, size = [], [], 28
        for s in samples:
            if batch and size + len(s) > MAX_DATAGRAM:
                out.append(self._datagram(batch, now))
                batch, size = [], 28
            batch.append(s)
            size += len(s)
        if batch:
            out.append(self._datagram(batch, now))
        return out

    def _datagram(self, samples: List[bytes], now: float) -> bytes:
        self.seq += 1
        return datagram(self.agent_ip, self.seq, int((now - self.boot) * 1000), samples)

    def send(self, records: List[Dict], now: float, collector: Tuple[str, int], ifs=None) -> None:
        """Sample the records and send them; every COUNTERS_EVERY seconds, the interface counters too (ifs: as
        counters() takes them, or None)."""
        flows = self.samples(records)
        extra = []
        if ifs and now - self.last_counters >= COUNTERS_EVERY:
            extra = self.counters(ifs)
            self.last_counters = now
        for d in self.datagrams(flows + extra, now):
            try:
                self.sock.sendto(d, collector)
            except OSError:
                pass                    # nothing listening, or a firewall said no: a real switch wouldn't notice either
            self.sent_datagrams += 1
        self.sent_flows += len(flows)

    def close(self) -> None:
        self.sock.close()
