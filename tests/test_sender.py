"""The background sender: status without sudo sees one that runs as root, and up restarts one left from an older
copy of the labs (Brian, Dec 6, 2026: after a git pull, up kept the old sender, which had only three devices)."""
import contextlib
import io
import os
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault("KLAB_HOME", tempfile.mkdtemp(prefix="klab-test-"))

from klab import cli, state, system   # noqa: E402


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = cli.main(list(argv))
    return rc, out.getvalue()


class SenderTest(unittest.TestCase):
    def setUp(self):
        state.save(state.baseline())
        self.pidfile = state.path("sender.pid")
        self.addCleanup(self.clean)

    def clean(self):
        for name in ("sender.pid", "sender.log"):
            try:
                os.remove(state.path(name))
            except OSError:
                pass

    def started(self, seconds_ago):
        with open(self.pidfile, "w") as f:
            f.write("4242")
        t = time.time() - seconds_ago
        os.utime(self.pidfile, (t, t))

    def up(self):
        """sudo python3 lab.py up --no-portal, with a pretend sender 4242 running and nothing done to this host."""
        alive = [True]

        def kill(pid, sig):
            self.assertEqual(pid, 4242)
            if sig == 0:
                if not alive[0]:
                    raise ProcessLookupError(3, "No such process")
                return
            alive[0] = False

        sender = mock.Mock(pid=5151)
        sender.poll.return_value = None
        with mock.patch("os.geteuid", return_value=0), \
                mock.patch.object(system, "aliases", return_value=[]), \
                mock.patch.object(cli.os, "kill", side_effect=kill), \
                mock.patch.object(cli.subprocess, "Popen", return_value=sender) as popen, \
                mock.patch.object(cli.time, "sleep"):
            rc, text = run("up", "--no-portal")
        return rc, text, popen, alive[0]

    def test_status_without_sudo_sees_a_sender_that_runs_as_root(self):
        self.started(0)
        with mock.patch.object(cli.os, "kill", side_effect=PermissionError(1, "Operation not permitted")):
            self.assertEqual(cli._pid(), 4242)
        with mock.patch.object(cli.os, "kill", side_effect=ProcessLookupError(3, "No such process")):
            self.assertIsNone(cli._pid())

    def test_up_restarts_a_sender_from_before_an_update(self):
        self.started(10 * 365 * 86400)               # long before the code here last changed
        rc, text, popen, alive = self.up()
        self.assertEqual(rc, 0, text)
        self.assertIn("older copy of the labs", text)
        self.assertIn("The lab network is up: 7 devices in 5 sites", text)
        self.assertFalse(alive)
        popen.assert_called_once()
        with open(self.pidfile) as f:
            self.assertEqual(f.read(), "5151")

    def test_up_leaves_a_sender_started_since(self):
        self.started(-60)                             # after the code's last change
        rc, text, popen, alive = self.up()
        self.assertEqual(rc, 0, text)
        self.assertIn("already running", text)
        self.assertTrue(alive)
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
