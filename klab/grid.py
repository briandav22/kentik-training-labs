"""The Grid offline site: an Infoblox grid member that keeps dropping off the grid, seen by one Palo Alto firewall.

Brian, Dec 11, 2026: his grid lab (presentation-hub, labs/grid-lab) as a lab here, for the lesson on what vendors
put in flow records. The firewall, dc-fw-01, sends NetFlow the way PAN-OS does (panos.py), so Kentik fills its
Firewall Event, Application ID and User ID dimensions, and Firewall Event is how the lab is solved.

The story, on the site's clock (sites.py: ten minutes in every thirty, at :25 and :55):
- Normally, the Sydney grid member (10.70.1.10) keeps its VPN tunnel to the Grid Master (10.20.1.5) on UDP 1194
  over the APAC MPLS circuit, ethernet1/3, zone apac-wan. The firewall sends an update (5) for it every minute.
  The London member (10.80.1.10, ethernet1/2) does the same, and never breaks.
- At the start of the problem, Sydney moves to the new SD-WAN circuit (ethernet1/4, zone apac-sdwan). For a minute
  nothing comes from Sydney, and its tunnel is deleted (2).
- Then the office's users come back on ethernet1/4 and are fine: their rule includes the new zone. The grid rule
  doesn't, so every try from the member is denied (3): UDP 1194 every 10 seconds and the key exchange on UDP 2114
  every 30, App-ID not-applicable, output interface 0. Nothing reaches the Grid Master and nothing comes back.
- When the ten minutes end, the network team rolls Sydney back to MPLS: a key exchange on 2114 (created, then
  deleted), a new tunnel (created), and the Grid Master's catch-up replication, which fades over four minutes.

The answer: the firewall rule for the grid allows zone apac-wan but not apac-sdwan. Add the new zone to it.

Addresses: Sydney 10.70.x, London 10.80.x, the data center's grid and app servers 10.20.1.x and 10.20.30.x (the same
data center as Branch outage's ERP app, 10.20.60.25). RFC 1918 throughout.
"""
import random
from typing import Dict, List, Optional, Tuple

from . import panos
from .netflow import rec as _rec

SYD_MEMBER = "10.70.1.10"     # Infoblox grid member, Sydney
LON_MEMBER = "10.80.1.10"     # Infoblox grid member, London: never breaks
GRID_MASTER = "10.20.1.5"     # Grid Master, in the data center
APP = "10.20.30.40"           # an internal app in the data center the Sydney office uses
VPN_PORT, KEYX_PORT, APP_PORT = 1194, 2114, 443
UDP, TCP = 17, 6
OFFICE_NET = "10.70.20.0/24"

OFFICE_USERS = ["ahill", "bnguyen", "cpatel", "dwong", "ekelly", "fsingh", "gmorris", "hlee", "ichen",
                "jsmith", "kobrien", "lmartin", "mtaylor", "nwhite", "ojones", "pbrown", "qli", "rcampbell"]

# The firewall's interfaces: ifIndex -> (name, zone)
TRUST, EMEA, MPLS, SDWAN = 1, 2, 3, 4
ZONES = {TRUST: "trust", EMEA: "emea-wan", MPLS: "apac-wan", SDWAN: "apac-sdwan"}

SYN, ACK, PSH, FIN = 0x02, 0x10, 0x08, 0x01
FULL = SYN | ACK | PSH | FIN

TUNNEL_RATE = {"up": 3500, "down": 7000}      # bytes a second each way, steady replication
CATCHUP_RATE, CATCHUP_SECONDS = 150000, 240   # the Grid Master's catch-up after the member rejoins
VPN_RETRY, KEYX_RETRY = 10.0, 30.0            # seconds between the member's tries while it's blocked
ACTIVE_TIMEOUT = 60.0                         # a long session's update every minute (PAN-OS allows it; default 5)
OFFICE_PERIOD = 12.0                          # each office user opens a session about this often
MOVE = 60                                     # the first minute of the problem: the circuit is being moved

# phase -> (Sydney's interface on the firewall, or None while it moves; does the grid rule allow it?)
PHASES = {"normal": (MPLS, True), "moving": (None, False), "denied": (SDWAN, False)}


