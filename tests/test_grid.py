"""The Grid offline site: the Palo Alto firewall's PAN-OS NetFlow (panos.py) and the grid story (grid.py).

Ported from Brian's grid lab in presentation-hub (labs/grid-lab), whose template packet was matched to a capture of a
real PAN-OS firewall."""
import binascii
import random
import socket
import struct
import unittest

from klab import grid, netflow, panos, sites

# The eight template flowsets from a capture of a real PAN-OS firewall's NetFlow export (field IDs and lengths only).
REAL_TEMPLATE_FLOWSETS = (
    "0000004c0100001100010008000200040004000100050001000600010007000200080004000a0004000b0002000c0004"
    "000e0004001500040016000400200002003d00010094000800e900010000005c01040015000100080002000400040001"
    "00050001000600010007000200080004000a0004000b0002000c0004000e0004001500040016000400200002003d0001"
    "0094000800e9000100e1000400e2000400e3000200e400020000004c0102001100010008000200040004000100050001"
    "0006000100070002001b0010000a0004000b0002001c0010000e0004001500040016000400200002003d000100940008"
    "00e900010000005c01060015000100080002000400040001000500010006000100070002001b0010000a0004000b0002"
    "001c0010000e0004001500040016000400200002003d00010094000800e9000101190010011a001000e3000200e40002"
    "000000580101001400010008000200040004000100050001000600010007000200080004000a0004000b0002000c0004"
    "000e0004001500040016000400200002003d00010094000800e90001015a0004dd7d0020dd7e00400000006801050018"
    "00010008000200040004000100050001000600010007000200080004000a0004000b0002000c0004000e000400150004"
    "0016000400200002003d00010094000800e9000100e1000400e2000400e3000200e40002015a0004dd7d0020dd7e0040"
    "0000005801030014000100080002000400040001000500010006000100070002001b0010000a0004000b0002001c0010"
    "000e0004001500040016000400200002003d00010094000800e90001015a0004dd7d0020dd7e00400000006801070018"
    "000100080002000400040001000500010006000100070002001b0010000a0004000b0002001c0010000e000400150004"
    "0016000400200002003d00010094000800e9000101190010011a001000e3000200e40002015a0004dd7d0020dd7e0040"
)
T0 = 1800000000.0       # :00 on the clock: the site's trouble is at :25 and :55


def story(*phases, seed=7, step=5.0):
    """[(phase, seconds)] -> the firewall's records, in order."""
    rng = random.Random(seed)
    g, now, out = None, T0, []
    for name, secs in phases:
        if g is None:
            g = grid.Grid(name, now, rng)
        g.set_phase(name, now)
        t = 0.0
        while t < secs:
            now += step
            t += step
            out += [(name, r) for r in g.tick(step, now)]
    return out


def is_grid(r):
    return grid.SYD_MEMBER in (r["src"], r["dst"]) and r["dport"] in (grid.VPN_PORT, grid.KEYX_PORT) or \
        r["sport"] in (grid.VPN_PORT, grid.KEYX_PORT) and grid.SYD_MEMBER in (r["src"], r["dst"])


class PanosTest(unittest.TestCase):
    def test_the_template_is_ipv4_enterprise(self):
        self.assertEqual([t for t, _ in panos.FIELDS],
                         [1, 2, 4, 5, 6, 7, 8, 10, 11, 12, 14, 21, 22, 32, 61, 148, 233, 346, 56701, 56702])
        lens = dict(panos.FIELDS)
        self.assertEqual((lens[1], lens[10], lens[14], lens[56701], lens[56702]), (8, 4, 4, 32, 64))
        self.assertEqual(panos.REC_LEN, 155)

    def test_the_template_packet_matches_a_real_firewall_byte_for_byte(self):
        pkt = panos.template_packet(7, 0.0, 1000.0)
        self.assertEqual(struct.unpack("!HH", pkt[:4]), (9, 8))
        self.assertEqual(struct.unpack("!I", pkt[16:20])[0], 1, "source ID 1")
        self.assertEqual(binascii.hexlify(pkt[20:]).decode(), REAL_TEMPLATE_FLOWSETS)

    def test_one_flowset_per_record_and_every_field_comes_back(self):
        recs = [r for _, r in story(("moving", 30), ("denied", 120))]
        pkts = panos.data_packets(recs, 5, 0.0, 1000.0)
        tm = {}
        panos.decode(panos.template_packet(4, 0.0, 1000.0), tm)
        got = []
        for i, pkt in enumerate(pkts):
            self.assertLessEqual(len(pkt), panos.MAX_PAYLOAD)
            self.assertEqual(struct.unpack("!I", pkt[12:16])[0], 5 + i)
            n = struct.unpack("!H", pkt[2:4])[0]
            self.assertEqual(len(pkt), 20 + 159 * n, "one 159-byte flowset per record, no padding")
            got += panos.decode(pkt, tm)
        self.assertEqual(len(got), len(recs))
        for a, b in zip(recs, got):
            for k in ("src", "dst", "sport", "dport", "proto", "in_if", "out_if", "pkts", "bytes", "event", "flow_id",
                      "app", "user"):
                self.assertEqual(a[k], b[k], k)
            self.assertEqual(b["pen"], 25461)

    def test_the_labs_own_decoder_reads_it_too(self):
        """lab.py listen uses netflow.decode for every device, the firewall included."""
        recs = [r for _, r in story(("denied", 60))][:6]
        tm = {}
        netflow.decode(panos.template_packet(1, 0.0, 1000.0), tm)
        _, got = netflow.decode(panos.data_packets(recs, 2, 0.0, 1000.0)[0], tm)
        self.assertEqual([(r["src"], r["dport"], r["bytes"]) for r in got],
                         [(r["src"], r["dport"], r["bytes"]) for r in recs])

    def test_a_real_send(self):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(0.5)
        self.addCleanup(rx.close)
        ex = panos.Exporter("dc-fw-01", None)
        self.addCleanup(ex.close)
        recs = [r for _, r in story(("denied", 30))]
        ex.send(recs, T0, rx.getsockname())
        tm, got = {}, []
        try:
            while True:
                got += panos.decode(rx.recvfrom(65535)[0], tm)
        except socket.timeout:
            pass
        self.assertEqual(len(got), len(recs))
        self.assertEqual(ex.sent_flows, len(recs))


