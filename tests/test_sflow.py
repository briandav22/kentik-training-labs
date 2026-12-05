"""sFlow (klab/sflow.py) and the switch between NetFlow and sFlow: lab.py up --flow, the sender, start, down,
status, listen, the customer's answers and the lab site."""
import contextlib
import io
import os
import random
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("KLAB_HOME", tempfile.mkdtemp(prefix="klab-test-"))

from klab import catalog, cli, labs, netflow, sflow, site, sites, state, system, traffic, web   # noqa: E402
from klab.engine import Engine                                                               # noqa: E402
from giveaways import GIVEAWAYS                                                               # noqa: E402

T0 = 1900000000.0


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = cli.main(list(argv))
    return rc, out.getvalue()


def record(**kw):
    r = netflow.rec("10.1.20.15", "203.0.113.10", 50000, 443, 6, 0x18, 2, 5, 10, 9000, T0 - 1, T0)
    r.update(kw)
    return r


class EncodeTest(unittest.TestCase):
    def test_a_flow_sample_round_trip(self):
        r = record(tos=0xb8)
        hdr = sflow.packet(r, 900, sflow.ACK | sflow.PSH, b"\x00\x1e\x7a\x01\x02\x03")
        self.assertEqual(len(hdr), sflow.HEADER_BYTES)
        smp = sflow.flow_sample(7, 2, 10, 1234, 0, 2, 5, [sflow.sampled_header(hdr, 918)])
        d = sflow.decode(sflow.datagram("10.1.0.1", 3, 99000, [smp]))
        self.assertEqual((d["agent"], d["seq"], d["uptime"]), ("10.1.0.1", 3, 99000))
        s = d["samples"][0]
        self.assertEqual((s["type"], s["seq"], s["source_id"], s["rate"], s["pool"], s["in_if"], s["out_if"]),
                         ("flow", 7, 2, 10, 1234, 2, 5))
        self.assertEqual((s["src"], s["dst"], s["sport"], s["dport"], s["proto"], s["flags"], s["tos"]),
                         ("10.1.20.15", "203.0.113.10", 50000, 443, 6, 0x18, 0xb8))
        self.assertEqual((s["frame_length"], s["stripped"], s["ip_len"]), (918, 4, 900))

    def test_the_ip_header_checksum_is_right(self):
        ip = sflow.ipv4("10.1.20.15", "203.0.113.10", 17, 120, ident=5)
        self.assertEqual(sflow.checksum(ip), 0)

    def test_a_short_packet_is_not_padded_past_its_frame(self):
        r = record(proto=17, sport=40000, dport=53, flags=0, pkts=1, bytes=70)
        self.assertEqual(len(sflow.packet(r, 70, 0, b"\0" * 6)), 84)        # 14 bytes of Ethernet, 70 of IP

    def test_a_counter_sample_round_trip(self):
        c = sflow.counters_sample(4, 1, [sflow.generic_interface_counters(1, 10 ** 8, False, 5 * 2 ** 32, 77, 9, 8)])
        s = sflow.decode(sflow.datagram("10.14.0.1", 1, 0, [c]))["samples"][0]
        self.assertEqual((s["type"], s["seq"], s["source_id"]), ("counters", 4, 1))
        self.assertEqual(s["interfaces"], [{"ifindex": 1, "speed": 10 ** 8, "up": False, "in_octets": 5 * 2 ** 32,
                                            "in_pkts": 77, "out_octets": 9, "out_pkts": 8}])

    def test_netflow_is_not_sflow(self):
        pkt = netflow.encode([record()], 0, T0 - 9, T0, 1, True)
        self.assertFalse(sflow.is_sflow(pkt))
        with self.assertRaises(ValueError):
            sflow.decode(pkt)

    def test_each_packet_has_flags_its_flow_had(self):
        rng = random.Random(1)
        for flags in (sflow.SYN, sflow.RST | sflow.ACK, 0x1b, 0x1f, sflow.ACK, sflow.ACK | sflow.PSH):
            for pkts in (1, 2, 40):
                for _ in range(50):
                    f = sflow.packet_flags(flags, pkts, 50000, 443, rng)
                    self.assertEqual(f & ~flags, 0, (flags, pkts, f))
        self.assertEqual(sflow.packet_flags(sflow.SYN, 1, 50000, 22, rng), sflow.SYN)     # a scan's probe
        self.assertEqual(sflow.packet_flags(sflow.RST | sflow.ACK, 1, 22, 50000, rng), sflow.RST | sflow.ACK)


