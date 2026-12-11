"""Case 2, the DNS alert site: the blast radius story, on the site's one router.

Brian, Dec 11, 2026: case 2 became his blast radius lab (presentation-hub, labs/blast-radius-lab). A finance laptop
asks for a known bad name and the DNS security policy blocks it. That block is the alert. The questions after it are
answered from flow: did the laptop reach a critical server, did it upload anything to the cloud, which other hosts
did it reach, and what was it doing before the block?

Ported from blast_radius_lab.py with the same hosts, servers, sizes and rates, and two changes for the course:
- One router, dns-edge-01 (10.12.0.1), sees everything, so the site keeps one device and every conversation is
  counted once. The original has three routers, each exporting the flows that cross it.
- The phases run on the site's half-hourly clock instead of a console: the block happens at :10 and :40, the ten
  minutes before each block are the beacon, the ten after it the scan, the file share copy and the upload, and
  the last ten the quarantine.

Two outside addresses are real, on purpose (the presenter's picks): the C2 (143.255.14.147) is on the threat lists
Kentik uses, and the S3 address (52.217.94.208) is in AWS's S3 range, so Kentik's own enrichment names them. The lab
never connects to either: they only appear in flow records sent to the student's own agent.
"""
import ipaddress
import math
import random
from typing import Dict, List

from .netflow import rec

P0 = "10.42.7.23"           # the finance laptop whose lookup was blocked
HR_HOST = "10.42.9.12"      # reached over SMB; starts beaconing too
ENG_HOST = "10.42.12.30"    # reached over SMB; no beacon
BAD_NAME = "update-check[.]top"   # the blocked name, defanged. It never appears in flow, only in the ticket.

DC01, DNS, FS01 = "10.22.1.10", "10.22.1.53", "10.22.1.20"
PAYDB = "10.32.8.40"
SAAS = "198.51.100.40"         # the CRM app every site uses (the enrichment lab names it)
C2 = "143.255.14.147"          # real: on the threat lists Kentik uses
S3 = "52.217.94.208"           # real: in AWS's S3 range

PEERS = {"dns": DNS, "dc01": DC01, "fs01": FS01, "paydb": PAYDB, "saas": SAAS, "s3": S3, "c2": C2,
         "hr_host": HR_HOST, "eng_host": ENG_HOST}

# dns-edge-01's interfaces (the site's "ifs" in sites.py uses the same numbers)
IF_NET, IF_FIN, IF_HR, IF_ENG, IF_SRV, IF_DB = 1, 2, 3, 4, 5, 6

# group -> label, subnet, host count, offsets that must be present, ifIndex on dns-edge-01
GROUPS = {
    "finance": ("finance VLAN", "10.42.7.0/24", 18, [23], IF_FIN),
    "hr": ("HR VLAN", "10.42.9.0/24", 10, [12], IF_HR),
    "eng": ("eng VLAN", "10.42.12.0/24", 20, [30], IF_ENG),
}
SERVERS = "10.22.1.0/24"
DATABASES = "10.32.8.0/24"

SYN, ACK, PSH, FIN = 0x02, 0x10, 0x08, 0x01
FULL = SYN | ACK | PSH | FIN
TCP, UDP = 6, 17


def _sz(rng, size):
    """What one conversation weighs: (fwd packets, fwd bytes, rev packets, rev bytes)."""
    u, r = rng.uniform, rng.randint
    if size == "dns":
        return 1, r(60, 80), 1, r(120, 260)
    if size == "dns_blocked":
        return 1, r(70, 80), 1, r(130, 150)
    if size == "web":
        fp, rp = r(10, 40), r(20, 200)
        return fp, fp * r(80, 200), rp, rp * r(1200, 1400)
    if size == "ldap":
        fp, rp = r(4, 10), r(4, 12)
        return fp, fp * r(100, 300), rp, rp * r(200, 900)
    if size == "smb":
        fp, rp = r(10, 60), r(20, 300)
        return fp, fp * r(100, 300), rp, rp * r(1000, 1400)
    if size == "s3_backup":                       # eng hosts' normal uploads, 0.3 to 2 MB
        fp, rp = r(200, 1500), r(50, 300)
        return fp, fp * 1400, rp, rp * 60
    if size == "beacon":                          # a short TLS check-in
        fp, rp = r(6, 9), r(5, 7)
        return fp, r(900, 1500), rp, r(700, 1300)
    if size == "smb_push":                        # an SMB session that writes a few hundred KB to the target
        fp, rp = r(200, 500), r(100, 200)
        return fp, fp * 1300, rp, rp * 80
    if size == "bulk_read":                       # 6 to 11 MB read from the file share per 5 s
        b = int(u(6e6, 11e6))
        rp = b // 1400
        return rp // 2, (rp // 2) * 52, rp, b
    if size == "bulk_up":                         # 5 to 10 MB sent to S3 per 5 s
        b = int(u(5e6, 10e6))
        fp = b // 1400
        return fp, b, fp // 2, (fp // 2) * 52
    if size == "probe":                           # SYN and one retransmit
        return 2, 120, 0, 0
    raise ValueError(size)


