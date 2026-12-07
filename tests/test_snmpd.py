"""The host's snmpd and the made-up devices sharing UDP 161 (klab/snmp.py, `up` and `down`).

Brian's lab host, Dec 7, 2026: its snmpd answered on every address, so none of the seven devices could answer
SNMP. `up` moves snmpd to 127.0.0.1 and `down` puts it back."""
import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from klab import cli, snmp   # noqa: E402

HOST_CONF = ["# the host's own file", "agentAddress udp:161", "  AgentAddress udp6:[::1]:161", "rocommunity public",
             "#agentAddress udp:127.0.0.1:161"]


class Scratch(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.conf = os.path.join(self.dir, "snmpd.conf")
        self.write(HOST_CONF)
        self.restarts = []
        for name, value in (("CONF", self.conf), ("PROC", os.path.join(self.dir, "proc"))):
            p = mock.patch.object(snmp, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(snmp, "_restart", lambda: self.restarts.append(1) or "")
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.dir)

    def write(self, lines):
        with open(self.conf, "w") as f:
            f.write("\n".join(lines) + "\n")

    def read(self):
        with open(self.conf) as f:
            return f.read().splitlines()


class ConfTest(Scratch):
    def test_local_comments_out_the_hosts_addresses_and_adds_one(self):
        new = snmp._local(HOST_CONF)
        self.assertIn(snmp.OFF + "agentAddress udp:161", new)
        self.assertIn(snmp.OFF + "  AgentAddress udp6:[::1]:161", new)       # any case, any indent
        self.assertIn("#agentAddress udp:127.0.0.1:161", new)                 # a comment stays a comment
        self.assertEqual(new[-2:], [snmp.LISTEN_MARK, snmp.LOCAL])
        self.assertNotIn("#", snmp.LOCAL)                       # snmpd would read a comment as part of the address
        active = [ln for ln in new if ln.split() and ln.split()[0].lower() == "agentaddress"]
        self.assertEqual(active, [snmp.LOCAL])                  # snmpd adds them together: only one may be left
        self.assertEqual(snmp._local(new), new)                 # twice is the same as once
        self.assertEqual(snmp._unlocal(new), HOST_CONF)

    def test_lab_11_answers_on_localhost_and_down_puts_it_back(self):
        self.assertEqual(snmp.configure(True), "")
        on = self.read()
        self.assertIn(snmp.LOCAL, on)
        self.assertIn("rocommunity %s 127.0.0.1  %s" % (snmp.COMMUNITY, snmp.MARK), on)
        self.assertEqual(snmp.configure(False), "")             # closing lab 11 keeps the address: up may need it
        self.assertIn(snmp.LOCAL, self.read())
        self.assertFalse(any(snmp.COMMUNITY in ln for ln in self.read()))
        self.assertEqual(snmp.restore_listen(), "")
        self.assertEqual(self.read(), HOST_CONF)
        n = len(self.restarts)
        self.assertEqual(snmp.restore_listen(), "")             # nothing left to put back: no restart
        self.assertEqual(len(self.restarts), n)


class HoldersTest(Scratch):
    def proc(self, rows, pids):
        """A stand-in /proc: rows of (hex address, inode) in net/udp, and pid -> (name, [inodes])."""
        net = os.path.join(snmp.PROC, "net")
        os.makedirs(net)
        with open(os.path.join(net, "udp"), "w") as f:
            f.write("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n")
            for i, (addr, inode) in enumerate(rows):
                f.write("  %d: %s 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 %s 2 "
                        "0000000000000000 0\n" % (i, addr, inode))
        for pid, (name, inodes) in pids.items():
            fd = os.path.join(snmp.PROC, str(pid), "fd")
            os.makedirs(fd)
            for i, inode in enumerate(inodes):
                os.symlink("socket:[%s]" % inode, os.path.join(fd, str(i + 3)))
            with open(os.path.join(snmp.PROC, str(pid), "comm"), "w") as f:
                f.write(name + "\n")

    def hexip(self, a, b, c, d):
        return "%08X" % int.from_bytes(bytes([a, b, c, d]), sys.byteorder)

    def test_names_what_holds_the_port(self):
        self.proc([(self.hexip(0, 0, 0, 0) + ":00A1", "111"), (self.hexip(127, 0, 0, 1) + ":00A1", "222"),
                   (self.hexip(0, 0, 0, 0) + ":0202", "333")],
                  {812: ("snmpd", ["111"]), 900: ("python3", ["222", "333"])})
        self.assertEqual(snmp.holders(), {"0.0.0.0": (812, "snmpd"), "127.0.0.1": (900, "python3")})
        self.assertEqual(snmp.every_address(), (812, "snmpd"))
        self.assertIsNone(snmp.every_address(port=162))

    def test_nothing_there(self):
        self.assertEqual(snmp.holders(), {})                     # no /proc at all
        self.proc([(self.hexip(10, 1, 0, 1) + ":00A1", "5")], {})
        self.assertEqual(snmp.holders(), {"10.1.0.1": (0, "?")})  # a socket nobody we can see owns
        self.assertIsNone(snmp.every_address())


class ListenTest(Scratch):
    def test_moves_snmpd_to_localhost(self):
        with mock.patch.object(snmp, "holders", return_value={"127.0.0.1": (813, "snmpd")}):
            self.assertEqual(snmp.listen_local(wait=0), "")
        self.assertEqual(self.read(), snmp._local(HOST_CONF))
        self.assertEqual(len(self.restarts), 1)

    def test_puts_the_file_back_when_snmpd_still_answers_everywhere(self):
        with mock.patch.object(snmp, "holders", return_value={"0.0.0.0": (813, "snmpd")}):
            problem = snmp.listen_local(wait=0)
        self.assertIn("still answers on every address", problem)
        self.assertEqual(self.read(), HOST_CONF)
        self.assertEqual(len(self.restarts), 2)

    def test_puts_the_file_back_when_snmpd_doesnt_start(self):
        with mock.patch.object(snmp, "holders", return_value={}):
            self.assertTrue(snmp.listen_local(wait=0))
        self.assertEqual(self.read(), HOST_CONF)


class UpTest(unittest.TestCase):
    def run_free(self, held, problem=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(snmp, "every_address", return_value=held), \
                mock.patch.object(snmp, "listen_local", return_value=problem) as local, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            moved = cli._free_snmp_port()
        return moved, out.getvalue() + err.getvalue(), local.called

    def test_moves_snmpd(self):
        moved, said, called = self.run_free((812, "snmpd"))
        self.assertTrue(moved and called)
        self.assertIn("127.0.0.1 only now", said)
        self.assertIn("lab.py down puts it back", said)

    def test_leaves_anything_else_alone_and_names_it(self):
        moved, said, called = self.run_free((640, "snmpsimd"))
        self.assertFalse(moved or called)
        self.assertIn("snmpsimd (pid 640)", said)

    def test_says_when_snmpd_wont_move(self):
        moved, said, _ = self.run_free((812, "snmpd"), problem="snmpd still answers on every address.")
        self.assertFalse(moved)
        self.assertIn("still answers", said)

    def test_nothing_to_do(self):
        self.assertEqual(self.run_free(None)[:1], (False,))


if __name__ == "__main__":
    unittest.main()
