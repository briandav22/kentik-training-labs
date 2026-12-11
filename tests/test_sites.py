"""The four sites (klab/sites.py), the made-up SNMP every device answers (snmpsim.py), and the syslog and traps
the routers send (events.py)."""
import ipaddress
import os
import random
import socket
import tempfile
import time
import unittest

os.environ.setdefault("KLAB_HOME", tempfile.mkdtemp(prefix="klab-test-"))

from klab import blast, events, site, sites, snmpsim, system   # noqa: E402

T0 = 1_800_000_000.0        # on the half hour, so each site's clock is easy to read
DOCS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]


def outside(ip):
    # Documentation ranges, and the real addresses Brian chose (Dec 11, 2026) so Kentik's enrichment names them:
    # case 1's updates (Microsoft) and case 2's C2 and S3.
    return ip in ("13.64.0.221", blast.C2, blast.S3) or any(ipaddress.ip_address(ip) in n for n in DOCS)


def run_site(sid, seconds, start_age, seed=11):
    """One site's records, starting start_age seconds into its cycle."""
    rng = random.Random(seed)
    epochs = {sid: T0 - start_age}
    out = []
    for i in range(seconds):
        out.extend(sites.generate(1.0, T0 + i, rng, epochs)[sites.BY_ID[sid]["device"]])
    return out


def bps(recs, seconds, **match):
    return 8.0 * sum(r["bytes"] for r in recs if all(r[k] == v for k, v in match.items())) / seconds


