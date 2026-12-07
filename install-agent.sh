#!/bin/bash
# Install the Kentik Universal Agent on an older lab host that runs upstart instead of systemd, such as
# linux-server-gns3 in Launchpad (Ubuntu 14.04), or take it off again to start over.
#
# Kentik's installer puts the agent in /opt/kentik, then sets it up as a systemd service, which these hosts
# can't run, so the install ends with an error. This script finishes the job (Brian's fix, Dec 3, 2026):
#   1. it runs the installer if the agent isn't there yet (paste the install command from your portal),
#   2. adds an upstart job for the agent, /etc/init/kagent.conf,
#   3. removes the systemd unit the installer left, /etc/systemd/system/kagent.service,
#   4. starts the agent and checks that it's running.
# On a host with systemd there is nothing to fix, and it says so. It's safe to run again.
#
# --remove takes the agent off again, on upstart or systemd (the steps Brian ran on Dec 7, 2026): it stops the
# agent, removes its service, /opt/kentik, its log and its kentik user, then says what to do in the portal.
# It asks first, unless you add --yes. The training labs and ~/.kentik.env stay as they are.
#
#   sudo bash install-agent.sh                       asks for the install command if the agent isn't installed
#   sudo bash install-agent.sh '<install command>'   or give it the command, in single quotes
#   sudo bash install-agent.sh --remove              takes the agent off this host, to start over
set -u

ROOT="${KLAB_ROOT:-}"                  # the tests point this at a scratch folder; on a host it stays empty
INIT="${KLAB_INIT:-$(cat /proc/1/comm 2>/dev/null)}"   # what runs as process 1: systemd, or init (upstart)
WAIT="${KLAB_WAIT:-2}"                 # seconds to give the agent to start or stop
KDIR="$ROOT/opt/kentik"
AGENT="$KDIR/bin/kagent"
JOB="$ROOT/etc/init/kagent.conf"
UNIT="$ROOT/etc/systemd/system/kagent.service"
LOGS="$ROOT/var/log/upstart"
NL='
'

say() { printf '%s\n' "$*"; }
fail() { printf 'install-agent: %s\n' "$*" >&2; exit 1; }
usage() {
  say "Installs the Kentik Universal Agent on a lab host that runs upstart (Ubuntu 14.04), or takes it off again."
  say ""
  say "  sudo bash install-agent.sh                       install it: paste the install command from your portal"
  say "  sudo bash install-agent.sh '<install command>'   or give it the command, in single quotes"
  say "  sudo bash install-agent.sh --remove              take the agent off this host, to start over"
  say "  sudo bash install-agent.sh --remove --yes        the same, without asking first"
}

MODE=install
YES=""
CMD=""
for arg in "$@"; do
  [ -z "$CMD" ] || fail "give the install command as one argument, in single quotes."
  case "$arg" in
    --remove) MODE=remove ;;
    --yes|-y) YES=1 ;;
    --help|-h) usage; exit 0 ;;
    -*) fail "no such option: $arg (see: bash install-agent.sh --help)" ;;
    *) CMD="$arg" ;;
  esac
done
if [ "$MODE" = remove ] && [ -n "$CMD" ]; then
  fail "--remove takes no install command. Remove the agent, then run this again with the command."
fi

if [ -z "$ROOT" ] && [ "$(id -u)" != 0 ]; then
  [ "$MODE" = install ] || fail "run it as root: sudo bash install-agent.sh --remove"
  fail "run it as root: sudo bash install-agent.sh"
fi

# ---- --remove: take the agent off this host
there() { [ -e "$1" ] || [ -L "$1" ]; }
running() { pgrep -f "$KDIR/" >/dev/null 2>&1; }      # the agent, and anything else run from /opt/kentik

# The installer's kentik user: a system account, or one nobody can log in as. A kentik account that a person
# made for themselves (UID 1000 or more, with a login shell) stays.
agent_user() {
  local entry="" uid="" shell=""
  entry=$(getent passwd kentik 2>/dev/null) || return 1
  uid=$(printf '%s\n' "$entry" | cut -d: -f3)
  shell=$(printf '%s\n' "$entry" | cut -d: -f7)
  [ "$uid" -gt 0 ] 2>/dev/null || return 1
  case "$shell" in */nologin|*/false) return 0 ;; esac
  [ "$uid" -lt 1000 ]
}

