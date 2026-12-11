import contextlib
import io
import os
import random
import socket
import tempfile
import time
import unittest

os.environ["KLAB_HOME"] = tempfile.mkdtemp(prefix="klab-test-")

from klab import blast, cli, labs, netflow, site, sites, snmp, state, traffic   # noqa: E402
from klab.engine import Engine                                      # noqa: E402
from giveaways import GIVEAWAYS                                     # noqa: E402


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(list(argv))
    return rc, out.getvalue() + err.getvalue()


class NetflowTest(unittest.TestCase):
    def test_round_trip(self):
        now = time.time()
        recs = [netflow.rec("10.1.20.15", "203.0.113.10", 50000, 443, 6, 0x1b, 12, 49, 10, 900, now - 1, now),
                netflow.rec("10.1.20.16", "198.51.100.53", 50001, 53, 17, 0, 12, 49, 1, 70, now - 1, now)]
        pkt = netflow.encode(recs, 0, now - 100, now, 7, True)
        hdr, got = netflow.decode(pkt, {})
        self.assertEqual(hdr["source_id"], 7)
        self.assertEqual(hdr["count"], 3)
        self.assertEqual([(r["src"], r["dst"], r["dport"], r["proto"], r["pkts"], r["bytes"]) for r in got],
                         [("10.1.20.15", "203.0.113.10", 443, 6, 10, 900), ("10.1.20.16", "198.51.100.53", 53, 17, 1, 70)])

    def test_data_without_template_decodes_nothing(self):
        now = time.time()
        pkt = netflow.encode([netflow.rec("10.1.20.15", "203.0.113.10", 1, 2, 6, 0, 1, 2, 1, 1, now, now)],
                             0, now - 1, now, 1, False)
        self.assertEqual(netflow.decode(pkt, {})[1], [])

    def test_record_length_matches_template(self):
        self.assertEqual(netflow.REC_LEN, sum(l for _, l in netflow.FIELDS))


class SiteTest(unittest.TestCase):
    def test_addresses_follow_the_course_rules(self):
        import ipaddress
        docs = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
        for name, s in site.SERVICES.items():
            ip = ipaddress.ip_address(s[1])
            if name == "updates":       # a real Microsoft address (Brian, Dec 11, 2026), for Kentik's enrichment
                self.assertEqual(str(ip), "13.64.0.221")
            elif s[4] == "internet":
                self.assertTrue(any(ip in n for n in docs), name)
            else:
                self.assertTrue(ip.is_private, name)
        for d in site.DEVICES.values():
            self.assertTrue(ipaddress.ip_address(d["ip"]).is_private)
        self.assertIn("10.1.20.15", site.hosts("hq_users"))      # laptop-07
        self.assertEqual(len(set(site.alias_ips())), 2 * len(site.DEVICES))

    def test_every_path_uses_real_interfaces(self):
        for path in site.PATHS.values():
            for device, a, b in path:
                self.assertIn(a, site.DEVICES[device]["ifs"])
                self.assertIn(b, site.DEVICES[device]["ifs"])