# Activities: (who, peer, proto, dst port, kind, every, size)
#   who   "all", a group name, or one host
#   kind  "tcp" a full session, "udp" request and reply, "syn" no reply, "beacon" once a minute,
#         "scan" one new address per `every` seconds across the HR and eng VLANs
#   every mean seconds between conversations, per host
NORMAL = [
    ("all", "dns", UDP, 53, "udp", 10, "dns"),
    ("all", "saas", TCP, 443, "tcp", 20, "web"),
    ("all", "dc01", TCP, 389, "tcp", 60, "ldap"),
    ("all", "dc01", TCP, 88, "tcp", 120, "ldap"),
    ("finance", "fs01", TCP, 445, "tcp", 30, "smb"),
    ("hr", "fs01", TCP, 445, "tcp", 60, "smb"),
    ("eng", "s3", TCP, 443, "tcp", 90, "s3_backup"),
]
BEACON = [
    (P0, "c2", TCP, 443, "beacon", 60, "beacon"),       # by address: there's no lookup for DNS to see
    (P0, "dc01", TCP, 389, "tcp", 1.0, "ldap"),         # a directory sweep
]
BLOCKED = [
    (P0, "c2", TCP, 443, "beacon", 60, "beacon"),
    (P0, "dns", UDP, 53, "udp", 0.5, "dns_blocked"),    # retries of the blocked name
    (P0, "scan", TCP, 445, "scan", 1.0, "probe"),
    (P0, "hr_host", TCP, 445, "tcp", 20, "smb_push"),
    (P0, "eng_host", TCP, 445, "tcp", 30, "smb_push"),
    (P0, "fs01", TCP, 445, "tcp", 5, "bulk_read"),
    (P0, "s3", TCP, 443, "tcp", 5, "bulk_up"),
    (P0, "paydb", TCP, 1433, "syn", 15, "probe"),
    (HR_HOST, "c2", TCP, 443, "beacon", 60, "beacon"),
]
PHASES = {"normal": NORMAL, "beacon": NORMAL + BEACON, "blocked": NORMAL + BLOCKED, "contained": NORMAL}
QUARANTINED = {"contained": {P0, HR_HOST}}
BEACON_OFFSET = {P0: 0.0, HR_HOST: 23.0}   # seconds past the minute each host checks in


def phase(age, event=600, cycle=1800):
    """The phase at `age` seconds after the block: the trouble window, then quarantine, then the beacon that leads
    up to the next block."""
    if age < event:
        return "blocked"
    if age < 2 * event and 2 * event < cycle:
        return "contained"
    return "beacon"


def hosts(group):
    """The group's host addresses: its required offsets, then a fixed pseudo-random fill."""
    _, subnet, count, must, _ = GROUPS[group]
    net = ipaddress.ip_network(subnet)
    rng = random.Random(subnet + group)
    offs = list(must)
    pool = [o for o in range(10, 250) if o not in offs]
    rng.shuffle(pool)
    offs += pool[:count - len(offs)]
    return [str(net.network_address + o) for o in sorted(offs)]


ALL_HOSTS = [h for g in ("finance", "hr", "eng") for h in hosts(g)]

# The scan walks every address in the HR and eng /24s, interleaved, one a second.
SCAN_TARGETS = [str(ipaddress.ip_network(GROUPS[g][1]).network_address + i) for i in range(1, 255)
                for g in ("hr", "eng")]


def who(spec):
    if spec == "all":
        return ALL_HOSTS
    if spec in GROUPS:
        return hosts(spec)
    return [spec]


def ifindex(ip):
    """dns-edge-01's interface toward an address."""
    a = ipaddress.ip_address(ip)
    for _, subnet, _, _, ifx in GROUPS.values():
        if a in ipaddress.ip_network(subnet):
            return ifx
    if a in ipaddress.ip_network(SERVERS):
        return IF_SRV
    if a in ipaddress.ip_network(DATABASES):
        return IF_DB
    return IF_NET


def conversation(src, dst, proto, dport, kind, size, now, rng, interval=5.0):
    """The flow records dns-edge-01 exports for one conversation."""
    sport = rng.randint(49152, 65535)
    fp, fb, rp, rb = _sz(rng, size)
    i, o = ifindex(src), ifindex(dst)
    if kind in ("syn", "scan") and dst not in (HR_HOST, ENG_HOST):
        return [rec(src, dst, sport, dport, proto, SYN, i, o, fp, fb, now - 3, now)]
    if kind == "scan":   # the two hosts that answer: a short completed handshake
        fp, fb, rp, rb = 3, 172, 2, 120
    start = now - (interval if size.startswith("bulk") else rng.uniform(0.2, min(4.0, interval)))
    flags = 0 if proto == UDP else FULL
    return [rec(src, dst, sport, dport, proto, flags, i, o, fp, fb, start, now),
            rec(dst, src, dport, sport, proto, flags, o, i, rp, rb, start, now)]


def _count(expected, rng):
    n = int(expected)
    return n + (1 if rng.random() < expected - n else 0)


def generate(name, interval, now, rng):
    """All of the site's flow records for one round of `interval` seconds ending at `now`, in phase `name`."""
    out = []   # type: List[Dict]
    skip = QUARANTINED.get(name, set())
    for spec, peer, proto, dport, kind, every, size in PHASES[name]:
        for h in who(spec):
            if h in skip:
                continue
            if kind == "beacon":
                off = BEACON_OFFSET.get(h, 0.0)
                n = math.floor((now - off) / every) - math.floor((now - interval - off) / every)
                for _ in range(int(n)):
                    out += conversation(h, PEERS[peer], proto, dport, kind, size, now, rng, interval)
            elif kind == "scan":
                for t in range(int(math.floor((now - interval) / every)) + 1, int(math.floor(now / every)) + 1):
                    out += conversation(h, SCAN_TARGETS[t % len(SCAN_TARGETS)], proto, dport, kind, size, now, rng,
                                        interval)
            else:
                for _ in range(_count(interval / every, rng)):
                    out += conversation(h, PEERS[peer], proto, dport, kind, size, now, rng, interval)
    return out
