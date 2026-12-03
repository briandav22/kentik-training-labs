"""install-agent.sh: the Universal Agent on an upstart host (Ubuntu 14.04, such as linux-server-gns3).

The script runs in a scratch folder (KLAB_ROOT) with a stand-in for upstart's initctl, so these tests check
what it writes and what it asks upstart to do, without a real agent or a real 14.04 host."""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

LABS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(LABS, "install-agent.sh")

JOB = """description "Kentik Agent"

start on (local-filesystems and net-device-up IFACE!=lo)
stop on runlevel [!2345]

respawn
respawn limit 100 300

limit nofile 524288 524288
oom score -500

env K_ROOT=/opt/kentik
env K_RELEASE_CHANNEL=stable

exec /opt/kentik/bin/kagent agent run
"""

# A stand-in for initctl: it logs each call, and remembers whether kagent is running.
INITCTL = """#!/bin/bash
echo "$*" >> "$KLAB_ROOT/initctl.log"
case "$1" in
  status) if [ -e "$KLAB_ROOT/running" ]; then echo "kagent start/running, process 4242"; else echo "kagent stop/waiting"; fi ;;
  start|restart) [ -e "$KLAB_ROOT/broken" ] || touch "$KLAB_ROOT/running" ;;
esac
exit 0
"""

# What Kentik's installer does on these hosts, as far as this script cares: it puts the agent in
# /opt/kentik, leaves a systemd unit behind, and fails at the end.
INSTALLER = ('mkdir -p "$KLAB_ROOT/opt/kentik/bin" "$KLAB_ROOT/etc/systemd/system" && '
             'printf "#!/bin/sh\\n" > "$KLAB_ROOT/opt/kentik/bin/kagent" && chmod +x "$KLAB_ROOT/opt/kentik/bin/kagent" && '
             'echo "[Unit]" > "$KLAB_ROOT/etc/systemd/system/kagent.service" && '
             'echo "Failed to execute operation: No such file or directory" && exit 1')


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class InstallAgentTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="klab-agent-")
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.bin)
        fake = os.path.join(self.bin, "initctl")
        with open(fake, "w") as f:
            f.write(INITCTL)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_script(self, *args, stdin="", init="init"):
        env = dict(os.environ, KLAB_ROOT=self.root, KLAB_WAIT="0", KLAB_INIT=init,
                   PATH=self.bin + os.pathsep + os.environ.get("PATH", ""))
        p = subprocess.Popen(["bash", SCRIPT] + list(args), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env=env, universal_newlines=True)
        out, _ = p.communicate(stdin)
        return p.returncode, out

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def calls(self):
        with open(self.path("initctl.log")) as f:
            return [line.strip() for line in f]

    def test_the_script_is_valid_bash(self):
        self.assertEqual(subprocess.call(["bash", "-n", SCRIPT]), 0)

    def test_installs_then_moves_the_agent_to_upstart(self):
        rc, out = self.run_script(stdin=INSTALLER + "\n")          # pasted at the prompt
        self.assertEqual(rc, 0, out)
        self.assertIn("paste it here", out)
        self.assertIn("that's expected", out)
        with open(self.path("etc", "init", "kagent.conf")) as f:
            self.assertEqual(f.read(), JOB)
        self.assertFalse(os.path.exists(self.path("etc", "systemd", "system", "kagent.service")))
        self.assertEqual(self.calls(), ["reload-configuration", "status kagent", "start kagent", "status kagent", "status kagent"])
        self.assertIn("The agent is running", out)
        self.assertIn("authorize the agent in your portal", out)

    def test_reads_a_command_pasted_over_several_lines(self):
        pasted = INSTALLER.replace(" && ", " && \\\n  ")              # each line but the last ends with a backslash
        self.assertGreater(pasted.count("\n"), 2)
        rc, out = self.run_script(stdin=pasted + "\n")
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.exists(self.path("etc", "init", "kagent.conf")))

    def test_a_systemd_host_needs_no_fix(self):
        rc, out = self.run_script(INSTALLER, init="systemd")
        self.assertEqual(rc, 0, out)
        self.assertIn("nothing to fix", out)
        self.assertNotIn("that's expected", out)
        self.assertFalse(os.path.exists(self.path("etc", "init", "kagent.conf")))
        self.assertTrue(os.path.exists(self.path("etc", "systemd", "system", "kagent.service")))
        self.assertFalse(os.path.exists(self.path("initctl.log")))

    def test_takes_the_install_command_as_an_argument(self):
        rc, out = self.run_script(INSTALLER)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("paste it here", out)

    def test_an_installed_agent_only_gets_the_fix(self):
        self.run_script(INSTALLER)
        os.remove(self.path("initctl.log"))
        rc, out = self.run_script()                                  # again: no prompt, a restart this time
        self.assertEqual(rc, 0, out)
        self.assertNotIn("paste it here", out)
        self.assertIn("restart kagent", self.calls())

    def test_says_so_when_the_installer_didnt_install(self):
        rc, out = self.run_script("echo 'curl: (6) Could not resolve host' && exit 6")
        self.assertEqual(rc, 1)
        self.assertIn("didn't put the agent in /opt/kentik", out)
        self.assertFalse(os.path.exists(self.path("etc", "init", "kagent.conf")))

    def test_asks_again_when_nothing_is_pasted(self):
        rc, out = self.run_script(stdin="\n")
        self.assertEqual(rc, 1)
        self.assertIn("no install command", out)

    def test_says_so_when_the_agent_wont_start(self):
        open(self.path("broken"), "w").close()
        rc, out = self.run_script(INSTALLER)
        self.assertEqual(rc, 1)
        self.assertIn("/var/log/upstart/kagent.log", out)


if __name__ == "__main__":
    unittest.main()