class TrafficTest(unittest.TestCase):
    def test_a_conversation_is_seen_by_every_device_on_its_path(self):
        out = traffic.conversation("branch_users", "10.2.20.30", "app", time.time(), random.Random(1))
        self.assertEqual(set(out), {"branch-rtr-01", "edge-rtr-01", "core-sw-01"})
        for recs in out.values():
            self.assertEqual(len(recs), 2)                         # request and reply
            self.assertEqual(recs[0]["in_if"], recs[1]["out_if"])  # the reply goes back the way it came

    def test_sampling_keeps_about_one_in_n(self):
        rng = random.Random(2)
        recs = []
        for _ in range(300):
            for r in traffic.generate(1.0, time.time(), rng).values():
                recs += r
        kept = traffic.sample(recs, 100, rng)
        ratio = traffic.bits(recs) / float(traffic.bits(kept))
        self.assertTrue(70 < ratio < 140, ratio)
        self.assertEqual(traffic.sample(recs, 1, rng), recs)


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.bind(("127.0.0.1", 0))
        self.rx.settimeout(0.3)
        self.st = state.baseline()
        self.st.update(bind=False, port=self.rx.getsockname()[1])
        self.sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)    # where the sites' routers send, unread
        self.sink.bind(("127.0.0.1", 0))

    def tearDown(self):
        self.rx.close()
        self.sink.close()

    def engine(self, seed, sites_to=None):
        eng = Engine(seed=seed)
        self.addCleanup(eng.close)
        eng.agent_port = (sites_to or self.sink).getsockname()[1]
        return eng

    def drain(self, ids=None):
        """Everything received. ids, when given, collects each sender (its socket): the Palo Alto firewall uses
        source ID 1 as PAN-OS does, so templates are kept per sender, as a collector keeps them per exporter."""
        templates, recs = {}, []
        try:
            while True:
                pkt, addr = self.rx.recvfrom(65535)
                hdr, got = netflow.decode(pkt, templates.setdefault(addr, {}))
                recs += got
                if ids is not None and got:
                    ids.add(addr)
        except socket.timeout:
            return recs

    def test_sends_decodable_flow_from_every_device(self):
        eng = self.engine(3, sites_to=self.rx)
        t0 = 1_900_000_000.0
        self.st["sites"] = {s["id"]: t0 - 900 for s in sites.SITES}     # every site quiet, so every router talks
        sent = sum(eng.tick(1.0, t0 + i, self.st) for i in range(5))
        ids = set()
        got = self.drain(ids)
        self.assertGreater(sent, 20)
        self.assertEqual(len(got), sent)
        self.assertTrue(all(r["bytes"] >= r["pkts"] > 0 for r in got))
        self.assertEqual(len(ids), len(sites.devices()))   # the labs' three and the sites' five, each its own exporter

    def test_lab_2_sends_only_edge_rtr_01_somewhere_else(self):
        eng = self.engine(5)
        other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        other.bind(("127.0.0.1", 0))
        other.settimeout(0.3)
        self.addCleanup(other.close)
        self.st["ports"] = {"edge-rtr-01": other.getsockname()[1]}
        for i in range(5):
            eng.tick(1.0, 1_900_000_000.0 + i, self.st)
        ids, moved = set(), set()
        self.drain(ids)
        edge = 1 + list(eng.devices).index("edge-rtr-01")
        try:
            templates = {}
            while True:
                hdr, got = netflow.decode(other.recvfrom(65535)[0], templates)
                if got:
                    moved.add(hdr["source_id"])
        except socket.timeout:
            pass
        self.assertEqual(moved, {edge})
        self.assertEqual(len(ids), 2)                       # the other two still send to the agent's port

    def test_the_sites_keep_sending_to_the_agent_whatever_a_lab_does(self):
        eng = self.engine(4, sites_to=self.rx)
        t0 = 1_900_000_000.0
        self.st.update(port=self.sink.getsockname()[1], sample={d: 100 for d in site.DEVICES},
                       sites={s["id"]: t0 - 900 for s in sites.SITES})
        for i in range(3):
            eng.tick(1.0, t0 + i, self.st)
        ids = set()
        got = self.drain(ids)
        self.assertEqual(len(ids), len(sites.SITES))
        self.assertFalse([r for r in got if r["src"].startswith(("10.1.", "10.2."))])

    def test_a_port_change_takes_effect_on_the_next_tick(self):
        eng = self.engine(4)
        eng.tick(1.0, time.time(), self.st)
        self.drain()
        other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        other.bind(("127.0.0.1", 0))
        self.st["port"] = other.getsockname()[1]
        other.close()
        for _ in range(3):
            eng.tick(1.0, time.time(), self.st)
        self.assertEqual(self.drain(), [])

    def test_stats_follow_a_change_within_the_window(self):
        eng = self.engine(6)
        t0 = 1_900_000_000.0
        eng.since = t0
        for i in range(60):
            eng.tick(1.0, t0 + i, self.st)
        quiet = eng.stats(t0 + 60)["devices"]["edge-rtr-01"]["true_bps"]
        self.st["scenario"] = {"name": "cold", "start": t0 + 60, "end": t0 + 9999}
        for i in range(60, 150):
            eng.tick(1.0, t0 + i, self.st)
        self.drain()
        busy = eng.stats(t0 + 150)["devices"]["edge-rtr-01"]["true_bps"]
        self.assertGreater(busy, 8 * quiet)
        self.assertGreater(busy, 25e6)            # the case's own rate, not an average since the start

    def test_stats_show_the_gap_sampling_makes(self):
        eng = self.engine(5)
        self.st["sample"]["core-sw-01"] = 100
        t0 = time.time()
        eng.since = t0
        for i in range(200):
            eng.tick(1.0, t0 + i, self.st)
        self.drain()
        d = eng.stats(t0 + 200)["devices"]
        self.assertEqual(d["edge-rtr-01"]["true_bps"], d["edge-rtr-01"]["sent_bps"])
        self.assertGreater(d["core-sw-01"]["true_bps"], 20 * d["core-sw-01"]["sent_bps"])


    def test_the_branch_link_goes_down_and_comes_back_with_its_news(self):
        news = []

        class Events(object):
            collector = None

            def link(self, device, ip, idx, ifname, alias, up, uptime, now):
                news.append((device, idx, up))

            def everyday(self, devices, interval, now):
                pass

            def close(self):
                pass

        eng = self.engine(7)
        eng.events = Events()
        t0 = 1_800_000_000.0
        self.st["sites"] = {"branch": t0 + 2}                 # its trouble starts two seconds in
        for i in range(4):
            if i == 3:
                self.st["sites"] = {"branch": t0 + 3 - sites.EVENT}    # and ends a second later
            eng.tick(1.0, t0 + i, self.st)
        self.drain()
        self.assertEqual(news, [("branch-edge-01", 1, False), ("branch-edge-01", 1, True)])
        self.assertEqual(eng.link[("branch-edge-01", 1)], (1, t0 + 3))
        self.assertEqual(eng.link[("branch-edge-01", 2)][0], 1)
        self.assertGreater(eng.counters[("branch-edge-01", 3)][2], 0)    # out to the branch's users, while it was up
        self.assertGreater(eng.load["web-edge-01"], 0)


