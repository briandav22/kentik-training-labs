"""Syslog and SNMP traps, sent from each device's own address, the way a router sends them.

Every device says once that it is logging to this host, and now and then that someone signed in. The Branch outage
site's router also does what a Cisco router does when a link goes down or comes back: two syslog lines
(%LINK-3-UPDOWN and %LINEPROTO-5-UPDOWN, facility local7) and an SNMP linkDown or linkUp trap. They go to the
Universal Agent's Syslog Server and SNMP Trap Receiver: UDP 514 and 162 on the collector (Kentik SE team: confirm
the capabilities' ports; KLAB_SYSLOG_PORT and KLAB_TRAP_PORT change them).
"""
import os
import random
import socket
import time
from typing import Callable, Dict, Optional

from . import snmpsim

SYSLOG_PORT = 514
TRAP_PORT = 162
LOCAL7 = 23
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()   # RFC 3164 is English, whatever the locale
ADMIN = "10.1.60.5"         # the jump host the network team signs in from


def ports() -> Dict[str, int]:
    def num(name, default):
        try:
            return int(os.environ.get(name, default))
        except ValueError:
            return default
    return {"syslog": num("KLAB_SYSLOG_PORT", SYSLOG_PORT), "trap": num("KLAB_TRAP_PORT", TRAP_PORT)}


def stamp(now: float) -> str:
    t = time.localtime(now)
    return "%s %2d %02d:%02d:%02d" % (MONTHS[t.tm_mon - 1], t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec)


def syslog_line(host: str, seq: int, tag: str, severity: int, text: str, now: float) -> bytes:
    """RFC 3164, the way a Cisco router sends it with its hostname: <PRI>Mmm dd hh:mm:ss host seq: %TAG: text"""
    return ("<%d>%s %s %d: %s: %s" % (LOCAL7 * 8 + severity, stamp(now), host, seq, tag, text)).encode()


class Sender(object):
    """Sends syslog and traps for the engine. One socket per device address, bound to it unless bind is off
    (the tests). A send that fails is dropped, as a router would: nothing here may stop the flow."""

    def __init__(self, collector: str = "127.0.0.1", bind: bool = True, log: Optional[Callable] = None,
                 rng: Optional[random.Random] = None):
        self.collector, self.bind = collector, bind
        self.ports = ports()
        self.log = log or (lambda msg: None)
        self.rng = rng or random.Random()
        self.socks = {}             # address -> socket
        self.seq = {}               # device -> syslog sequence number
        self.rid = 1
        self.sent = {"syslog": 0, "traps": 0}
        self.started = set()        # devices that have said they are logging here
        self.failed = set()

    def _send(self, ip: str, payload: bytes, port: int) -> bool:
        s = self.socks.get(ip)
        try:
            if s is None:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                if self.bind:
                    s.bind((ip, 0))
                self.socks[ip] = s
            s.sendto(payload, (self.collector, port))
            return True
        except OSError as e:
            if ip not in self.failed:
                self.log("syslog and traps from %s can't be sent (%s)" % (ip, e.strerror))
                self.failed.add(ip)
            if s is not None and ip not in self.socks:
                s.close()
            return False

    def syslog(self, device: str, ip: str, tag: str, severity: int, text: str, now: float) -> None:
        n = self.seq.get(device, 0) + 1
        self.seq[device] = n
        if self._send(ip, syslog_line(device, n, tag, severity, text, now), self.ports["syslog"]):
            self.sent["syslog"] += 1

    def link(self, device: str, ip: str, idx: int, ifname: str, alias: str, up: bool, uptime: int,
             now: float) -> None:
        """An interface changed state: two syslog lines and a trap, as a Cisco router sends them."""
        word = "up" if up else "down"
        self.syslog(device, ip, "%LINK-3-UPDOWN", 3, "Interface %s, changed state to %s" % (ifname, word), now)
        self.syslog(device, ip, "%LINEPROTO-5-UPDOWN", 5,
                    "Line protocol on Interface %s, changed state to %s" % (ifname, word), now)
        self.rid = self.rid % 0x7FFFFFFF + 1
        if self._send(ip, snmpsim.link_trap(idx, ifname, alias, up, uptime, self.rid), self.ports["trap"]):
            self.sent["traps"] += 1

    def everyday(self, devices: Dict, interval: float, now: float) -> None:
        """Each device says once that it logs here, then about every half hour someone signs in to it."""
        for name, dev in devices.items():
            if name not in self.started:
                self.started.add(name)
                self.syslog(name, dev["ip"], "%SYS-6-LOGGINGHOST_STARTSTOP", 6,
                            "Logging to host %s port %d started - CLI initiated"
                            % (self.collector, self.ports["syslog"]), now)
            elif self.rng.random() < interval / 1800.0:
                self.syslog(name, dev["ip"], "%SEC_LOGIN-5-LOGIN_SUCCESS", 5,
                            "Login Success [user: netops] [Source: %s] [localport: 22] at %s"
                            % (ADMIN, time.strftime("%H:%M:%S", time.localtime(now))), now)

    def close(self) -> None:
        for s in self.socks.values():
            s.close()
        self.socks = {}
