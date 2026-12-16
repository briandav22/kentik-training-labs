"""The sites: one device each, everyday traffic all day, and each site's problem on a half-hourly cycle.

Brian, Dec 4, 2026: a new portal takes 15 to 20 minutes to fill, so the class sets everything up first and comes
back to it. `lab.py up` starts the sites with the lab network and adds them to the student's portal. Each site is
one use case, so in Data Explorer you filter on the site. Three carry the stories of the cases the course used to
start on demand (the internet is crawling, one DNS alert, under attack); the fourth is new (the branch keeps
dropping), and it is the one that needs flow, SNMP, syslog and traps together.

A site's name is its symptom, never its cause, like a ticket. Its problem runs for ten minutes in every thirty, on
the clock (CYCLE, EVENT, and each site's offset: Slow internet at :00 and :30, DNS alert at :10 and :40, Website
down at :20 and :50, Branch outage at :15 and :45, Grid offline at :25 and :55), so whenever the room comes back, the last hour shows a normal
stretch and the problem side by side. Opening the site's lab (lab.py start 6, 7, 8 or 12) starts its problem now.

Each site is one of the course's cases, and its addresses say which: 10.11 is case 1 (Slow internet), 10.12 case 2
(DNS alert, whose router is 10.12.0.1; its hosts keep the blast radius lab's addresses, 10.42, 10.22 and 10.32),
10.13 case 3 (Website down), 10.14 case 4 (Branch outage), and 10.15 the Grid offline lab, whose one device is a Palo
Alto firewall sending PAN-OS NetFlow (grid.py, panos.py; its hosts keep the grid lab's 10.70, 10.80 and 10.20). Addresses are illustrative: RFC 1918 inside,
documentation ranges outside, except three real ones on purpose: case 1's updates (Microsoft) and case 2's C2 and
S3, so Kentik's own enrichment has something to name.

Every internet link is described `Transit: <provider>, <speed>` (Brian, Dec 14, 2026), one naming scheme across
the customer, so the interface classification rule students write in the enrichment break marks each one Transit,
External, with its provider. The seventh site, Duplication (dup.py), has three devices instead of one and no
trouble: the same traffic all day, exported by every device on its path, for lab 14.
"""
import ipaddress
import random
from collections import OrderedDict
from typing import Dict, List, Optional, Tuple

from . import blast, dup, grid, site
from .netflow import rec

CYCLE = 1800          # each site's problem comes back every half hour
EVENT = 600           # and lasts ten minutes
LAB_SITE = "Lab network"      # the site the labs' own three devices go in

SYN, ACK, PSH, FIN = 0x02, 0x10, 0x08, 0x01
FULL = SYN | ACK | PSH | FIN
G, M = 1000000000, 1000000

# Everyday services: (label, address, port, protocol, weight, bytes up, bytes down, path).
# Bytes are for a typical conversation; each one varies around them.
_SAAS = [
    ("video calls", "203.0.113.21", 443, 6, 10, 400000, 2400000, "wan"),
    ("CRM app", "198.51.100.40", 443, 6, 20, 30000, 320000, "wan"),   # the Lab network's CRM too: one custom app rule
    ("web", "203.0.113.11", 443, 6, 30, 20000, 450000, "wan"),
    ("DNS resolver", "198.51.100.55", 53, 17, 30, 70, 140, "wan"),
    ("software updates", "13.64.0.221", 443, 6, 2, 6000, 1500000, "wan"),
]