class SitesTest(unittest.TestCase):
    def test_addresses_follow_the_course_rules(self):
        for s in sites.SITES:
            self.assertTrue(ipaddress.ip_address(s["ip"]).is_private, s["id"])
            net = ipaddress.ip_network(s["users"][0])
            self.assertTrue(net.is_private)
            for u in sites.users(s):
                self.assertIn(ipaddress.ip_address(u), net)
            for label, ip, *_ in s["services"]:
                self.assertTrue(outside(ip) or ipaddress.ip_address(ip).is_private, label)
        for ip in (sites.UPDATE_SERVER, sites.BAD_HOST):
            self.assertTrue(outside(ip), ip)
        for ip in (sites.WEB_SERVER, sites.TRAIL_LAPTOP, blast.FS01, blast.PAYDB, blast.DC01):
            self.assertTrue(ipaddress.ip_address(ip).is_private, ip)

    def test_the_lab_firewall_rule_covers_the_labs_devices_and_none_of_the_sites(self):
        lab_net = ipaddress.ip_network(system.LAB_NET)
        for ip in site.alias_ips():
            self.assertIn(ipaddress.ip_address(ip), lab_net, ip)
        for ip in sites.alias_ips():
            self.assertNotIn(ipaddress.ip_address(ip), lab_net, ip)
        self.assertFalse(set(site.alias_ips()) & set(sites.alias_ips()))

    def test_eight_devices_in_six_sites(self):
        devs = sites.devices()
        self.assertEqual(list(devs), ["edge-rtr-01", "core-sw-01", "branch-rtr-01", "slow-edge-01", "dns-edge-01",
                                      "web-edge-01", "branch-edge-01", "dc-fw-01"])
        self.assertEqual({d["site"] for d in devs.values()}, set(sites.site_names()))
        self.assertEqual(len(sites.site_names()), 6)
        for name, d in devs.items():
            self.assertTrue(d["ifs"], name)
            for idx, (ifname, speed, alias) in d["ifs"].items():
                self.assertTrue(ifname.startswith(("GigabitEthernet", "Ethernet", "ethernet1/")), (name, ifname))
                self.assertGreater(speed, 0)
                self.assertTrue(alias, (name, idx))

    def test_a_sites_name_never_says_what_is_wrong(self):
        words = ["update", "storm", "beacon", "exfil", "flood", "ddos", "attack", "mpls", "lte", "backup", "link"]
        for s in sites.SITES:
            for w in words:
                self.assertNotIn(w, s["name"].lower(), s["id"])

    def test_users_stay_the_same_and_include_the_ones_a_story_needs(self):
        dns = sites.BY_ID["dns"]
        self.assertEqual(sites.users(dns), sites.users(dns))
        self.assertIn(sites.TRAIL_LAPTOP, sites.users(dns))
        self.assertEqual(len(sites.users(dns)), dns["users"][1])

    def test_the_clock(self):
        web = sites.BY_ID["web"]                             # its trouble: :20 to :30 and :50 to :00
        self.assertFalse(sites.active(web, None, T0))
        self.assertTrue(sites.active(web, None, T0 + 1200))
        self.assertTrue(sites.active(web, None, T0 + 1799))
        self.assertFalse(sites.active(web, None, T0 + 1800))
        self.assertTrue(sites.active(web, {"web": T0 + 5}, T0 + 10))      # a lab started it just now
        self.assertEqual(sites.next_change(web, {"web": T0}, T0 + 100), T0 + 600)
        self.assertEqual(sites.next_change(web, {"web": T0}, T0 + 700), T0 + 1800)
        starts = sorted(s["offset"] for s in sites.SITES)
        self.assertEqual(len(set(starts)), len(sites.SITES))  # no two sites start their trouble at once

    def test_every_record_uses_its_routers_own_interfaces(self):
        rng = random.Random(3)
        for i in range(0, 1800, 30):
            for name, recs in sites.generate(1.0, T0 + i, rng).items():
                ifs = sites.devices()[name]["ifs"]
                for r in recs:
                    self.assertIn(r["in_if"], ifs, name)
                    if r.get("event") == 3:              # a firewall's denied record has no way out: interface 0
                        self.assertEqual(r["out_if"], 0, name)
                        continue
                    self.assertIn(r["out_if"], ifs, name)
                    self.assertNotEqual(r["in_if"], r["out_if"], name)
                    self.assertTrue(r["bytes"] >= r["pkts"] > 0, name)

    def test_slow_internet_fills_its_link_only_while_its_trouble_runs(self):
        quiet, busy = run_site("slow", 60, 900), run_site("slow", 60, 0)
        self.assertLess(bps(quiet, 60, in_if=1), 40e6)
        self.assertGreater(bps(busy, 60, in_if=1), 85e6)
        self.assertLessEqual(bps(busy, 60, in_if=1), 97e6)       # never more than the 100 Mbps link carries
        pulling = {r["dst"] for r in busy if r["src"] == sites.UPDATE_SERVER}
        self.assertGreater(len(pulling), 15)

    def test_dns_alert_runs_the_blast_radius_story(self):
        laptop, c2 = blast.P0, blast.C2
        before = run_site("dns", 600, 1200)                   # the ten minutes before the block
        calls = [r for r in before if r["src"] == laptop and r["dst"] == c2]
        self.assertTrue(9 <= len(calls) <= 11, len(calls))   # once a minute
        self.assertFalse([r for r in before if r["dst"] == blast.S3 and r["src"] == laptop])
        after = run_site("dns", 300, 0)
        up = sum(r["bytes"] for r in after if r["src"] == laptop and r["dst"] == blast.S3)
        self.assertTrue(300e6 < up < 600e6, up)              # about 90 MB a minute
        read = sum(r["bytes"] for r in after if r["src"] == blast.FS01 and r["dst"] == laptop)
        self.assertTrue(300e6 < read < 700e6, read)
        tried = {r["dst"] for r in after if r["src"] == laptop and r["dport"] == 445}
        self.assertGreater(len(tried), 250)
        answered = {r["src"] for r in after if r["dst"] == laptop and r["sport"] == 445 and r["src"] != blast.FS01}
        self.assertEqual(answered, {blast.HR_HOST, blast.ENG_HOST})
        self.assertFalse([r for r in after if r["src"] == blast.PAYDB])                # payments-db never answers
        self.assertTrue([r for r in after if r["src"] == blast.HR_HOST and r["dst"] == c2])
        quiet = run_site("dns", 300, 700)                     # quarantined
        self.assertFalse([r for r in quiet if laptop in (r["src"], r["dst"]) or blast.HR_HOST == r["src"]])
        self.assertTrue(quiet)
        self.assertEqual({(r["in_if"], r["out_if"]) for r in after if r["dst"] == blast.S3}, {(2, 1), (4, 1)})

    def test_website_down_is_many_sources_one_target_one_kind_of_packet(self):
        busy = run_site("web", 20, 0)
        flood = [r for r in busy if r["dst"] == sites.WEB_SERVER and r["proto"] == 17]
        self.assertGreater(len({r["src"] for r in flood}), 300)
        self.assertEqual({r["sport"] for r in flood}, {53})
        self.assertEqual({(r["in_if"], r["out_if"]) for r in flood}, {(1, 2)})   # in from the ISP, to the DMZ
        self.assertTrue(all(outside(r["src"]) and r["src"] not in sites._KNOWN for r in flood))
        self.assertGreater(bps(flood, 20), 700e6)
        self.assertFalse([r for r in busy if r["src"] == sites.WEB_SERVER])     # the website stops answering
        quiet = run_site("web", 20, 900)
        self.assertFalse([r for r in quiet if r["proto"] == 17 and r["dst"] == sites.WEB_SERVER])
        self.assertTrue([r for r in quiet if r["src"] == sites.WEB_SERVER])

    def test_branch_outage_goes_silent_then_crawls_on_the_other_link(self):
        branch = sites.BY_ID["branch"]
        self.assertEqual(run_site("branch", 55, 0), [])                      # the first minute: nothing
        crawl = run_site("branch", 60, 120)
        self.assertFalse([r for r in crawl if 1 in (r["in_if"], r["out_if"])])
        self.assertGreater(bps(crawl, 60, in_if=2), 15e6)
        self.assertLessEqual(bps(crawl, 60, in_if=2), 0.97 * 20e6 + 1)
        quiet = run_site("branch", 60, 900)
        self.assertFalse([r for r in quiet if 2 in (r["in_if"], r["out_if"])])
        self.assertGreater(bps(quiet, 60, in_if=1), 25e6)                    # more than the other link can carry
        self.assertEqual(sites.link_down(branch, {"branch": T0}, T0 + 10), [1])
        self.assertEqual(sites.link_down(branch, {"branch": T0}, T0 + 700), [])
        for s in sites.SITES:
            if s is not branch:
                self.assertEqual(sites.link_down(s, {s["id"]: T0}, T0 + 10), [])