class LabsTest(unittest.TestCase):
    def test_each_fault_changes_exactly_what_it_should(self):
        want = {1: set(), 2: {"ports"}, 6: {"sites"}, 7: {"sites"},
                8: {"sites"}, 10: {"scenario"}, 11: {"snmp"}, 12: {"sites"}, 13: {"sites"}}
        self.assertEqual(set(labs.LABS), set(want))
        for n, lab in labs.LABS.items():
            st, base = state.baseline(), state.baseline()
            lab["fault"](st)
            changed = {k for k in base if st[k] != base[k]}
            self.assertEqual(changed, want[n], n)
            if "sites" in changed:                      # a site's lab starts that site's trouble, now
                self.assertEqual(list(st["sites"]), [s["id"] for s in sites.SITES if s["lab"] == n])
                self.assertTrue(sites.active(sites.BY_ID[list(st["sites"])[0]], st["sites"], time.time()))

    def test_every_lab_is_complete(self):
        for n, lab in labs.LABS.items():
            self.assertTrue(lab["title"] and lab["ticket"] and len(lab["hints"]) == 3, n)
            for topic in lab["answers"]:
                self.assertIn(topic, labs.QUESTIONS)
        for topic in labs.QUESTIONS:
            self.assertTrue(labs.answer(0, topic))

    def test_ticket_and_status_never_give_the_fault_away(self):
        for n, words in GIVEAWAYS.items():
            st = state.baseline()
            st["lab"] = n
            labs.LABS[n]["fault"](st)
            if st.get("scenario"):
                st["scenario"].update(start=0, end=2e10)
            state.save(st)
            text = run("ticket")[1] + run("status")[1] + run("labs")[1] + run("hint")[1]
            for w in words:
                self.assertNotIn(w.lower(), text.lower(), "lab %d leaks %r" % (n, w))

    def test_the_sites_lines_in_status_never_give_a_lab_away(self):
        t0 = 1_800_000_000.0
        for now in (t0, t0 + 300, t0 + 700, t0 + 1250, t0 + 1799):
            for epochs in ({}, {"branch": now - 30}):
                text = "\n".join(cli._sites_lines({"sites": epochs}, now)).lower()
                for n, words in GIVEAWAYS.items():
                    for w in words:
                        self.assertNotIn(w.lower(), text, "the sites' lines leak %r (lab %d)" % (w, n))
        self.assertIn("trouble now", "\n".join(cli._sites_lines({"sites": {"slow": t0}}, t0 + 5)))

    def test_a_site_lab_says_where_to_look_in_the_portal(self):
        st = state.baseline()
        st["lab"] = 12
        state.save(st)
        text = run("ticket")[1]
        self.assertIn("Branch outage", text)
        self.assertIn("branch-edge-01", text)

    def test_the_customer_can_be_wrong(self):
        self.assertNotIn("2055", labs.answer(2, "port"))            # what she believes, not what the router does
        self.assertIn("10.1.0.1", labs.answer(2, "ips"))            # but she tells the truth when asked the right thing