class GridStoryTest(unittest.TestCase):
    def test_normally_both_tunnels_send_updates_over_mpls(self):
        recs = [r for _, r in story(("normal", 180))]
        self.assertTrue(recs)
        tunnels = [r for r in recs if r["app"] == "openvpn"]
        self.assertEqual({r["event"] for r in tunnels}, {panos.UPDATED})
        self.assertEqual({r["src"] for r in tunnels if r["dst"] == grid.GRID_MASTER}, {grid.SYD_MEMBER, grid.LON_MEMBER})
        self.assertNotIn(panos.DENIED, {r["event"] for r in recs})
        self.assertEqual({r["in_if"] for r in recs if r["src"].startswith("10.70.")}, {grid.MPLS})

    def test_while_it_moves_sydney_goes_quiet_and_its_tunnel_ends(self):
        recs = story(("normal", 60), ("moving", 60))
        moving = [r for p, r in recs if p == "moving"]
        self.assertIn(panos.DELETED, {r["event"] for r in moving if r["src"] == grid.SYD_MEMBER})
        self.assertFalse([r for r in moving if r["src"].startswith("10.70.20.")])

    def test_the_grid_is_denied_on_the_new_circuit_while_the_office_is_fine(self):
        recs = [r for p, r in story(("normal", 60), ("moving", 60), ("denied", 300)) if p == "denied"]
        mine = [r for r in recs if r["src"] == grid.SYD_MEMBER]
        self.assertEqual({r["event"] for r in mine}, {panos.DENIED})
        self.assertEqual({r["dport"] for r in mine}, {grid.VPN_PORT, grid.KEYX_PORT})
        self.assertEqual({(r["in_if"], r["out_if"], r["app"]) for r in mine}, {(grid.SDWAN, 0, "not-applicable")})
        self.assertIn(sum(1 for r in mine if r["dport"] == grid.VPN_PORT), (30, 31))     # every 10 s, the first at once
        self.assertIn(sum(1 for r in mine if r["dport"] == grid.KEYX_PORT), (10, 11))    # every 30 s
        self.assertFalse([r for r in recs if r["src"] == grid.GRID_MASTER and r["dst"] == grid.SYD_MEMBER])
        office = [r for r in recs if r["src"].startswith("10.70.20.")]
        self.assertTrue(office)
        self.assertEqual({r["event"] for r in office}, {panos.CREATED, panos.DELETED})
        self.assertEqual({r["in_if"] for r in office}, {grid.SDWAN})
        self.assertTrue(all(r["user"].startswith("corp\\") for r in office))
        london = [r for r in recs if r["src"] == grid.LON_MEMBER]
        self.assertEqual({r["event"] for r in london}, {panos.UPDATED})

    def test_back_on_mpls_it_rejoins_and_catches_up(self):
        recs = [r for p, r in story(("denied", 60), ("normal", 300)) if p == "normal"]
        syd = [r for r in recs if grid.SYD_MEMBER in (r["src"], r["dst"])]
        self.assertIn((grid.KEYX_PORT, panos.CREATED), {(r["dport"], r["event"]) for r in syd})
        self.assertIn((grid.VPN_PORT, panos.CREATED), {(r["dport"], r["event"]) for r in syd})
        down = [r for r in syd if r["src"] == grid.GRID_MASTER and r["event"] == panos.UPDATED]
        self.assertGreater(down[0]["bytes"], 10 * grid.TUNNEL_RATE["down"] * grid.ACTIVE_TIMEOUT / 2)
        self.assertLess(down[-1]["bytes"], down[0]["bytes"])

    def test_the_site_clock_runs_the_story(self):
        s = sites.BY_ID["grid"]
        self.assertEqual(sites.devices()["dc-fw-01"]["kind"], "paloalto")
        for minute, want in ((10, "normal"), (25, "moving"), (27, "denied"), (34, "denied"), (36, "normal"),
                             (55, "moving"), (58, "denied"), (4, "denied"), (6, "normal")):
            a = sites.age(s, None, T0 + minute * 60)
            self.assertEqual(grid.phase(a, sites.EVENT), want, minute)

    def test_the_addresses_are_private(self):
        import ipaddress
        for ip in (grid.SYD_MEMBER, grid.LON_MEMBER, grid.GRID_MASTER, grid.APP, sites.BY_ID["grid"]["ip"]) + \
                tuple(ip for ip, _ in grid.office_hosts()):
            self.assertTrue(ipaddress.ip_address(ip).is_private, ip)


if __name__ == "__main__":
    unittest.main()