SITES = [   # type: List[Dict]
    {"id": "slow", "name": "Slow internet", "lab": 6, "device": "slow-edge-01", "ip": "10.11.0.1", "offset": 0,
     "story": "The office's internet link fills up and every page crawls.",
     "answer": "Nearly every user pulls software updates from 13.64.0.221 (Microsoft) at once, filling the 100 Mbps internet "
               "link (Gi0/0/0) for ten minutes. Spread or cache the updates.",
     "ifs": OrderedDict([(1, ("GigabitEthernet0/0/0", 100 * M, "Transit: ISP-A, 100 Mbps")),
                         (2, ("GigabitEthernet0/0/1", 1 * G, "LAN: office users"))]),
     "lan": 2, "wan": 1, "users": ("10.11.20.0/24", 40), "rate": 5.0, "services": _SAAS},
    # Brian, Dec 11, 2026: the blast radius story (klab/blast.py), on this one router.
    {"id": "dns", "name": "DNS alert", "lab": 7, "device": "dns-edge-01", "ip": "10.12.0.1", "offset": 600,
     "story": "DNS security blocked one laptop's lookup of a known bad name.",
     "answer": "Before each block, 10.42.7.23 calls 143.255.14.147 on 443 once a minute by address and sweeps dc01 "
               "with LDAP. After it: it scans the HR and eng VLANs on 445 (10.42.9.12 and 10.42.12.30 answer), reads "
               "about 100 MB a minute from fs01 and sends about 90 MB a minute to S3 (52.217.94.208), tries "
               "payments-db on 1433 with no reply, and 10.42.9.12 starts calling 143.255.14.147 too.",
     "ifs": OrderedDict([(1, ("GigabitEthernet0/0/0", 1 * G, "Transit: ISP-A, 1 Gbps")),
                         (2, ("GigabitEthernet0/0/1", 1 * G, "Finance VLAN 10.42.7.0/24")),
                         (3, ("GigabitEthernet0/0/2", 1 * G, "HR VLAN 10.42.9.0/24")),
                         (4, ("GigabitEthernet0/0/3", 1 * G, "Eng VLAN 10.42.12.0/24")),
                         (5, ("GigabitEthernet0/0/4", 1 * G, "Servers 10.22.1.0/24")),
                         (6, ("GigabitEthernet0/0/5", 1 * G, "Databases 10.32.8.0/24"))]),
     "lan": 2, "wan": 1, "users": ("10.42.7.0/24", 18, (23,)), "services": []},
    {"id": "web", "name": "Website down", "lab": 8, "device": "web-edge-01", "ip": "10.13.0.1", "offset": 1200,
     "story": "The public website stops answering.",
     "answer": "A UDP flood from source port 53 (a DNS reflection pattern) from hundreds of outside addresses at web-01 "
               "(10.13.60.10), about 880 Mbps on the 1 Gbps internet link; customers get no replies.",
     "ifs": OrderedDict([(1, ("GigabitEthernet0/0/0", 1 * G, "Transit: ISP-B, 1 Gbps")),
                         (2, ("GigabitEthernet0/0/1", 1 * G, "DMZ: web servers")),
                         (3, ("GigabitEthernet0/0/2", 1 * G, "LAN: users"))]),
     "lan": 3, "wan": 1, "dmz": 2, "users": ("10.13.20.0/24", 20), "rate": 2.0, "inbound": 12.0,
     "services": [s for s in _SAAS if s[0] != "software updates"]},
    {"id": "branch", "name": "Branch outage", "lab": 12, "device": "branch-edge-01", "ip": "10.14.0.1", "offset": 900,
     "story": "Branch users lose the network for a minute, then everything crawls.",
     "answer": "The main WAN link (Gi0/0/0, MPLS, 100 Mbps) goes down for ten minutes: one minute with no traffic, then "
               "it all moves to the 20 Mbps LTE backup (Gi0/0/1), which runs full. Syslog and traps mark both changes; "
               "NMS shows the link down and the backup at about 97%.",
     "ifs": OrderedDict([(1, ("GigabitEthernet0/0/0", 100 * M, "WAN primary: MPLS, 100 Mbps")),
                         (2, ("GigabitEthernet0/0/1", 20 * M, "WAN backup: LTE, 20 Mbps")),
                         (3, ("GigabitEthernet0/0/2", 1 * G, "LAN: branch users"))]),
     "lan": 3, "wan": 1, "backup": 2, "users": ("10.14.20.0/24", 25), "rate": 10.0,
     "services": [s for s in _SAAS if s[0] != "software updates"] + [
         ("ERP app, in the data center", "10.20.60.25", 8443, 6, 25, 20000, 300000, "wan")]},
    # Brian, Dec 11, 2026: his grid lab (klab/grid.py), one Palo Alto firewall that sends PAN-OS NetFlow, for the
    # lesson on what vendors add to flow records. Its trouble is solved with Firewall Event.
    {"id": "grid", "name": "Grid offline", "lab": 13, "device": "dc-fw-01", "ip": "10.15.0.1", "offset": 1500,
     "kind": "paloalto",
     "story": "The Sydney grid member keeps dropping off the Infoblox grid.",
     "answer": "When Sydney moves to the new SD-WAN circuit (ethernet1/4, zone apac-sdwan), dc-fw-01 denies the grid member "
               "10.70.1.10 on UDP 1194 and 2114 to the Grid Master 10.20.1.5 (Firewall Event: denied). The office's "
               "rule has the new zone; the grid rule only has apac-wan. Add apac-sdwan to the grid rule.",
     "ifs": OrderedDict([(1, ("ethernet1/1", 10 * G, "Trust: data center core")),
                         (2, ("ethernet1/2", 1 * G, "EMEA WAN, zone emea-wan")),
                         (3, ("ethernet1/3", 1 * G, "APAC MPLS, zone apac-wan")),
                         (4, ("ethernet1/4", 1 * G, "APAC SD-WAN, zone apac-sdwan"))]),
     "lan": 1, "wan": 3, "users": ("10.70.20.0/24", 18), "services": []},
]
BY_ID = OrderedDict((s["id"], s) for s in SITES)