class ScenarioTest(unittest.TestCase):
    def run_case(self, name, seconds=120, age=0):
        rng, now = random.Random(7), 1_800_000_000.0
        st = {"scenario": {"name": name, "start": now - age, "end": now + 9999}}
        out = {}
        for i in range(seconds):
            for dev, recs in traffic.scenario(st, 1.0, now + i, rng).items():
                out.setdefault(dev, []).extend(recs)
        return out

    def test_scan_is_one_source_many_ports_one_packet_each(self):
        recs = [r for r in self.run_case("scan", seconds=60)["core-sw-01"] if r["src"] == site.SCANNER]
        self.assertGreater(len({r["dport"] for r in recs}), 500)
        self.assertEqual({r["pkts"] for r in recs}, {1})
        self.assertTrue(all(r["flags"] == traffic.SYN for r in recs))

    def test_cold_case_is_a_server_sending_out_on_port_22(self):
        recs = [r for r in self.run_case("cold", seconds=30)["edge-rtr-01"] if r["src"] == site.DB_SERVER]
        self.assertEqual({(r["dst"], r["dport"]) for r in recs}, {(site.COLD_DEST, 22)})
        self.assertEqual({(r["in_if"], r["out_if"]) for r in recs}, {(5, 2)})     # out to the ISP

    def test_a_case_sends_nothing_before_it_starts_or_after_it_ends(self):
        st = {"scenario": {"name": "cold", "start": 2000.0, "end": 3000.0}}
        rng = random.Random(9)
        for now, want in ((1000.0, False), (2500.0, True), (3500.0, False)):
            recs = sum((v for v in traffic.scenario(st, 1.0, now, rng).values()), [])
            self.assertEqual(any(r["dst"] == site.COLD_DEST for r in recs), want, now)

    def test_the_cases_that_moved_to_the_sites_send_nothing_here(self):
        self.assertEqual(set(traffic.SCENARIO_MINUTES), {"scan", "cold"})
        rng = random.Random(10)
        for i in range(600):
            self.assertEqual(traffic.scenario({"scenario": None}, 1.0, 1e9 + i, rng), {})

    def test_case_addresses_follow_the_course_rules(self):
        import ipaddress
        docs = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
        for ip in (site.COLD_DEST,):
            self.assertTrue(any(ipaddress.ip_address(ip) in n for n in docs), ip)
        # The one exception (Brian, Dec 11, 2026): the updates come from a real Microsoft address, so Kentik's
        # built-in enrichment has something to name.
        self.assertTrue(ipaddress.ip_address(sites.UPDATE_SERVER) in ipaddress.ip_network("13.64.0.0/11"))
        self.assertEqual((sites.BAD_HOST, blast.S3), ("143.255.14.147", "52.217.94.208"))   # case 2: C2 and S3
        self.assertIn(sites.TRAIL_LAPTOP, sites.users(sites.BY_ID["dns"]))
        self.assertIn(site.SCANNER, site.hosts("branch_users"))