class SnmpSimTest(unittest.TestCase):
    NAME = "branch-edge-01"

    def setUp(self):
        dev = sites.devices()[self.NAME]
        self.counters = {(self.NAME, 1): [1000, 10, 2000, 20]}
        self.link = {(self.NAME, 1): (2, time.time() - 30)}
        self.load = {self.NAME: 5e8}
        self.srv = snmpsim.Server({self.NAME: dev}, {self.NAME: time.time() - 3600}, self.counters, self.link,
                                  self.load, port=0, listen_ip="127.0.0.1").start()
        self.addCleanup(self.srv.close)
        self.port = int(self.srv.addresses[self.NAME].rsplit(":", 1)[1])

    def ask(self, pdu, oids, community=b"public", version=1, **kw):
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        c.settimeout(0.5)
        try:
            c.sendto(snmpsim.encode_request(version, community, pdu, 7, oids, **kw), ("127.0.0.1", self.port))
            return snmpsim.decode_response(c.recvfrom(65535)[0])
        except socket.timeout:
            return None
        finally:
            c.close()

    def get(self, *oids):
        es, _, vbs = self.ask(snmpsim.GET, list(oids))
        self.assertEqual(es, 0)
        return [v for _, (_, v) in vbs]

    def test_it_says_who_it_is_and_where(self):
        descr, name, where = self.get(snmpsim.SYSTEM + (1, 0), snmpsim.SYSTEM + (5, 0), snmpsim.SYSTEM + (6, 0))
        self.assertIn(b"simulated", descr)
        self.assertEqual((name, where), (b"branch-edge-01", b"Branch outage"))
        uptime = self.get(snmpsim.SYS_UPTIME)[0]
        self.assertTrue(3500 * 100 < uptime < 3700 * 100)

    def test_interfaces_say_their_state_speed_description_and_counters(self):
        e, x = snmpsim.IF_ENTRY, snmpsim.IFX_ENTRY
        oper1, oper2, alias1, high2, hc_in1, out1 = self.get(e + (8, 1), e + (8, 2), x + (18, 1), x + (15, 2),
                                                             x + (6, 1), e + (16, 1))
        self.assertEqual((oper1, oper2), (2, 1))                  # the link the engine marked down
        self.assertEqual(alias1, b"WAN primary: MPLS, 100 Mbps")
        self.assertEqual(high2, 20)
        self.assertEqual((hc_in1, out1), (1000, 2000))
        self.counters[(self.NAME, 1)][0] += 500                   # the engine counts on: the answer follows
        self.assertEqual(self.get(x + (6, 1))[0], 1500)

    def test_a_walk_and_a_bulk_read_follow_the_tables(self):
        es, _, vbs = self.ask(snmpsim.GET_NEXT, [snmpsim.IF_ENTRY + (2,)])
        self.assertEqual(vbs[0], (snmpsim.IF_ENTRY + (2, 1), (snmpsim.OCTET_STRING, b"GigabitEthernet0/0/0")))
        es, _, vbs = self.ask(snmpsim.GET_BULK, [snmpsim.IFX_ENTRY + (1,)], max_repetitions=3)
        self.assertEqual([v for _, (_, v) in vbs], [b"Gi0/0/0", b"Gi0/0/1", b"Gi0/0/2"])

    def test_cpu_follows_the_traffic(self):
        cpu = self.get(snmpsim.CISCO_CPU + (7, 1))[0]
        self.assertTrue(34 <= cpu <= 40, cpu)                      # its base, plus 60% of half a gigabit

    def test_a_wrong_community_gets_silence_and_a_set_gets_no(self):
        self.assertIsNone(self.ask(snmpsim.GET, [snmpsim.SYSTEM + (5, 0)], community=b"private"))
        es, _, _ = self.ask(snmpsim.SET, [snmpsim.SYSTEM + (5, 0)])
        self.assertEqual(es, snmpsim.NOT_WRITABLE)
        es, ei, _ = self.ask(snmpsim.GET, [(1, 3, 6, 1, 2, 1, 99, 0)], version=0)
        self.assertEqual((es, ei), (snmpsim.NO_SUCH_NAME, 1))

    def test_a_device_it_cannot_bind_is_listed_and_skipped(self):
        devs = sites.devices()
        srv = snmpsim.Server({"slow-edge-01": dict(devs["slow-edge-01"], ip="192.0.2.1")}, {}, port=0)
        self.addCleanup(srv.close)
        self.assertEqual(srv.addresses, {})
        self.assertIn("slow-edge-01 can't answer", srv.problems[0])

    def test_a_link_trap_says_which_link_and_what_happened(self):
        _, _, vbs = snmpsim.decode_response(snmpsim.link_trap(1, "GigabitEthernet0/0/0", "WAN primary", False, 4200, 9))
        got = dict(vbs)
        self.assertEqual(got[snmpsim.SNMP_TRAP_OID], (snmpsim.OID, snmpsim.LINK_DOWN))
        self.assertEqual(got[snmpsim.IF_ENTRY + (8, 1)], (snmpsim.INTEGER, 2))
        self.assertEqual(got[snmpsim.IFX_ENTRY + (18, 1)], (snmpsim.OCTET_STRING, b"WAN primary"))


