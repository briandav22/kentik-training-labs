"""The background sender: every second, each made-up device exports the flows it saw.

The labs' three devices send what a lab tells them to (port, address, sampling). The four sites' routers always
send to the agent's flow port, unsampled. Every device also answers SNMP on its own address with counters from the
traffic it really carried (when the engine runs as root, which port 161 needs), and sends syslog and traps.
"""
import json
import os
import random
import signal
import sys
import time
from typing import Dict, Optional

from . import events, site, sites, snmpsim, state, traffic
from .netflow import Exporter


class Engine:
    WINDOW = 60.0

    def __init__(self, seed: Optional[int] = None, log=None, sender: Optional[events.Sender] = None):
        self.rng = random.Random(seed)
        self.exporters = {}             # device -> (source address, Exporter)
        self.window = []                # (time, {device: true bits}, {device: sent bits}), the last minute
        self.since = time.time()
        self.errors = {}
        self.log = log or (lambda msg: None)
        self.devices = sites.devices()  # every device on the host: the labs' three, then the sites' four
        self.boot = {d: self.since - 86400 - 3600 * i for i, d in enumerate(self.devices)}
        self.counters = {}              # (device, ifIndex) -> [in octets, in packets, out octets, out packets]
        self.link = {}                  # (device, ifIndex) -> (1 up or 2 down, when it last changed)
        self.load = {}                  # device -> bits per second in the last tick
        self.events = sender            # syslog and traps, or None
        self.snmp = None                # a snmpsim.Server, once main() starts one
        self.agent_port = site.AGENT_PORT  # where the sites' routers send, whatever a lab does to the other three

    def _exporter(self, device: str, st: Dict) -> Optional[Exporter]:
        if device in site.DEVICES:
            ip = site.DEVICES[device][st["source"].get(device, "ip")]
        else:
            ip = self.devices[device]["ip"]
        ip = ip if st.get("bind", True) else None
        have = self.exporters.get(device)
        if have and have[0] == ip:
            return have[1]
        if have:
            have[1].close()
        try:
            ex = Exporter(device, ip, source_id=1 + list(self.devices).index(device))
        except OSError as e:
            if self.errors.get(device) != ip:
                self.log("%s can't send from %s (%s). Is the loopback alias there? Run: sudo python3 lab.py up"
                         % (device, ip, e.strerror))
            self.errors[device] = ip
            self.exporters.pop(device, None)
            return None
        self.errors.pop(device, None)
        self.exporters[device] = (ip, ex)
        return ex

    def _count(self, device: str, records) -> None:
        """What the device's interface counters would say: every byte in on one interface and out on another."""
        for r in records:
            if r["in_if"]:
                c = self.counters.setdefault((device, r["in_if"]), [0, 0, 0, 0])
                c[0] += r["bytes"]
                c[1] += r["pkts"]
            if r["out_if"]:
                c = self.counters.setdefault((device, r["out_if"]), [0, 0, 0, 0])
                c[2] += r["bytes"]
                c[3] += r["pkts"]

    def _links(self, now: float, st: Dict) -> None:
        """Interfaces up or down. A change on a site's router sends its syslog lines and trap."""
        for s in sites.SITES:
            down = sites.link_down(s, st.get("sites"), now)
            name = s["device"]
            for idx, (ifname, _, alias) in s["ifs"].items():
                oper = 2 if idx in down else 1
                have = self.link.get((name, idx))
                if have is None:                # how the engine found it: no news to send
                    self.link[(name, idx)] = (oper, self.boot[name] if oper == 1 else now)
                elif have[0] != oper:
                    self.link[(name, idx)] = (oper, now)
                    if self.events:
                        self.events.link(name, s["ip"], idx, ifname, alias, oper == 1,
                                         int((now - self.boot[name]) * 100) & 0xFFFFFFFF, now)

    def tick(self, interval: float, now: float, st: Dict) -> int:
        """Send one interval's flows. Returns the number of records sent."""
        collector = (st.get("collector", "127.0.0.1"), int(st["port"]))
        agent = (st.get("collector", "127.0.0.1"), self.agent_port)
        sent = 0
        flows = traffic.generate(interval, now, self.rng)
        for device, records in traffic.scenario(st, interval, now, self.rng).items():
            flows[device] = flows.get(device, []) + records
        true_bits, sent_bits = {}, {}
        self.window.append((now, true_bits, sent_bits))
        while self.window and self.window[0][0] < now - self.WINDOW:
            self.window.pop(0)
        for device, records in flows.items():
            true_bits[device] = traffic.bits(records)
            self._count(device, records)
            records = traffic.sample(records, int(st["sample"].get(device, 1)), self.rng)
            sent_bits[device] = traffic.bits(records)
            ex = self._exporter(device, st)
            if ex:
                ex.send(records, now, collector)
                sent += len(records)
        for device, records in sites.generate(interval, now, self.rng, st.get("sites")).items():
            true_bits[device] = sent_bits[device] = traffic.bits(records)
            self._count(device, records)
            ex = self._exporter(device, st)
            if ex:
                ex.send(records, now, agent)
                sent += len(records)
        for device, b in true_bits.items():
            self.load[device] = b / max(interval, 0.001)
        self._links(now, st)
        if self.events:
            self.events.collector = st.get("collector", "127.0.0.1")
            self.events.everyday(self.devices, interval, now)
        return sent

    def close(self) -> None:
        for _, ex in self.exporters.values():
            ex.close()
        self.exporters = {}
        if self.snmp:
            self.snmp.close()
        if self.events:
            self.events.close()

    def stats(self, now: float) -> Dict:
        """Rates over the last minute, so they follow a lab or a case as soon as it starts."""
        secs = max(1.0, min(self.WINDOW, now - self.since))
        out = {"updated": now, "since": self.since,
               "devices": {d: {"flows": (self.exporters[d][1].sent_flows if d in self.exporters else 0),
                               "true_bps": int(sum(t.get(d, 0) for _, t, _ in self.window) / secs),
                               "sent_bps": int(sum(s.get(d, 0) for _, _, s in self.window) / secs)}
                           for d in self.devices}}
        if self.snmp:
            out["snmp"] = {"answering": sorted(self.snmp.addresses), "problems": self.snmp.problems,
                           "requests": self.snmp.requests()}
        if self.events:
            out["events"] = dict(self.events.sent)
        return out