# The cast. Inside addresses are the sites' own; the outside ones are from the documentation ranges.
UPDATE_SERVER = "13.64.0.221"         # Slow internet: where the big download comes from. A real Microsoft address,
                                      # not a documentation one (Brian, Dec 11, 2026), so Kentik's own enrichment
                                      # names it: Source ASN, Source Public Cloud Provider and Service.
WEB_SERVER = "10.13.60.10"            # Website down: web-01, the public website
TRAIL_LAPTOP = blast.P0                # DNS alert: the laptop whose lookup was blocked
BAD_HOST = blast.C2                   # DNS alert: the outside address it calls (real, on threat lists)
BAD_DOMAIN = blast.BAD_NAME
_OUTSIDE = ["192.0.2.%d", "198.51.100.%d", "203.0.113.%d"]
_KNOWN = {s[1] for s in _SAAS} | {blast.C2, blast.S3}     # the attack and the customers never borrow a known address
_TRANSIT = set()        # the internet links' addresses, filled in on first use

# The labs' own three devices answer SNMP too. Their interface speeds (site.py names the interfaces).
_LAB_SPEEDS = {("branch-rtr-01", 1): 100 * M}


def users(s: Dict) -> List[str]:
    """The site's user addresses: the ones a story needs, then a fixed pseudo-random fill."""
    subnet, count = s["users"][0], s["users"][1]
    must = list(s["users"][2]) if len(s["users"]) > 2 else []
    net = ipaddress.ip_network(subnet)
    rng = random.Random(subnet)
    pool = [o for o in range(10, 250) if o not in must]
    rng.shuffle(pool)
    offs = must + pool[:count - len(must)]
    return [str(net.network_address + o) for o in sorted(offs)]


def alias_ips() -> List[str]:
    return [s["ip"] for s in SITES] + [d["ip"] for d in dup.DEVICES.values()]


def devices() -> "OrderedDict[str, Dict]":
    """Every device on the host, the labs' three first: name -> ip, kind, site, ifs {ifIndex: (name, speed, alias)}."""
    out = OrderedDict()
    for name in sorted(site.DEVICES, key=lambda n: ipaddress.ip_address(site.DEVICES[n]["ip"])):
        d = site.DEVICES[name]
        ifs = OrderedDict()
        for idx, label in sorted(d["ifs"].items()):
            short, _, alias = label.partition(" ")
            ifs[idx] = (_long_name(short), _LAB_SPEEDS.get((name, idx), 1 * G), alias)
        out[name] = {"ip": d["ip"], "kind": d["kind"], "site": LAB_SITE, "ifs": ifs}
    for s in SITES:
        out[s["device"]] = {"ip": s["ip"], "kind": s.get("kind", "router"), "site": s["name"], "ifs": s["ifs"]}
    for name, d in dup.DEVICES.items():
        out[name] = {"ip": d["ip"], "kind": d["kind"], "site": dup.NAME, "ifs": d["ifs"]}
    _addresses(out)
    _neighbors(out)
    return out


# Which interfaces face each other, as LLDP tells an NMS (snmpsim.py), so NetMRI and the like can draw the links.
# Only links inside a site: the other five sites have one device each. (device, ifIndex) on both ends.
LINKS = [
    (("edge-rtr-01", 3), ("branch-rtr-01", 1)),     # Gi0/0/2 to branch, the branch's WAN
    (("edge-rtr-01", 5), ("core-sw-01", 49)),       # Gi0/0/4 to core-sw-01, the switch's uplink
    ((dup.EDGE, dup.EDGE_IN), (dup.FW, 2)),         # the edge's link to the firewall, its outside
    ((dup.FW, 1), (dup.CORE, 49)),                  # the firewall's inside, the switch's uplink
]