class EventsTest(unittest.TestCase):
    def setUp(self):
        self.logs = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.traps = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for s in (self.logs, self.traps):
            s.bind(("127.0.0.1", 0))
            s.settimeout(1.0)
            self.addCleanup(s.close)
        os.environ["KLAB_SYSLOG_PORT"] = str(self.logs.getsockname()[1])
        os.environ["KLAB_TRAP_PORT"] = str(self.traps.getsockname()[1])
        self.addCleanup(os.environ.pop, "KLAB_SYSLOG_PORT", None)
        self.addCleanup(os.environ.pop, "KLAB_TRAP_PORT", None)

    def sender(self):
        snd = events.Sender("127.0.0.1", bind=False, rng=random.Random(1))
        self.addCleanup(snd.close)
        return snd

    def test_a_line_reads_the_way_a_cisco_router_sends_it(self):
        when = time.mktime((2026, 12, 5, 9, 4, 7, 0, 0, -1))
        self.assertEqual(events.syslog_line("slow-edge-01", 3, "%SYS-5-CONFIG_I", 5, "Configured", when),
                         b"<189>Dec  5 09:04:07 slow-edge-01 3: %SYS-5-CONFIG_I: Configured")

    def test_a_link_change_sends_two_syslog_lines_and_a_trap(self):
        snd = self.sender()
        snd.link("branch-edge-01", "10.14.0.1", 1, "GigabitEthernet0/0/0", "WAN primary: MPLS, 100 Mbps", False,
                 4200, T0)
        first, second = (self.logs.recvfrom(4096)[0].decode() for _ in range(2))
        self.assertTrue(first.startswith("<187>"))                # local7, error
        self.assertIn("%LINK-3-UPDOWN: Interface GigabitEthernet0/0/0, changed state to down", first)
        self.assertTrue(second.startswith("<189>"))               # local7, notice
        self.assertIn("%LINEPROTO-5-UPDOWN: Line protocol on Interface GigabitEthernet0/0/0, changed state to down",
                      second)
        _, _, vbs = snmpsim.decode_response(self.traps.recvfrom(4096)[0])
        self.assertIn((snmpsim.SNMP_TRAP_OID, (snmpsim.OID, snmpsim.LINK_DOWN)), vbs)
        self.assertEqual(snd.sent, {"syslog": 2, "traps": 1})

    def test_every_device_says_once_that_it_logs_here(self):
        snd = self.sender()
        devs = sites.devices()
        snd.everyday(devs, 1.0, T0)
        got = [self.logs.recvfrom(4096)[0] for _ in devs]
        self.assertTrue(all(b"%SYS-6-LOGGINGHOST_STARTSTOP" in g for g in got))
        self.assertEqual({g.split()[3] for g in got}, {n.encode() for n in devs})
        for i in range(1, 600):                                    # then only a sign-in now and then
            snd.everyday(devs, 1.0, T0 + i)
        self.assertLess(snd.sent["syslog"] - len(devs), 10)

    def test_a_send_that_fails_never_stops_anything(self):
        snd = events.Sender("127.0.0.1", bind=True, rng=random.Random(2))
        self.addCleanup(snd.close)
        snd.link("branch-edge-01", "192.0.2.1", 1, "GigabitEthernet0/0/0", "WAN", True, 1, T0)   # not this host's
        self.assertEqual(snd.sent, {"syslog": 0, "traps": 0})


if __name__ == "__main__":
    unittest.main()