class SnmpTest(unittest.TestCase):
    def test_request_is_a_v2c_get_for_the_host_name(self):
        pkt = snmp.get_request("kentik-ro")
        self.assertEqual(pkt[0], 0x30)
        self.assertIn(b"kentik-ro", pkt)
        self.assertIn(bytes([0x06, 0x08, 0x2B, 6, 1, 2, 1, 1, 5, 0]), pkt)      # 1.3.6.1.2.1.1.5.0
        self.assertIn(b"\xa0", pkt)                                              # a GetRequest

    def test_asks_a_responder_and_reads_its_answer(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        srv.bind(("127.0.0.1", 0))
        self.addCleanup(srv.close)

        def serve():
            pkt, addr = srv.recvfrom(4096)
            if b"right" not in pkt:
                return                                                            # a real agent stays silent
            vb = snmp._tlv(0x30, snmp._oid(snmp.SYS_NAME) + snmp._tlv(0x04, b"lab-host"))
            pdu = snmp._tlv(0xA2, snmp._int(1) + snmp._int(0) + snmp._int(0) + snmp._tlv(0x30, vb))
            srv.sendto(snmp._tlv(0x30, snmp._int(1) + snmp._tlv(0x04, b"right") + pdu), addr)

        import threading
        for community, want in (("right", "lab-host"), ("wrong", None)):
            t = threading.Thread(target=serve)
            t.start()
            self.assertEqual(snmp.test(community, port=srv.getsockname()[1], timeout=0.5), want)
            if want is None:
                snmp.test("right", port=srv.getsockname()[1], timeout=0.5)       # let the responder finish
            t.join()

    def test_the_customer_gives_the_old_string_first(self):
        self.assertIn(snmp.WRONG_COMMUNITY, labs.answer(11, "snmp"))
        self.assertIn(snmp.COMMUNITY, labs.answer(11, "changes"))


class CliTest(unittest.TestCase):
    def test_hints_step_and_stop_at_the_last(self):
        st = state.baseline()
        st["lab"] = 2
        state.save(st)
        self.assertIn("Hint 1 of 3", run("hint")[1])
        self.assertIn("Hint 3 of 3", run("hint", "9")[1])

    def test_commands_that_change_things_ask_for_sudo(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        for argv in (["up"], ["down"], ["start", "1"], ["tell", "port", "9995"]):
            rc, text = run(*argv)
            self.assertEqual(rc, 1)
            self.assertIn("sudo python3 lab.py", text)

    def test_fix_has_the_customer_fix_lab_2_and_only_labs_with_a_fix(self):
        if os.geteuid() != 0:
            self.skipTest("fix needs root")
        st = state.baseline()
        st["lab"] = 2
        labs.LABS[2]["fault"](st)
        state.save(st)
        rc, text = run("fix")
        self.assertEqual((rc, state.load()["ports"]), (0, {}))
        self.assertIn("edge-rtr-01", text)
        st = state.baseline()
        st["lab"] = 6
        state.save(st)
        self.assertEqual(run("fix")[0], 1)

    def test_ask_lists_questions_then_answers(self):
        state.save(state.baseline())
        self.assertIn("lab.py ask port", run("ask")[1])
        self.assertIn("9995", run("ask", "port")[1])


if __name__ == "__main__":
    unittest.main()
