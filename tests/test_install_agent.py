"""install-agent.sh: the Universal Agent on an upstart host (Ubuntu 14.04, such as linux-server-gns3), and
--remove, which takes it off again.

The script runs in a scratch folder (KLAB_ROOT) with stand-ins for upstart's initctl and, for --remove, for
systemctl, pgrep, pkill, getent, userdel, groupdel, dpkg-query and ss, so these tests check what it writes and
what it asks the host to do, without a real agent or a real 14.04 host."""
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

# Stand-ins for the commands the script runs. Each logs its call to calls.log (initctl to initctl.log too), and
# files in KLAB_ROOT say what the host has: running (the agent's service is up), broken (it won't start),
# strays (more programs running from /opt/kentik), stubborn (they ignore a plain kill), passwd and group (the
# accounts), userprocs (a program running as kentik), userstuck (userdel always fails), dpkg (the packages) and
# ss (what listens).
STUBS = {
    "initctl": """echo "$*" >> "$KLAB_ROOT/initctl.log"
case "$1" in
  status) if [ -e "$KLAB_ROOT/running" ]; then echo "kagent start/running, process 4242"; else echo "kagent stop/waiting"; fi ;;
  start|restart) [ -e "$KLAB_ROOT/broken" ] || touch "$KLAB_ROOT/running" ;;
  stop) rm -f "$KLAB_ROOT/running" ;;
esac
exit 0""",
    "systemctl": """case "$1" in
  is-active) [ -e "$KLAB_ROOT/running" ]; exit $? ;;
  stop) rm -f "$KLAB_ROOT/running" ;;
esac
exit 0""",
    "pgrep": """[ -e "$KLAB_ROOT/running" ] || [ -e "$KLAB_ROOT/strays" ]""",
    "pkill": """case "$*" in
  *"-u kentik"*) rm -f "$KLAB_ROOT/userprocs" ;;
  -KILL*) rm -f "$KLAB_ROOT/strays" ;;
  *) [ -e "$KLAB_ROOT/stubborn" ] || rm -f "$KLAB_ROOT/strays" ;;
esac
exit 0""",
    "getent": """[ -e "$KLAB_ROOT/$1" ] && grep "^$2:" "$KLAB_ROOT/$1\"""",
    "userdel": """if [ -e "$KLAB_ROOT/userprocs" ] || [ -e "$KLAB_ROOT/userstuck" ]; then
  echo "userdel: user $1 is currently used by process 4243" >&2; exit 8
fi
grep -v "^$1:" "$KLAB_ROOT/passwd" > "$KLAB_ROOT/passwd.new"; mv "$KLAB_ROOT/passwd.new" "$KLAB_ROOT/passwd\"""",
    "groupdel": """grep -v "^$1:" "$KLAB_ROOT/group" > "$KLAB_ROOT/group.new"; mv "$KLAB_ROOT/group.new" "$KLAB_ROOT/group\"""",
    "dpkg-query": """[ -e "$KLAB_ROOT/dpkg" ] && cat "$KLAB_ROOT/dpkg"; exit 0""",
    "ss": """[ -e "$KLAB_ROOT/ss" ] && cat "$KLAB_ROOT/ss"; exit 0""",
}
LOOKS = ("pgrep", "getent", "dpkg-query", "ss", "initctl status", "systemctl is-active")   # calls that change nothing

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
        for name, body in STUBS.items():
            fake = os.path.join(self.bin, name)
            with open(fake, "w") as f:
                f.write('#!/bin/bash\necho "%s $*" >> "$KLAB_ROOT/calls.log"\n%s\n' % (name, body))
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

    def read(self, name):
        with open(self.path(name)) as f:
            return f.read()

    def write(self, name, text=""):
        with open(self.path(name), "w") as f:
            f.write(text)

    def calls(self):
        with open(self.path("initctl.log")) as f:
            return [line.strip() for line in f]

    def actions(self):
        """Every call that changes something, in order."""
        if not os.path.exists(self.path("calls.log")):
            return []
        return [c for c in self.read("calls.log").splitlines() if not c.startswith(LOOKS)]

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

    def test_options(self):
        rc, out = self.run_script("--help")
        self.assertEqual(rc, 0, out)
        self.assertIn("--remove", out)
        rc, out = self.run_script("--rmove")
        self.assertEqual(rc, 1)
        self.assertIn("no such option: --rmove", out)
        rc, out = self.run_script("--remove", INSTALLER)
        self.assertEqual(rc, 1)
        self.assertIn("takes no install command", out)
        rc, out = self.run_script("curl", "-fsSL")                   # a command pasted without its quotes
        self.assertEqual(rc, 1)
        self.assertIn("one argument, in single quotes", out)
        self.assertFalse(os.path.exists(self.path("opt")))
        self.assertEqual(self.actions(), [])

    # ---- --remove

    def agent_on_upstart(self):
        """A host after install-agent.sh: the agent running under upstart, its user, group and logs."""
        rc, out = self.run_script(INSTALLER)
        self.assertEqual(rc, 0, out)
        self.write("passwd", "root:x:0:0:root:/root:/bin/bash\nkentik:x:998:998::/opt/kentik:/usr/sbin/nologin\n")
        self.write("group", "root:x:0:\nkentik:x:998:\n")
        os.makedirs(self.path("var", "log", "upstart"))
        self.write(os.path.join("var", "log", "upstart", "kagent.log"), "started\n")
        self.write(os.path.join("var", "log", "upstart", "kagent.log.1.gz"))
        for log in ("initctl.log", "calls.log"):
            if os.path.exists(self.path(log)):
                os.remove(self.path(log))

    def test_removes_the_agent_from_an_upstart_host(self):
        self.agent_on_upstart()
        rc, out = self.run_script("--remove", stdin="yes\n")
        self.assertEqual(rc, 0, out)
        for line in ("the agent, running now", "/etc/init/kagent.conf", "its files, /opt/kentik",
                     "/var/log/upstart/kagent.log", "its user, kentik", "Type yes"):
            self.assertIn(line, out)
        self.assertNotIn("kagent.service", out)                      # install-agent.sh took it out already
        for gone in (("opt", "kentik"), ("etc", "init", "kagent.conf"), ("var", "log", "upstart", "kagent.log"),
                     ("var", "log", "upstart", "kagent.log.1.gz")):
            self.assertFalse(os.path.exists(self.path(*gone)), gone)
        self.assertNotIn("kentik", self.read("passwd"))
        self.assertNotIn("kentik", self.read("group"))
        self.assertIn("root:x:0:0", self.read("passwd"))
        # Stop the job before its file goes, so upstart doesn't start it again.
        self.assertEqual(self.actions(), ["initctl stop kagent", "initctl reload-configuration",
                                          "userdel kentik", "groupdel kentik"])
        self.assertIn("The Universal Agent is off this host.", out)
        self.assertIn("In your portal, delete the old agent", out)
        self.assertIn("install it again: sudo bash install-agent.sh", out)

    def test_removes_the_agent_from_a_systemd_host(self):
        rc, out = self.run_script(INSTALLER, init="systemd")       # Kentik's installer sets up its own service
        self.assertEqual(rc, 0, out)
        self.write("running")
        rc, out = self.run_script("--remove", "--yes", init="systemd")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("Type yes", out)
        self.assertIn("Stopped the agent.", out)
        self.assertFalse(os.path.exists(self.path("etc", "systemd", "system", "kagent.service")))
        self.assertFalse(os.path.exists(self.path("opt", "kentik")))
        self.assertEqual(self.actions(), ["systemctl stop kagent", "systemctl disable kagent",
                                          "systemctl daemon-reload", "systemctl reset-failed kagent"])

    def test_nothing_to_remove(self):
        rc, out = self.run_script("--remove")
        self.assertEqual(rc, 0, out)
        self.assertIn("nothing to remove", out)
        self.assertNotIn("Type yes", out)
        self.assertEqual(self.actions(), [])

    def test_asks_first_and_removes_nothing_without_a_yes(self):
        self.agent_on_upstart()
        for answer, says in (("no\n", "Nothing removed."), ("", "no answer, so nothing was removed")):
            rc, out = self.run_script("--remove", stdin=answer)
            self.assertEqual(rc, 1, out)
            self.assertIn(says, out)
        self.assertIn("--remove --yes", out)                         # how to skip the question
        self.assertTrue(os.path.exists(self.path("opt", "kentik", "bin", "kagent")))
        self.assertTrue(os.path.exists(self.path("etc", "init", "kagent.conf")))
        self.assertIn("kentik", self.read("passwd"))
        self.assertEqual(self.actions(), [])

    def test_stops_what_still_runs_and_frees_the_user(self):
        self.agent_on_upstart()
        for name in ("strays", "stubborn", "userprocs"):
            self.write(name)
        rc, out = self.run_script("--remove", "-y")
        self.assertEqual(rc, 0, out)
        kdir = self.path("opt", "kentik") + "/"
        self.assertEqual(self.actions(), ["initctl stop kagent", "initctl reload-configuration",
                                          "pkill -f " + kdir, "pkill -KILL -f " + kdir,
                                          "userdel kentik", "pkill -KILL -u kentik", "userdel kentik",
                                          "groupdel kentik"])
        self.assertIn("Stopped what was still running from /opt/kentik.", out)
        self.assertIn("Removed its user: kentik", out)

    def test_says_what_it_couldnt_remove(self):
        self.agent_on_upstart()
        self.write("userstuck")
        rc, out = self.run_script("--remove", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn("Not everything came off", out)
        self.assertIn("currently used by process 4243", out)
        self.assertIn("sudo userdel kentik", out)
        self.assertNotIn("groupdel kentik", self.actions())
        self.assertFalse(os.path.exists(self.path("opt", "kentik")))

    def test_leaves_a_persons_own_kentik_account(self):
        self.agent_on_upstart()
        self.write("passwd", "kentik:x:1001:1001:Kentik Fan:/home/kentik:/bin/bash\n")
        rc, out = self.run_script("--remove", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("The user kentik stays", out)
        self.assertNotIn("its user, kentik", out)
        self.assertIn("kentik:x:1001", self.read("passwd"))
        self.assertNotIn("userdel kentik", self.actions())
        self.assertNotIn("groupdel kentik", self.actions())
        self.assertFalse(os.path.exists(self.path("opt", "kentik")))

    def test_leaves_a_package_to_apt(self):
        self.agent_on_upstart()
        self.write("dpkg", "install ok installed bash\ninstall ok installed kagent\nunknown ok not-installed kentik-old\n")
        rc, out = self.run_script("--remove", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn("sudo apt-get purge kagent", out)
        self.assertNotIn("kentik-old", out)
        self.assertTrue(os.path.exists(self.path("opt", "kentik", "bin", "kagent")))
        self.assertEqual(self.actions(), [])

    def test_says_what_else_holds_the_flow_port(self):
        self.agent_on_upstart()
        self.write("ss", "State  Recv-Q Send-Q Local Address:Port Peer Address:Port\n"
                         "UNCONN 0      0      *:9995             *:*     users:((\"python3\",pid=77,fd=3))\n"
                         "UNCONN 0      0      *:5353             *:*     users:((\"avahi\",pid=78,fd=3))\n")
        rc, out = self.run_script("--remove", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("still listens on UDP 9995", out)
        self.assertIn('"python3",pid=77', out)
        self.assertNotIn("5353", out)

    def test_installs_again_after_a_remove(self):
        self.agent_on_upstart()
        rc, out = self.run_script("--remove", "--yes")
        self.assertEqual(rc, 0, out)
        rc, out = self.run_script(stdin=INSTALLER + "\n")
        self.assertEqual(rc, 0, out)
        self.assertIn("paste it here", out)
        self.assertIn("The agent is running", out)
        with open(self.path("etc", "init", "kagent.conf")) as f:
            self.assertEqual(f.read(), JOB)


if __name__ == "__main__":
    unittest.main()