def _neighbors(devs: "OrderedDict[str, Dict]") -> None:
    """Each device's neighbors, for LLDP, CDP and ARP: d["lldp"] {ifIndex: the device on the other end, its ip,
    kind, ifIndex, interface name, description and that interface's address}."""
    for d in devs.values():
        d["lldp"] = OrderedDict()
    for a, b in LINKS:
        for (here, idx), (there, peer_idx) in ((a, b), (b, a)):
            if here in devs and there in devs:
                p = devs[there]
                name, _, alias = p["ifs"][peer_idx]
                devs[here]["lldp"][idx] = {"name": there, "ip": p["ip"], "kind": p["kind"], "ifindex": peer_idx,
                                           "port": name, "desc": alias, "addr": p["addrs"][peer_idx][0]}


def _addresses(devs: "OrderedDict[str, Dict]") -> None:
    """Every interface's address, as SNMP's ipAddrTable gives it, so the portal's interface lists show one (Kentik
    can leave interfaces with no address out of interface classification). Each internet link, described
    `Transit: ...`, gets a /30 from 192.0.2.0/24; every other interface 172.16.<device>.<n>/30. Illustrative."""
    t = 0
    for n, d in enumerate(devs.values()):
        d["addrs"] = OrderedDict()
        for k, (idx, (_, _, alias)) in enumerate(d["ifs"].items()):
            if alias.startswith("Transit:"):
                d["addrs"][idx] = ("192.0.2.%d" % (4 * t + 2), "255.255.255.252")
                t += 1
            else:
                d["addrs"][idx] = ("172.16.%d.%d" % (n, 4 * k + 1), "255.255.255.252")


def transit_addresses() -> List[str]:
    """The internet links' own addresses: no made-up outside host borrows one."""
    return [ip for d in devices().values() for idx, (ip, _) in d["addrs"].items()
            if d["ifs"][idx][2].startswith("Transit:")]


def _long_name(short: str) -> str:
    for a, b in (("Gi", "GigabitEthernet"), ("Eth", "Ethernet")):
        if short.startswith(a) and not short.startswith(b):
            return b + short[len(a):]
    return short


def site_ids() -> List[Tuple[Optional[str], str]]:
    """(id, name) of every site, the lab network's (no id) first."""
    return [(None, LAB_SITE)] + [(s["id"], s["name"]) for s in SITES] + [("dup", dup.NAME)]


def site_names() -> List[str]:
    return [n for _, n in site_ids()]


# ------------------------------------------------------------------ the clock

def age(s: Dict, epochs: Optional[Dict], now: float) -> float:
    """Seconds into the site's cycle. Its problem runs while this is under EVENT. epochs[site id], when set, is when a
    lab started the problem; otherwise the cycle runs on the clock from the site's offset."""
    start = (epochs or {}).get(s["id"])
    return (now - (s["offset"] if start is None else float(start))) % CYCLE


def active(s: Dict, epochs: Optional[Dict], now: float) -> bool:
    return age(s, epochs, now) < EVENT


def next_change(s: Dict, epochs: Optional[Dict], now: float) -> float:
    """When the problem next starts (if it isn't on) or ends (if it is)."""
    a = age(s, epochs, now)
    return now + (EVENT - a if a < EVENT else CYCLE - a)


# ------------------------------------------------------------------ traffic

def _count(x: float, rng: random.Random) -> int:
    return int(x) + (1 if rng.random() < x - int(x) else 0)


def _pick(items: List[Tuple], rng: random.Random) -> Tuple:
    """One item, chosen by its weight (index 4). Not rng.choices: Python 3.4 doesn't have it."""
    r = rng.random() * sum(i[4] for i in items)
    for i in items:
        r -= i[4]
        if r < 0:
            return i
    return items[-1]