def phase(age: float, event: float) -> str:
    """Where the story is, from the seconds into the site's cycle."""
    if age < MOVE:
        return "moving"
    return "denied" if age < event else "normal"


def office_hosts() -> List[Tuple[str, str]]:
    """(address, User-ID) for the Sydney office's users: 10.70.20.x, a fixed spread."""
    rng = random.Random("grid-office")
    offs = sorted(rng.sample(range(20, 240), len(OFFICE_USERS)))
    return [("10.70.20.%d" % o, "corp\\" + u) for o, u in zip(offs, OFFICE_USERS)]


def rec(src, dst, sport, dport, proto, flags, in_if, out_if, pkts, octets, first, last, **pan) -> Dict:
    r = _rec(src, dst, sport, dport, proto, flags, in_if, out_if, max(1, int(pkts)), max(1, int(octets)), first, last)
    r.update(pan)
    return r


class Tunnel(object):
    """A member's long-lived VPN session to the Grid Master (UDP 1194)."""

    def __init__(self, member: str, in_if: int, flow_id: int, now: float, sport: int, fresh: bool,
                 catchup: bool = False):
        self.member, self.in_if, self.flow_id = member, in_if, flow_id
        self.sport, self.start, self.last = sport, now, now
        self.fresh, self.catchup = fresh, catchup

    def rates(self, t0: float, t1: float) -> Tuple[float, float]:
        up, down = TUNNEL_RATE["up"] * (t1 - t0), TUNNEL_RATE["down"] * (t1 - t0)
        if self.catchup:            # falls in a straight line from CATCHUP_RATE to 0 over CATCHUP_SECONDS
            def area(x):
                return CATCHUP_RATE * (x - x * x / (2.0 * CATCHUP_SECONDS))
            a, b = [min(CATCHUP_SECONDS, max(0.0, t - self.start)) for t in (t0, t1)]
            down += area(b) - area(a)
        return up, down