class ExporterTest(unittest.TestCase):
    def exporter(self, rate):
        ex = sflow.Exporter("core-sw-01", None, "10.1.0.2", rate, rng=random.Random(3))
        self.addCleanup(ex.close)
        return ex

    def test_samples_add_back_up_to_the_traffic(self):
        rng = random.Random(2)
        recs = []
        for _ in range(300):
            for r in traffic.generate(1.0, T0, rng).values():
                recs += r
        ex = self.exporter(100)
        samples = ex.samples(recs)
        got = [sflow.decode(sflow.datagram("10.1.0.2", 1, 0, [s]))["samples"][0] for s in samples]
        self.assertEqual({s["rate"] for s in got}, {100})
        ratio = ex.estimate_bits / float(traffic.bits(recs))
        self.assertTrue(0.85 < ratio < 1.15, ratio)
        self.assertTrue(0.8 < len(samples) / (sum(r["pkts"] for r in recs) / 100.0) < 1.2)
        pools = {}
        for s in got:                                   # each interface's pool only grows
            self.assertGreaterEqual(s["pool"], pools.get(s["source_id"], 0))
            pools[s["source_id"]] = s["pool"]

    def test_datagrams_stay_small_and_keep_every_sample(self):
        ex = self.exporter(1)
        samples = ex.samples([record(pkts=200, bytes=200 * 1400)])
        dgrams = ex.datagrams(samples, T0)
        self.assertGreater(len(dgrams), 5)
        self.assertTrue(all(len(d) <= sflow.MAX_DATAGRAM for d in dgrams))
        decoded = [sflow.decode(d) for d in dgrams]
        self.assertEqual(sum(len(d["samples"]) for d in decoded), len(samples))
        self.assertEqual([d["seq"] for d in decoded], list(range(1, len(dgrams) + 1)))

    def test_counters_go_every_twenty_seconds(self):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(0.2)
        self.addCleanup(rx.close)
        ex = self.exporter(10)
        ifs = {1: (10 ** 9, True, [1, 2, 3, 4]), 2: (10 ** 8, False, [0, 0, 0, 0])}
        counts = []
        for t in (0, 1, 19, 20, 21, 40):
            ex.send([], T0 + t, rx.getsockname(), ifs)
            n = 0
            try:
                while True:
                    n += sum(1 for s in sflow.decode(rx.recvfrom(65535)[0])["samples"] if s["type"] == "counters")
            except socket.timeout:
                pass
            counts.append(n)
        self.assertEqual(counts, [2, 0, 0, 2, 0, 2])


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 22)
        self.rx.bind(("127.0.0.1", 0))
        self.rx.settimeout(0.05)
        self.addCleanup(self.rx.close)
        self.st = state.baseline()
        self.st.update(bind=False, port=self.rx.getsockname()[1], flow="sflow",
                       sites={s["id"]: T0 - 900 for s in sites.SITES})       # every site quiet

    def engine(self, seed):
        eng = Engine(seed=seed)
        self.addCleanup(eng.close)
        eng.agent_port = self.rx.getsockname()[1]
        return eng

    def drain(self):
        """(sFlow datagrams, NetFlow packets) that arrived."""
        sf, nf = [], []
        try:
            while True:
                pkt = self.rx.recvfrom(65535)[0]
                (sf if sflow.is_sflow(pkt) else nf).append(pkt)
        except socket.timeout:
            return [sflow.decode(p) for p in sf], nf

    def test_every_device_sends_sflow_at_its_own_rate(self):
        eng = self.engine(3)
        sent, flows, counters = 0, {}, {}
        for i in range(25):
            sent += eng.tick(1.0, T0 + i, self.st)
            dgrams, nf = self.drain()
            self.assertEqual(nf, [])
            for d in dgrams:
                for s in d["samples"]:
                    if s["type"] == "flow":
                        flows.setdefault(d["agent"], set()).add(s["rate"])
                    else:
                        counters[d["agent"]] = counters.get(d["agent"], 0) + 1
        ips = {d["ip"]: name for name, d in sites.devices().items()}
        self.assertEqual(set(flows), set(ips))                   # the agent address is the device's own
        for ip, rates in flows.items():
            self.assertEqual(rates, {sflow.rate(ips[ip])}, ips[ip])
        for ip, name in ips.items():                             # every interface, twice in 25 seconds
            self.assertEqual(counters[ip], 2 * len(sites.devices()[name]["ifs"]), name)
        self.assertEqual(sent, sum(v["flows"] for v in eng.stats(T0 + 25)["devices"].values()))
        self.assertEqual(eng.stats(T0 + 25)["flow"], "sflow")

    def test_the_estimate_follows_the_true_traffic(self):
        eng = self.engine(4)
        eng.since = T0
        for i in range(60):
            eng.tick(1.0, T0 + i, self.st)
            self.drain()
        for name, d in eng.stats(T0 + 60)["devices"].items():
            self.assertTrue(0.8 < d["sent_bps"] / float(d["true_bps"]) < 1.25, (name, d))

    def test_a_lab_netflow_sampling_does_nothing_to_sflow(self):
        eng = self.engine(5)
        eng.since = T0
        self.st["sample"]["core-sw-01"] = 100
        for i in range(60):
            eng.tick(1.0, T0 + i, self.st)
            self.drain()
        d = eng.stats(T0 + 60)["devices"]["core-sw-01"]
        self.assertTrue(0.8 < d["sent_bps"] / float(d["true_bps"]) < 1.25, d)

    def test_a_lab_that_moves_the_source_moves_the_agent_address(self):
        eng = self.engine(6)
        self.st["source"]["edge-rtr-01"] = "other_ip"
        agents = set()
        for i in range(5):
            eng.tick(1.0, T0 + i, self.st)
            agents |= {d["agent"] for d in self.drain()[0]}
        self.assertIn(site.DEVICES["edge-rtr-01"]["other_ip"], agents)
        self.assertNotIn(site.DEVICES["edge-rtr-01"]["ip"], agents)

    def test_the_switch_takes_effect_on_the_next_tick_both_ways(self):
        eng = self.engine(7)
        self.st["flow"] = "netflow"
        eng.tick(1.0, T0, self.st)
        dgrams, nf = self.drain()
        self.assertEqual(dgrams, [])
        self.assertTrue(nf)
        old = [ex for _, ex in eng.exporters.values()]
        self.st["flow"] = "sflow"
        eng.tick(1.0, T0 + 1, self.st)
        dgrams, nf = self.drain()
        self.assertEqual(nf, [])
        self.assertTrue(dgrams)
        self.assertTrue(all(ex.sock.fileno() == -1 for ex in old))     # the NetFlow sockets were closed
        self.st["flow"] = "netflow"
        eng.tick(1.0, T0 + 2, self.st)
        dgrams, nf = self.drain()
        self.assertEqual(dgrams, [])
        self.assertTrue(nf)                                  # a new NetFlow exporter sends its template first
        self.assertTrue(netflow.decode(nf[0], {})[0]["count"] > 0)