remove_agent() {
  local pkgs="" found="" left="" warn="" logs="" keep="" answer="" err="" still="" f=""

  # The agent installed as a package belongs to apt: don't pull its files out from under it.
  if command -v dpkg-query >/dev/null 2>&1; then
    pkgs=$(dpkg-query -W -f='${Status} ${Package}\n' 2>/dev/null |
           awk '$3 != "not-installed" && $4 ~ /kentik|kagent/ {print $4}')
  fi
  if [ -n "$pkgs" ]; then
    say "Kentik's agent is installed on this host as a package. Remove it with apt first:"
    for f in $pkgs; do say "  sudo apt-get purge $f"; done
    say "Then run this again to clear anything left."
    exit 1
  fi

  # What's here?
  if running; then found="$found  - the agent, running now$NL"; fi
  if there "$JOB"; then found="$found  - its upstart job, /etc/init/kagent.conf$NL"; fi
  if there "$UNIT"; then found="$found  - its systemd service, /etc/systemd/system/kagent.service$NL"; fi
  if [ -d "$KDIR" ]; then found="$found  - its files, /opt/kentik$NL"; fi
  for f in "$LOGS"/kagent.log*; do there "$f" && logs=1; done
  if [ -n "$logs" ]; then found="$found  - its log, /var/log/upstart/kagent.log$NL"; fi
  if agent_user; then found="$found  - its user, kentik$NL"
  elif getent passwd kentik >/dev/null 2>&1; then keep=1; fi
  if [ -z "$found" ]; then
    say "The Universal Agent isn't on this host: nothing to remove."
    exit 0
  fi

  say "This takes the Kentik Universal Agent off this host:"
  printf '%s' "$found"
  [ -z "$keep" ] || say "The user kentik stays: it looks like a person's own account, not the agent's."
  say "Your training labs and saved portal details stay as they are."
  if [ -z "$YES" ]; then
    printf 'Type yes to remove it: '
    read -r answer || [ -n "$answer" ] || { say ""; fail "no answer, so nothing was removed. To skip the question: sudo bash install-agent.sh --remove --yes"; }
    case "$answer" in
      [yY]|[yY][eE][sS]) ;;
      *) say "Nothing removed."; exit 1 ;;
    esac
  fi
  say ""

  # 1. Stop the agent's service, before its job file goes: upstart would start it again otherwise.
  if [ "$INIT" = systemd ]; then
    if command -v systemctl >/dev/null 2>&1; then
      systemctl is-active --quiet kagent 2>/dev/null && systemctl stop kagent >/dev/null 2>&1 && say "Stopped the agent."
      systemctl disable kagent >/dev/null 2>&1
    fi
  elif command -v initctl >/dev/null 2>&1; then
    initctl status kagent 2>/dev/null | grep -q "start/" && initctl stop kagent >/dev/null 2>&1 && say "Stopped the agent."
  fi

  # 2. The service's files
  if there "$JOB"; then rm -f "$JOB" && say "Removed its upstart job: /etc/init/kagent.conf"; fi
  if there "$UNIT"; then rm -f "$UNIT" && say "Removed its systemd service: /etc/systemd/system/kagent.service"; fi
  if [ "$INIT" = systemd ]; then
    if command -v systemctl >/dev/null 2>&1; then
      systemctl daemon-reload >/dev/null 2>&1
      systemctl reset-failed kagent >/dev/null 2>&1
    fi
  elif command -v initctl >/dev/null 2>&1; then
    initctl reload-configuration >/dev/null 2>&1
  fi

  # 3. Anything still running from /opt/kentik: ask it to stop, then make it.
  if running; then
    pkill -f "$KDIR/" >/dev/null 2>&1
    sleep "$WAIT"
    if running; then pkill -KILL -f "$KDIR/" >/dev/null 2>&1; sleep "$WAIT"; fi
    if running; then left="$left  - programs still running from /opt/kentik. See them with: ps -ef | grep /opt/kentik$NL"
    else say "Stopped what was still running from /opt/kentik."; fi
  fi

  # 4. Its files and log
  if [ -d "$KDIR" ]; then
    rm -rf -- "$KDIR"
    if there "$KDIR"; then left="$left  - its files. Remove them with: sudo rm -rf /opt/kentik$NL"
    else say "Removed its files: /opt/kentik"; fi
  fi
  if [ -n "$logs" ]; then rm -f -- "$LOGS"/kagent.log* && say "Removed its log: /var/log/upstart/kagent.log"; fi

  # 5. Its user, once nothing runs as it, and the user's own group
  if agent_user; then
    if ! userdel kentik >/dev/null 2>&1; then
      pkill -KILL -u kentik >/dev/null 2>&1                    # a program still running as kentik stops userdel
      sleep "$WAIT"
      err=$(userdel kentik 2>&1)
    fi
    if getent passwd kentik >/dev/null 2>&1; then
      left="$left  - its user (${err:-userdel failed}). Remove it with: sudo userdel kentik$NL"
    else
      say "Removed its user: kentik"
      f=$(getent group kentik 2>/dev/null)
      if [ -n "$f" ] && [ -z "$(printf '%s\n' "$f" | cut -d: -f4)" ]; then
        groupdel kentik >/dev/null 2>&1 && say "Removed its group: kentik"
      fi
    fi
  fi

  # 6. Anything still on the agent's flow port?
  if command -v ss >/dev/null 2>&1; then
    still=$(ss -ulnp 2>/dev/null | grep -E ':9995[[:space:]]')
    if [ -n "$still" ]; then
      warn="Something else still listens on UDP 9995, the agent's flow port. Stop it before you install the agent again:$NL$still"
    fi
  fi

  say ""
  if [ -n "$left" ]; then
    say "Not everything came off. Still here:"
    printf '%s' "$left"
    say "Ask your instructor if you're not sure."
  else
    say "The Universal Agent is off this host."
  fi
  [ -z "$warn" ] || say "$warn"
  say ""
  say "Next:"
  say "  1. In your portal, delete the old agent: it doesn't run anywhere now."
  say "  2. When you're ready, install it again: sudo bash install-agent.sh"
  say "     Then authorize the new agent and turn on its four capabilities, the same as the first time."
  say "  3. If you saved the old agent's ID for NMS, save the new one, then point the lab's devices at it:"
  say "     python3 lab.py portal set"
  say "     python3 lab.py onboard --update"
  [ -z "$left" ] || exit 1
}

if [ "$MODE" = remove ]; then
  remove_agent
  exit 0
fi

# ---- 1. The agent itself, from Kentik's installer
if [ ! -x "$AGENT" ]; then
  cmd="$CMD"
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
sleep "$WAIT"
if initctl status kagent 2>/dev/null | grep -q "start/running"; then
  say "The agent is running: $(initctl status kagent)"
  say ""
  say "Next: authorize the agent in your portal. Then check that it listens for flow:"
  say "  sudo ss -ulnp | grep 9995"
else
  fail "the agent didn't start. Look at /var/log/upstart/kagent.log, or ask your instructor."
fi