def main() -> int:
    """Run until told to stop. Started by `lab.py up`; reads state.json every second so labs can change it live."""
    os.makedirs(state.home(), exist_ok=True)

    def log(msg):
        sys.stdout.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
        sys.stdout.flush()

    st = state.load()
    eng = Engine(log=log, sender=events.Sender(st.get("collector", "127.0.0.1"), bind=st.get("bind", True), log=log))
    if hasattr(os, "geteuid") and os.geteuid() == 0:        # port 161 needs root
        eng.snmp = snmpsim.Server(eng.devices, eng.boot, eng.counters, eng.link, eng.load).start()
        for problem in eng.snmp.problems:
            log("SNMP: " + problem)
        log("SNMP: %d of %d devices answer on UDP 161, community %s"
            % (len(eng.snmp.addresses), len(eng.devices), snmpsim.COMMUNITY))
    else:
        log("SNMP is off: answering on UDP 161 needs sudo")
    stop = []
    signal.signal(signal.SIGTERM, lambda *a: stop.append(1))
    signal.signal(signal.SIGINT, lambda *a: stop.append(1))
    log("sender started")
    last = time.time()
    last_stats = 0.0
    while not stop:
        time.sleep(1.0)
        now = time.time()
        eng.tick(now - last, now, state.load())
        last = now
        if now - last_stats >= 5:
            tmp = state.path("stats.json.tmp")
            with open(tmp, "w") as f:
                json.dump(eng.stats(now), f)
            os.replace(tmp, state.path("stats.json"))
            last_stats = now
    eng.close()
    log("sender stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