@contextlib.contextmanager
def as_root(running=None):
    """Run a command as if with sudo, with nothing done to this host: no addresses, no firewall, no sender."""
    with mock.patch("os.geteuid", return_value=0), \
            mock.patch.object(system, "aliases", return_value=[]), \
            mock.patch.object(system, "firewall", return_value=None), \
            mock.patch.object(cli, "_pid", return_value=running), \
            mock.patch.object(cli.time, "sleep"):
        yield


class AliasTest(unittest.TestCase):
    def test_an_address_already_there_or_gone_is_no_problem(self):
        for msg in ("RTNETLINK answers: File exists", "Error: ipv4: Address already assigned.",
                    "RTNETLINK answers: Cannot assign requested address", "Error: ipv4: Address not found."):
            with mock.patch.object(system, "_run", return_value=(2, msg)):
                self.assertEqual(system.aliases(), [], msg)
        with mock.patch.object(system, "_run", return_value=(2, "Error: Operation not permitted.")):
            self.assertTrue(system.aliases())


class CliTest(unittest.TestCase):
    def setUp(self):
        state.save(state.baseline())

    def test_netflow_unless_asked_and_the_choice_stays(self):
        self.assertEqual(state.baseline()["flow"], "netflow")
        with as_root(running=4242):
            rc, text = run("up", "--flow", "sflow", "--no-portal")
            self.assertEqual(rc, 0, text)
            self.assertIn("send sFlow from now on, instead of NetFlow v9", text)
            self.assertEqual(state.load()["flow"], "sflow")
            rc, text = run("up", "--no-portal")
            self.assertIn("already running, sending sFlow", text)
            self.assertEqual(state.load()["flow"], "sflow")
            self.assertEqual(run("start", "2")[0], 0)                # a lab keeps it
            self.assertEqual(state.load()["flow"], "sflow")
        with as_root(running=None):
            self.assertEqual(run("down")[0], 0)                        # and so does down
        self.assertEqual(state.load(), dict(state.baseline(), flow="sflow"))

    def test_lab_5_needs_netflow(self):
        st = state.baseline()
        st["flow"] = "sflow"
        state.save(st)
        with as_root(running=4242):
            rc, text = run("start", "5")
            self.assertEqual(rc, 1)
            self.assertIn("sudo python3 lab.py up --flow netflow", text)
            for w in GIVEAWAYS[5]:
                self.assertNotIn(w.lower(), text.lower())
            self.assertEqual(state.load()["lab"], 0)
            run("up", "--flow", "netflow", "--no-portal")
            self.assertEqual(run("start", "5")[0], 0)
            rc, text = run("up", "--flow", "sflow", "--no-portal")    # switching closes it
            self.assertIn("Lab 5 only works", text)
            self.assertEqual((state.load()["lab"], state.load()["sample"]), (0, state.baseline()["sample"]))

    def test_status_says_which_and_counts_samples(self):
        st = state.baseline()
        st["flow"] = "sflow"
        state.save(st)
        stats = {"updated": T0 + 60, "since": T0, "flow": "sflow",
                 "devices": {d: {"flows": 9, "true_bps": 1, "sent_bps": 1} for d in sites.devices()}}
        with mock.patch.object(cli, "_pid", return_value=4242), \
                mock.patch.object(state, "read_json", return_value=stats):
            text = run("status")[1]
        self.assertIn("running, sending sFlow", text)
        self.assertIn("sFlow samples sent (1 packet in %d)" % sflow.rate("web-edge-01"), text)
        self.assertNotIn("flow records sent", text)

    def test_the_customer_answers_for_what_is_sent(self):
        self.assertIn("NetFlow v9", labs.answer(0, "devices"))
        self.assertIn("sFlow", labs.answer(0, "devices", "sflow"))
        self.assertIn("No sampling", labs.answer(0, "sampling"))
        self.assertIn("1 packet in %d" % sflow.rate("edge-rtr-01"), labs.answer(0, "sampling", "sflow"))
        self.assertEqual(labs.answer(2, "port", "sflow"), labs.answer(2, "port"))     # a lab's own answer wins
        self.assertEqual(labs.answer(0, "port", "sflow"), labs.answer(0, "port"))

    def test_listen_reads_both(self):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(tx.close)
        ex = sflow.Exporter("edge-rtr-01", None, "10.1.0.1", 1, rng=random.Random(1))
        self.addCleanup(ex.close)
        pkts = ex.datagrams(ex.samples([record(pkts=30, bytes=30000)]), T0)
        pkts.append(netflow.encode([record()], 0, T0 - 9, T0, 1, True))

        def send():
            time.sleep(0.4)
            for p in pkts:
                tx.sendto(p, ("127.0.0.1", port))
        threading.Thread(target=send, daemon=True).start()
        rc, text = run("listen", "--port", str(port), "--seconds", "1.2")
        self.assertEqual(rc, 0)
        self.assertIn("samples", text)
        self.assertIn("1 flows", text)

    def test_the_site_starts_the_network_without_touching_the_portal(self):
        seen = []
        with mock.patch.object(web, "is_root", return_value=True), \
                mock.patch.object(cli, "_pid", return_value=None), \
                mock.patch.object(cli, "cmd_up", side_effect=lambda a: seen.append(vars(a)) or 0), \
                mock.patch.object(cli, "cmd_start", side_effect=lambda a: seen.append(vars(a)) or 0):
            r = web.launch(catalog.for_engine(2))
        self.assertTrue(r["ok"], r)
        self.assertEqual(seen[0], {"no_portal": True, "flow": None})
        self.assertEqual(seen[1]["lab"], 2)


if __name__ == "__main__":
    unittest.main()