class Grid(object):
    """What the firewall exports, tick by tick, keeping its sessions from one tick to the next."""

    def __init__(self, phase_name: str, now: float, rng: random.Random):
        self.rng = rng
        self.next_flow_id = rng.randint(200000, 900000)
        self.phase = phase_name
        self.pending = []
        self.retry = {VPN_PORT: VPN_RETRY, KEYX_PORT: KEYX_RETRY}     # the first tries go at once
        self.tunnels = {"lon": Tunnel(LON_MEMBER, EMEA, self._fid(), now, VPN_PORT, fresh=False)}
        in_if, allowed = PHASES[phase_name]
        if in_if and allowed:
            self.tunnels["syd"] = Tunnel(SYD_MEMBER, in_if, self._fid(), now, VPN_PORT, fresh=False)

    def _fid(self) -> int:
        self.next_flow_id += self.rng.randint(1, 40)
        return self.next_flow_id

    def set_phase(self, name: str, now: float) -> None:
        if name == self.phase:
            return
        was, self.phase = self.phase, name
        in_if, allowed = PHASES[name]
        cur = self.tunnels.get("syd")
        if cur and (not allowed or cur.in_if != in_if):
            self.pending += self._export_tunnel(cur, now, panos.DELETED)    # the session ends: its last counts
            del self.tunnels["syd"]
            cur = None
        if not cur and in_if and allowed:
            rejoin = was == "denied"     # back after being blocked: key exchange, then a new tunnel that catches up
            if rejoin:
                self.pending += self._short_session(SYD_MEMBER, GRID_MASTER, KEYX_PORT, UDP, "unknown-udp", "",
                                                    in_if, now, (6, 2400), (6, 2100))
            self.tunnels["syd"] = Tunnel(SYD_MEMBER, in_if, self._fid(), now, self.rng.randint(49152, 65535),
                                         fresh=True, catchup=rejoin)
        self.retry = {VPN_PORT: VPN_RETRY, KEYX_PORT: KEYX_RETRY}

    def _short_session(self, src, dst, dport, proto, app, user, in_if, now, fwd, rev, flags=(0, 0, 0)) -> List[Dict]:
        """A short allowed session: created with its first packet, then deleted with the rest of each direction."""
        sport, fid = self.rng.randint(49152, 65535), self._fid()
        first = now - self.rng.uniform(1, 9)
        c = {"event": panos.CREATED, "flow_id": fid, "app": app, "user": user}
        d = dict(c, event=panos.DELETED)
        head = 60 if proto == TCP else fwd[1] // fwd[0]
        out = [rec(src, dst, sport, dport, proto, flags[0], in_if, TRUST, 1, head, first, first, **c)]
        if fwd[0] > 1:
            out.append(rec(src, dst, sport, dport, proto, flags[1], in_if, TRUST, fwd[0] - 1, fwd[1] - head,
                           first, now, **d))
        out.append(rec(dst, src, dport, sport, proto, flags[2], TRUST, in_if, rev[0], rev[1], first, now, **d))
        return out

    def _office(self, ip: str, user: str, in_if: int, now: float) -> List[Dict]:
        pk = self.rng.randint(10, 120)
        rp = int(pk * self.rng.uniform(1.2, 2.0))
        return self._short_session(ip, APP, APP_PORT, TCP, "ssl", user, in_if, now,
                                   (pk, pk * self.rng.randint(90, 300)), (rp, rp * self.rng.randint(600, 1400)),
                                   flags=(SYN, ACK | PSH | FIN, FULL))

    def _export_tunnel(self, t: Tunnel, now: float, event: int) -> List[Dict]:
        up, down = t.rates(t.last, now)
        pan = {"event": event, "flow_id": t.flow_id, "app": "openvpn", "user": ""}
        out = [rec(t.member, GRID_MASTER, t.sport, VPN_PORT, UDP, 0, t.in_if, TRUST, up / 220, up, t.last, now, **pan),
               rec(GRID_MASTER, t.member, VPN_PORT, t.sport, UDP, 0, TRUST, t.in_if, down / 220, down, t.last, now, **pan)]
        t.last = now
        return out

    def _denied(self, dport: int, now: float) -> Dict:
        """One blocked try from the Sydney member: its first packet, output interface 0, nothing back."""
        pan = {"event": panos.DENIED, "flow_id": self._fid(), "app": "not-applicable", "user": ""}
        return rec(SYD_MEMBER, GRID_MASTER, self.rng.randint(49152, 65535), dport, UDP, 0, SDWAN, 0, 1,
                   86 if dport == VPN_PORT else 120, now, now, **pan)

    def tick(self, interval: float, now: float) -> List[Dict]:
        out, self.pending = self.pending, []
        in_if, allowed = PHASES[self.phase]
        for t in list(self.tunnels.values()):
            if t.fresh:                 # a new session is announced right away
                out.append(rec(t.member, GRID_MASTER, t.sport, VPN_PORT, UDP, 0, t.in_if, TRUST, 1, 140, now, now,
                               event=panos.CREATED, flow_id=t.flow_id, app="openvpn", user=""))
                t.fresh = False
            elif now - t.last >= ACTIVE_TIMEOUT:
                out += self._export_tunnel(t, now, panos.UPDATED)
        if in_if:
            p = min(1.0, interval / OFFICE_PERIOD)
            for ip, user in office_hosts():
                if self.rng.random() < p:
                    out += self._office(ip, user, in_if, now)
            if not allowed:
                for port, every in ((VPN_PORT, VPN_RETRY), (KEYX_PORT, KEYX_RETRY)):
                    self.retry[port] += interval
                    while self.retry[port] >= every:
                        self.retry[port] -= every
                        out.append(self._denied(port, now))
        return out


_GRID = []      # the one running story, kept from tick to tick


def generate(name: str, interval: float, now: float, rng: random.Random) -> List[Dict]:
    """One tick of the firewall's records in phase `name`."""
    if not _GRID:
        _GRID.append(Grid(name, now, random.Random(rng.random())))
    g = _GRID[0]
    g.set_phase(name, now)
    return g.tick(interval, now)


def reset() -> None:
    del _GRID[:]
