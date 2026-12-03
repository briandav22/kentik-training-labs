#!/bin/bash
# Install the Kentik Universal Agent on an older lab host that runs upstart instead of systemd, such as
# linux-server-gns3 in Launchpad (Ubuntu 14.04).
#
# Kentik's installer puts the agent in /opt/kentik, then sets it up as a systemd service, which these hosts
# can't run, so the install ends with an error. This script finishes the job (Brian's fix, Dec 3, 2026):
#   1. it runs the installer if the agent isn't there yet (paste the install command from your portal),
#   2. adds an upstart job for the agent, /etc/init/kagent.conf,
#   3. removes the systemd unit the installer left, /etc/systemd/system/kagent.service,
#   4. starts the agent and checks that it's running.
# On a host with systemd there is nothing to fix, and it says so. It's safe to run again.
#
#   sudo bash install-agent.sh                       asks for the install command if the agent isn't installed
#   sudo bash install-agent.sh '<install command>'   or give it the command, in single quotes
set -u

ROOT="${KLAB_ROOT:-}"                  # the tests point this at a scratch folder; on a host it stays empty
INIT="${KLAB_INIT:-$(cat /proc/1/comm 2>/dev/null)}"   # what runs as process 1: systemd, or init (upstart)
AGENT="$ROOT/opt/kentik/bin/kagent"
JOB="$ROOT/etc/init/kagent.conf"
UNIT="$ROOT/etc/systemd/system/kagent.service"

say() { printf '%s\n' "$*"; }
fail() { printf 'install-agent: %s\n' "$*" >&2; exit 1; }

if [ -z "$ROOT" ] && [ "$(id -u)" != 0 ]; then
  fail "run it as root: sudo bash install-agent.sh"
fi

# ---- 1. The agent itself, from Kentik's installer
if [ ! -x "$AGENT" ]; then
  cmd="${1:-}"
  if [ -z "$cmd" ]; then
    say "The Universal Agent isn't installed on this host yet."
    say "Copy the agent's Linux install command from your Kentik portal, paste it here and press Enter:"
    read -r cmd || true
    # A command copied over several lines ends each line but the last with a backslash: read the rest too.
    while [ "${cmd%\\}" != "$cmd" ] && IFS= read -r more; do cmd="$cmd
$more"; done
  fi
  [ -n "$cmd" ] || fail "no install command. Copy it from your portal, then run this again."
  say ""
  say "Running Kentik's installer."
  [ "$INIT" = systemd ] || say "On this host it ends with an error about the service: that's expected."
  say ""
  bash -c "$cmd" || true
  say ""
  [ -x "$AGENT" ] || fail "the installer didn't put the agent in /opt/kentik. Check the command and this host's internet access, then run this again."
fi
say "The agent is installed: /opt/kentik/bin/kagent"

# ---- 2. Anything to fix? On a systemd host the installer's own service works.
if [ "$INIT" = systemd ]; then
  say "This host runs systemd, so Kentik's installer sets up the agent's service itself: nothing to fix."
  say "Check it with: systemctl status kagent"
  exit 0
fi
command -v initctl >/dev/null 2>&1 || fail "this host has neither systemd nor upstart (initctl). Ask your instructor."

# ---- 3. An upstart job that runs the agent
mkdir -p "$(dirname "$JOB")"
cat > "$JOB" <<'EOF'
description "Kentik Agent"

start on (local-filesystems and net-device-up IFACE!=lo)
stop on runlevel [!2345]

respawn
respawn limit 100 300

limit nofile 524288 524288
oom score -500

env K_ROOT=/opt/kentik
env K_RELEASE_CHANNEL=stable

exec /opt/kentik/bin/kagent agent run
EOF
say "Added the upstart job: /etc/init/kagent.conf"

# ---- 4. The systemd unit the installer left, which this host can't use
if [ -e "$UNIT" ]; then
  rm -f "$UNIT"
  say "Removed the leftover service: /etc/systemd/system/kagent.service"
fi

# ---- 5. Start it (or restart it, if it was already running) and check
initctl reload-configuration
if initctl status kagent 2>/dev/null | grep -q "start/running"; then
  initctl restart kagent >/dev/null
else
  initctl start kagent >/dev/null
fi
sleep "${KLAB_WAIT:-2}"
if initctl status kagent 2>/dev/null | grep -q "start/running"; then
  say "The agent is running: $(initctl status kagent)"
  say ""
  say "Next: authorize the agent in your portal. Then check that it listens for flow:"
  say "  sudo ss -ulnp | grep 9995"
else
  fail "the agent didn't start. Look at /var/log/upstart/kagent.log, or ask your instructor."
fi