def _talk(out: List[Dict], client: str, server: str, sport: int, dport: int, proto: int, c_if: int, s_if: int,
          up: int, down: int, now: float, flags: Optional[int] = None) -> None:
    """One conversation as the site's router sees it: the request in on the client's side and out on the server's,
    the reply back the other way. up and down are bytes; no reply when down is 0."""
    if flags is None:
        flags = FULL if proto == 6 else 0
    first = now - 1.0
    if up:
        out.append(rec(client, server, sport, dport, proto, flags, c_if, s_if, max(1, up // 300), up, first, now))
    if down:
        out.append(rec(server, client, dport, sport, proto, flags, s_if, c_if, max(1, down // 1250), down, first, now))


def _everyday(s: Dict, interval: float, now: float, rng: random.Random, out: List[Dict],
              wan: Optional[int] = None) -> None:
    """Users talking to the site's services. wan, when given, is the link the site's WAN traffic uses instead."""
    hosts = users(s)
    for _ in range(_count(s["rate"] * interval, rng)):
        _, ip, port, proto, _, up, down, path = _pick(s["services"], rng)
        k = rng.uniform(0.4, 1.6)
        far = s[path] if path != "wan" else (wan or s["wan"])
        _talk(out, rng.choice(hosts), ip, rng.randint(49152, 65535), port, proto, s["lan"], far,
              int(up * k), int(down * k), now)


def _cap(recs: List[Dict], ifidx: int, bps: float, interval: float) -> None:
    """A link carries no more than its speed: squeeze what crosses it, each direction on its own."""
    limit = 0.97 * bps * interval / 8.0
    for key in ("in_if", "out_if"):
        mine = [r for r in recs if r[key] == ifidx]
        total = sum(r["bytes"] for r in mine)
        if total > limit:
            f = limit / total
            for r in mine:
                r["bytes"] = max(40, int(r["bytes"] * f))
                r["pkts"] = max(1, int(r["pkts"] * f))


def _slow(s, interval, now, rng, on, a, out):
    _everyday(s, interval, now, rng, out)
    if on:      # nearly every user pulls the same big download at once
        hosts = users(s)
        each = 75 * M / 8.0 * interval / (0.6 * len(hosts))
        for h in hosts:
            if rng.random() < 0.6:
                _talk(out, h, UPDATE_SERVER, rng.randint(49152, 65535), 443, 6, s["lan"], s["wan"],
                      int(each * 0.02), int(each * rng.uniform(0.6, 1.4)), now)
    _cap(out, s["wan"], s["ifs"][s["wan"]][1], interval)


def _dns(s, interval, now, rng, on, a, out):
    out += blast.generate(blast.phase(a, EVENT, CYCLE), interval, now, rng)


def _outside(rng: random.Random, ranges: List[str]) -> str:
    if not _TRANSIT:
        _TRANSIT.update(transit_addresses())
    while True:
        ip = rng.choice(ranges) % rng.randint(1, 254)
        if ip not in _KNOWN and ip not in _TRANSIT:
            return ip


def _web(s, interval, now, rng, on, a, out):
    _everyday(s, interval, now, rng, out)
    for _ in range(_count(s["inbound"] * interval, rng)):      # customers on the website
        _talk(out, _outside(rng, _OUTSIDE[:2]), WEB_SERVER, rng.randint(49152, 65535), 443, 6, s["wan"], s["dmz"],
              int(9000 * rng.uniform(0.5, 1.5)), 0 if on else int(250000 * rng.uniform(0.4, 1.6)), now)
    if on:      # hundreds of outside addresses send UDP from port 53 at the web server; nothing answers
        n = int(110 * interval) or 1
        each = 880 * M / 8.0 * interval / n
        for _ in range(n):
            src = _outside(rng, _OUTSIDE)
            b = int(each * rng.uniform(0.6, 1.4))
            out.append(rec(src, WEB_SERVER, 53, rng.randint(1024, 65535), 17, 0, s["wan"], s["dmz"],
                           max(1, b // 1400), b, now - 1.0, now))
    _cap(out, s["wan"], s["ifs"][s["wan"]][1], interval)


def _branch(s, interval, now, rng, on, a, out):
    if not on:
        _everyday(s, interval, now, rng, out)
    elif a >= 60:       # the first minute nothing gets through; then the traffic finds the other link
        _everyday(s, interval, now, rng, out, wan=s["backup"])
    for idx in (s["wan"], s["backup"]):
        _cap(out, idx, s["ifs"][idx][1], interval)


def _grid(s, interval, now, rng, on, a, out):
    out += grid.generate(grid.phase(a, EVENT), interval, now, rng)


_TRAFFIC = {"slow": _slow, "dns": _dns, "web": _web, "branch": _branch, "grid": _grid}


def generate(interval: float, now: float, rng: random.Random, epochs: Optional[Dict] = None) -> Dict[str, List[Dict]]:
    """One tick of every site's traffic, by device."""
    out = OrderedDict()
    for s in SITES:
        recs = []
        _TRAFFIC[s["id"]](s, interval, now, rng, active(s, epochs, now), age(s, epochs, now), recs)
        out[s["device"]] = recs
    out.update(dup.generate(interval, now, rng))
    return out


def link_down(s: Dict, epochs: Optional[Dict], now: float) -> List[int]:
    """The ifIndexes that are down right now: only Branch outage's main link, while its problem runs."""
    return [s["wan"]] if s["id"] == "branch" and active(s, epochs, now) else []
