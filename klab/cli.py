"""The lab command: python3 lab.py <command>."""
import argparse
import os
import signal
import socket
import struct
import subprocess
import sys
import time
from typing import Dict, List, Optional

from . import labs, netflow, sflow, site, sites, snmp, state, system, traffic

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLOWS = {"netflow": "NetFlow v9", "sflow": "sFlow"}


def _pid() -> Optional[int]:
    try:
        with open(state.path("sender.pid")) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except PermissionError:         # running as root: status without sudo may not signal it, but it's there
        return pid
    except OSError:
        return None
    return pid


def _stop(pid: int) -> None:
    """Stop the sender and wait for it to go, so "nothing is left" is true."""
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not _pid():
            return
        time.sleep(0.1)
    os.kill(pid, signal.SIGKILL)
    time.sleep(0.2)


def _sender_is_older() -> bool:
    """Was the running sender started before this copy of the labs was updated (a git pull since)? Then it is
    still running the old code, which may not even have the devices or the flow kind the state asks for."""
    try:
        started = os.path.getmtime(state.path("sender.pid"))
        folder = os.path.join(ROOT, "klab")
        newest = max(os.path.getmtime(os.path.join(folder, n)) for n in os.listdir(folder) if n.endswith(".py"))
    except (OSError, ValueError):
        return False
    return newest > started


def _need_root(what: str) -> bool:
    if os.geteuid() != 0:
        print("This needs sudo:  sudo python3 lab.py %s" % what, file=sys.stderr)
        return True
    return False


def _free_snmp_port() -> bool:
    """Something on this host answering SNMP on every address leaves UDP 161 to no device. If it is the host's
    snmpd, make it answer on 127.0.0.1 only (lab 11 still works); `down` puts it back. True if it moved."""
    held = snmp.every_address()
    if not held:
        return False
    pid, name = held
    if name != "snmpd":
        print("%s (pid %d) answers SNMP on every address of this host, so the lab's devices can't answer SNMP. "
              "Flow, syslog and traps still work. For NMS, stop it, then run this again." % (name, pid))
        return False
    problem = snmp.listen_local()
    if problem:
        print("This host's snmpd answers SNMP on every address, so the lab's devices can't answer SNMP. " + problem
              + " Flow, syslog and traps still work.", file=sys.stderr)
        return False
    print("This host's snmpd answered SNMP on every address, so the lab's devices couldn't. It answers on "
          "127.0.0.1 only now; sudo python3 lab.py down puts it back.")
    return True


def _ticket(n: int) -> None:
    lab = labs.LABS[n]
    print("\n  Lab %d: %s" % (n, lab["title"]))
    print("  From: %s\n" % labs.CUSTOMER)
    for line in lab["ticket"]:
        print("    " + line)
    where = next((s for s in sites.SITES if s["lab"] == n), None)
    if where:
        print("\n  In your portal this is the site %s (%s, %s).\n  What happens there started again just now, "
              "and comes back every half hour." % (where["name"], where["device"], where["ip"]))
    print("\n  Ask the customer:   python3 lab.py ask")
    print("  Stuck?              python3 lab.py hint")
    print("  Think it's fixed?   sudo python3 lab.py check\n")


def cmd_up(args) -> int:
    if _need_root("up"):
        return 1
    problems = system.aliases()
    if problems:
        print("Couldn't add the devices' addresses to loopback:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 1
    os.makedirs(state.home(), exist_ok=True)
    st = state.load()
    was = st.get("flow", "netflow")
    flow = getattr(args, "flow", None) or was        # NetFlow unless asked; a choice stays until it's changed
    if flow != was or not os.path.exists(state.path("state.json")):
        st["flow"] = flow
        if flow == "sflow" and st.get("lab") == 5:
            st["lab"], st["sample"] = 0, state.baseline()["sample"]
            print("Lab 5 only works when the lab network sends NetFlow, so it is closed now.")
        state.save(st)
    moved = _free_snmp_port()
    pid = _pid()
    if pid and _sender_is_older():
        _stop(pid)
        pid = None
        print("The lab network was running an older copy of the labs, from before your last update. "
              "It starts again with this one.")
    elif pid and moved:
        _stop(pid)
        pid = None
        print("The lab network starts again, so its devices answer SNMP.")
    if pid:
        if flow != was:
            print("The lab network is running. Its devices send %s from now on, instead of %s."
                  % (FLOWS[flow], FLOWS[was]))
        else:
            print("The lab network is already running, sending %s. See: python3 lab.py status" % FLOWS[flow])
    else:
        log = open(state.path("sender.log"), "a")
        p = subprocess.Popen([sys.executable, "-m", "klab.engine"], cwd=ROOT, stdout=log, stderr=log,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        with open(state.path("sender.pid"), "w") as f:
            f.write(str(p.pid))
        time.sleep(1.2)
        if p.poll() is not None:
            print("The sender stopped straight away. See %s" % state.path("sender.log"), file=sys.stderr)
            return 1
        print("The lab network is up: %d devices in %d sites are sending %s."
              % (len(sites.devices()), len(sites.site_names()), FLOWS[flow]))
    if getattr(args, "no_portal", False):
        return 0
    from . import onboard, portal
    cfg = portal.load()
    if not (cfg["email"] and cfg["token"]):
        print("\nNext, add them to your portal. Save your portal's details, then run this again:\n"
              "  python3 lab.py portal set\n  sudo python3 lab.py up")
        return 0
    print()
    if not onboard.onboard(cfg, flow=flow, switched=flow != was):
        print("\nThe lab network runs anyway. When that's fixed:  python3 lab.py onboard")
        return 1
    print("\nA new portal takes 15 to 20 minutes to show the devices' traffic. Meanwhile:  python3 lab.py status")
    return 0


def cmd_onboard(args) -> int:
    """Add the labs' sites and devices to your portal (only what's missing), or show what would be sent."""
    from . import onboard, portal
    cfg = portal.load()
    flow = state.load().get("flow", "netflow")
    if args.dry_run:
        onboard.dry_run(cfg, flow=flow)
        return 0
    if args.check:
        return 0 if onboard.check(cfg) else 1
    return 0 if onboard.onboard(cfg, update=args.update, flow=flow) else 1


def cmd_down(args) -> int:
    if _need_root("down"):
        return 1
    pid = _pid()
    if pid:
        _stop(pid)
    st = state.load()
    problem = system.firewall(int(st["port"]), False) or system.firewall(site.AGENT_PORT, False)
    if st.get("snmp"):
        problem = snmp.configure(False) or problem
    system.aliases(remove=True)
    problem = snmp.restore_listen() or problem          # snmpd answers where it did before up or lab 11
    clean = state.baseline()
    clean["flow"] = st.get("flow", "netflow")       # NetFlow or sFlow is a choice, not something a lab left behind
    state.save(clean)
    for name in ("sender.pid", "stats.json"):
        try:
            os.remove(state.path(name))
        except OSError:
            pass
    if problem:
        print(problem, file=sys.stderr)
    print("The lab network is down. Nothing of it is left on this host.")
    return 0


def cmd_start(args) -> int:
    if _need_root("start %d" % args.lab):
        return 1
    if args.lab != 0 and args.lab not in labs.LABS:
        print("No lab %d. See: python3 lab.py labs" % args.lab, file=sys.stderr)
        return 1
    old = state.load()
    if args.lab == 5 and old.get("flow") == "sflow":
        print("Lab 5 only works when the lab network sends NetFlow. Switch to it, then start the lab:\n"
              "  sudo python3 lab.py up --flow netflow\n  sudo python3 lab.py start 5", file=sys.stderr)
        return 1
    st = state.baseline()
    st["collector"], st["bind"] = old.get("collector", "127.0.0.1"), old.get("bind", True)
    st["flow"] = old.get("flow", "netflow")
    st["sites"] = dict(old.get("sites") or {})           # the sites keep their clocks whatever the lab
    st["lab"] = args.lab
    if args.lab:
        labs.LABS[args.lab]["fault"](st)
    if st.get("scenario"):
        name = st["scenario"]["name"]
        delay = (args.after if args.after is not None else 360) * 60 if name == "scan" else 0
        begin = time.time() + delay
        st["scenario"].update(start=begin, end=begin + 60 * traffic.SCENARIO_MINUTES[name])
    if st.get("snmp") or old.get("snmp"):
        if st.get("snmp") and not snmp.installed():
            print("This lab needs the snmpd package on this host. Install it, then run this again:\n"
                  "  sudo apt-get install -y snmpd", file=sys.stderr)
            return 1
        problem = snmp.configure(bool(st.get("snmp")))
        if problem:
            print("snmpd: " + problem, file=sys.stderr)
            return 1
    problem = system.firewall(int(old["port"]), False) or system.firewall(site.AGENT_PORT, st["firewall"])
    if problem:
        print(problem, file=sys.stderr)
        return 1
    state.save(st)
    if not _pid():
        print("Note: the lab network isn't running yet. Start it with: sudo python3 lab.py up")
    if args.lab == 0:
        print("Back to a healthy network: every device sends from its Flow IP to UDP %d." % site.AGENT_PORT)
    elif args.lab == 9:
        mins = int((st["scenario"]["start"] - time.time()) / 60)
        print("Tonight's event is armed: it starts in about %s and runs for %d minutes.\n"
              "Leave the lab network running. The ticket arrives in the morning."
              % ("%d hours" % round(mins / 60.0) if mins >= 90 else "%d minute%s" % (max(1, mins), "" if mins <= 1 else "s"),
                 traffic.SCENARIO_MINUTES["scan"]))
    else:
        _ticket(args.lab)
    return 0


def cmd_snmp(args) -> int:
    if args.action != "test" or not args.community:
        print("Ask this host its name over SNMP, the way the agent would:\n  python3 lab.py snmp test <community>",
              file=sys.stderr)
        return 1
    got = snmp.test(args.community)
    if got is None:
        print("No answer from 127.0.0.1 with community %r.\n"
              "The community string is wrong, or SNMP isn't running on this host." % args.community)
        return 1
    print("This host answered: its name is %r. That community string works." % got)
    return 0


def cmd_agent(args) -> int:
    """Read the flow proxy's plain-text status page. Seen on Universal Agent 5.0.29 (Nov 2026): it lists the
    sending addresses the agent has heard from, and which of them match no device in Kentik."""
    try:
        s = socket.create_connection(("127.0.0.1", 9996), timeout=3)
    except OSError:
        print("Nothing answered on 127.0.0.1:9996. This agent may not have a status page, or it isn't running.")
        return 1
    s.settimeout(3)
    chunks = []
    try:
        while True:
            data = s.recv(65535)
            if not data:
                break
            chunks.append(data)
    except OSError:
        pass
    finally:
        s.close()
    text = b"".join(chunks).decode(errors="replace").strip()
    print(text or "The agent's status page was empty.")
    return 0


def cmd_ticket(args) -> int:
    n = state.load()["lab"]
    if not n:
        print("No lab is open. Start one: sudo python3 lab.py start 1")
        return 0
    _ticket(n)
    return 0


def cmd_labs(args) -> int:
    cur = state.load()["lab"]
    for n, lab in sorted(labs.LABS.items()):
        print("  %d  %s%s" % (n, lab["title"], "   (open now)" if n == cur else ""))
    print("  0  a healthy network, no problem")
    return 0


def cmd_ask(args) -> int:
    st = state.load()
    n = st["lab"]
    if not args.topic:
        print("What do you want to ask the customer?")
        for t, q in labs.QUESTIONS.items():
            print("  python3 lab.py ask %-9s %s" % (t, q))
        return 0
    print("%s: %s" % (labs.CUSTOMER.split(",")[0], labs.answer(n, args.topic, st.get("flow", "netflow"))))
    return 0


def cmd_tell(args) -> int:
    if _need_root("tell " + " ".join(args.request)):
        return 1
    st, r = state.load(), args.request
    who = labs.CUSTOMER.split(",")[0]
    if len(r) == 2 and r[0] == "port" and r[1].isdigit() and 0 < int(r[1]) < 65536:
        system.firewall(int(st["port"]), False)
        st["port"] = int(r[1])
        st["ports"] = {}                                # all three, edge-rtr-01 included
        if st["firewall"]:
            system.firewall(st["port"], True)
        print("%s: Done. All three devices now export to UDP %d." % (who, st["port"]))
    elif len(r) == 3 and r[0] == "source" and r[1] in site.DEVICES and r[2] in ("loopback", "interface"):
        st["source"][r[1]] = "ip" if r[2] == "loopback" else "other_ip"
        d = site.DEVICES[r[1]]
        print("%s: Done. %s now exports from %s (%s)." % (
            who, r[1], d["source"] if r[2] == "loopback" else d["other_source"], d[st["source"][r[1]]]))
    else:
        print("Things you can ask the customer to change:\n"
              "  sudo python3 lab.py tell port <number>                      export to a different UDP port\n"
              "  sudo python3 lab.py tell source <device> loopback|interface   export from a different address",
              file=sys.stderr)
        return 1
    state.save(st)
    return 0


def cmd_fix(args) -> int:
    """The customer fixes what the open lab found, when the lab offers that (lab 2)."""
    if _need_root("fix"):
        return 1
    st = state.load()
    n = st["lab"]
    fix = labs.LABS[n].get("fix") if n else None
    if not fix:
        print("No lab with a fix is open. This one is yours to find and fix.", file=sys.stderr)
        return 1
    print("%s: %s" % (labs.CUSTOMER.split(",")[0], fix(st)))
    state.save(st)
    print("Now check your work: sudo python3 lab.py check")
    return 0


def cmd_hint(args) -> int:
    n = state.load()["lab"]
    if not n:
        print("No lab is open.")
        return 0
    hints = labs.LABS[n]["hints"]
    k = max(1, min(args.n, len(hints)))
    print("Hint %d of %d: %s" % (k, len(hints), hints[k - 1]))
    if k < len(hints):
        print("More:  python3 lab.py hint %d" % (k + 1))
    return 0


def cmd_check(args) -> int:
    st = state.load()
    n = st["lab"]
    if not n:
        print("No lab is open.")
        return 0
    if os.geteuid() != 0 and n == 4:
        return 1 if _need_root("check") else 0
    if not _pid():
        print("The lab network isn't running. Start it: sudo python3 lab.py up")
        return 1
    ok, lines = labs.LABS[n]["check"](st)
    print(("Solved on this host." if ok else "Not yet.") if n != 5 and n not in labs.SCENARIO_LABS
          else "Check this one in Kentik.")
    for line in lines:
        print("  " + line)
    return 0 if ok else 1


def _age(secs: float) -> str:
    secs = int(secs)
    return "%dh %02dm" % (secs // 3600, secs % 3600 // 60) if secs >= 3600 else "%dm %02ds" % (secs // 60, secs % 60)


def _sites_lines(st: Dict, now: float) -> List[str]:
    """Each site, its router, and whether its trouble is on. Never what the trouble is."""
    out = ["Sites:       each one's trouble comes back every half hour, for ten minutes"]
    out.append("  %-14s %-14s %-10s %s" % (sites.LAB_SITE, "", "", "edge-rtr-01, core-sw-01, branch-rtr-01: the labs"))
    for s in sites.SITES:
        on = sites.active(s, st.get("sites"), now)
        left = sites.next_change(s, st.get("sites"), now) - now
        out.append("  %-14s %-14s %-10s %s" % (s["name"], s["device"], s["ip"],
                                             "trouble now, %s left" % _age(left) if on else
                                             "quiet, trouble again in %s" % _age(left)))
    return out


def cmd_status(args) -> int:
    st, stats, pid = state.load(), state.read_json("stats.json"), _pid()
    n = st["lab"]
    now = time.time()
    sflow_on = st.get("flow") == "sflow"
    print("Lab network: %s" % ("running, sending %s" % FLOWS[st.get("flow", "netflow")] if pid
                               else "stopped  (sudo python3 lab.py up)"))
    print("Open lab:    %s" % ("%d, %s" % (n, labs.LABS[n]["title"]) if n else "none"))
    if pid:
        for line in _sites_lines(st, now):
            print(line)
    if pid and stats:
        print("Sending for: %s" % _age(stats["updated"] - stats["since"]))
        sent_sflow = stats.get("flow") == "sflow"
        for d, s in stats["devices"].items():
            print("  %-14s %7d %s" % (d, s["flows"], "sFlow samples sent (1 packet in %d)" % sflow.rate(d)
                                      if sent_sflow else "flow records sent"))
        snmp_now = stats.get("snmp")
        if snmp_now is not None:
            n_ok, n_all = len(snmp_now.get("answering", [])), len(sites.devices())
            line = "SNMP:        %d of %d devices answer on UDP 161" % (n_ok, n_all)
            if snmp_now.get("holder"):
                line += "; %s holds it on every address (sudo python3 lab.py up)" % snmp_now["holder"]
            print(line)
    if args.reveal:
        print("\nFor the instructor (this gives the lab away):")
        print("  devices send to   %s:%d" % (st["collector"], st["port"]))
        for d, p in sorted((st.get("ports") or {}).items()):
            print("  %-14s sends to %s:%d instead" % (d, st["collector"], p))
        for d in site.DEVICES:
            print("  %-14s from %-10s sampling 1 in %d%s" % (d, site.DEVICES[d][st["source"][d]],
                                                           sflow.rate(d) if sflow_on else st["sample"][d],
                                                           " (sFlow, in every sample)" if sflow_on else ""))
        print("  firewall rule     %s" % ("present" if system.firewall_present(int(st["port"])) else "absent"))
        sc = st.get("scenario")
        if sc:
            when = ("starts in %s" % _age(sc["start"] - now) if now < sc["start"]
                    else "running, %s left" % _age(sc["end"] - now) if now < sc["end"] else "finished")
            print("  case traffic      %s (%s)" % (sc["name"], when))
        print("  snmp for the lab  %s" % ("on" if st.get("snmp") else "off"))
        print("  listening on %d  %s" % (st["port"], "yes" if system.listening(int(st["port"])) else "no"))
        for s in sites.SITES:
            print("  %-14s %s" % (s["name"], s["answer"]))
        snmp_st = stats.get("snmp") or {}
        if snmp_st:
            print("  made-up SNMP      %d of %d devices answer, community %s%s"
                  % (len(snmp_st.get("answering", [])), len(sites.devices()), "public",
                     "; " + "; ".join(snmp_st["problems"]) if snmp_st.get("problems") else ""))
        if stats.get("events"):
            print("  syslog and traps  %(syslog)d syslog lines, %(traps)d traps sent" % stats["events"])
        for d, s in (stats.get("devices") or {}).items():
            print("  %-14s true %.2f Mbps, exported %.2f Mbps" % (d, s["true_bps"] / 1e6, s["sent_bps"] / 1e6))
    return 0


def cmd_listen(args) -> int:
    """A stand-in for the Universal Agent, for testing the lab without one. Decodes NetFlow v9 and sFlow."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind(("0.0.0.0", args.port))
    except OSError as e:
        print("Can't listen on UDP %d: %s" % (args.port, e.strerror), file=sys.stderr)
        return 1
    s.settimeout(1.0)
    print("Listening on UDP %d. Ctrl-C to stop." % args.port)
    templates, seen, end = {}, {}, (time.time() + args.seconds if args.seconds else None)
    last = time.time()

    def line(key, c):
        return "%s: %d packets, %d %s" % (key[0], c[2], c[0], "samples" if key[1] == "sflow" else "flows")
    try:
        while end is None or time.time() < end:
            try:
                pkt, (src, _) = s.recvfrom(65535)
                if sflow.is_sflow(pkt):
                    got = [x for x in sflow.decode(pkt)["samples"] if x["type"] == "flow"]
                    kind, size = "sflow", sum(x["frame_length"] * x["rate"] for x in got)
                else:
                    _, got = netflow.decode(pkt, templates)
                    kind, size = "netflow", sum(r["bytes"] for r in got)
                c = seen.setdefault((src, kind), [0, 0, 0])
                c[0] += len(got)
                c[1] += size
                c[2] += 1
            except socket.timeout:
                pass
            except (ValueError, struct.error):
                continue
            if time.time() - last >= 5:
                last = time.time()
                print("  " + ("   ".join(line(k, v) for k, v in sorted(seen.items())) or "nothing yet"))
    except KeyboardInterrupt:
        pass
    for k, v in sorted(seen.items()):
        print("%-16s %s, %d bytes%s" % (k[0], line(k, v).split(": ", 1)[1], v[1],
                                         " (samples times their rate)" if k[1] == "sflow" else ""))
    if seen and not any(v[0] for v in seen.values()):
        print("Packets arrived but no flows were decoded yet: a NetFlow device sends its template every 30 seconds.")
    if not seen:
        print("Nothing arrived.")
    return 0


def cmd_ui(args) -> int:
    """The lab site: every lab as a tile, launched from the browser. --classroom: the class copy, for the room."""
    from . import web
    host = args.host or ("0.0.0.0" if args.classroom else "127.0.0.1")
    return web.serve(host=host, port=args.port, key=args.key, open_browser=args.open, classroom=args.classroom)


def _ask(question: str) -> str:
    try:
        return input(question)
    except (EOFError, KeyboardInterrupt):
        return ""


def cmd_portal(args) -> int:
    """Your Kentik portal's email and API token, saved on this host for the labs, and a read-only test."""
    from . import portal
    if args.action == "reset":
        from . import onboard
        ok = onboard.reset(portal.load(), ask=None if args.yes or args.dry_run else _ask, dry_run=args.dry_run)
        if ok and not args.dry_run:
            print("\nTo add them again:  sudo python3 lab.py up")
        return 0 if ok else 1
    if args.action == "forget":
        portal.forget()
        print("Removed your portal details from %s." % portal.env_path())
        return 0
    if args.action == "set":
        cfg = portal.load()
        try:
            email = input("The email you sign in to Kentik with%s: " % (" [%s]" % cfg["email"] if cfg["email"] else "")).strip()
            # Brian, Dec 7, 2026: show the token as it's typed or pasted. These are throwaway lab portals, and a
            # token you can see is one you can check for a typo.
            token = input("Your API token%s: " % (" (Enter keeps the saved one)" if cfg["token"] else "")).strip()
            region = input("Your portal's region, us or eu [%s]: " % cfg["region"]).strip()
            print("For NMS, optional (Enter skips): your Universal Agent's ID, and the name of an SNMP credential you "
                  "made in the portal (SNMP v2c, community public).")
            agent = input("  Agent ID%s: " % (" [%s]" % cfg["agent"] if cfg["agent"] else "")).strip()
            cred = input("  SNMP credential name%s: " % (" [%s]" % cfg["credential"] if cfg["credential"] else "")).strip()
        except (EOFError, KeyboardInterrupt):
            print("\nNothing saved.")
            return 1
        problem = portal.save(email or cfg["email"], token, region or cfg["region"],
                              agent or cfg["agent"], cred or cfg["credential"])
        if problem:
            print(problem, file=sys.stderr)
            return 1
        print("Saved in %s, readable only by you." % portal.env_path())
        if token:
            print("Token saved: %s   (check it against your portal)" % token)
        rc = portal.shell_file()
        if rc:
            print("Every new terminal now has them as KENTIK_EMAIL and KENTIK_API_TOKEN (%s reads the file).\n"
                  "In this terminal, run:  source %s" % (rc, portal.env_path()))
    cfg = portal.load()
    pub = portal.public(cfg)
    if not pub["connected"]:
        print("No portal details on this host yet. Add yours:  python3 lab.py portal set")
        return 1
    print("Email:   %s\nRegion:  %s\nToken:   saved%s" % (pub["email"], pub["region"].upper(),
                                                         ", ends " + pub["token_end"] if pub["token_end"] else ""))
    print("NMS:     %s" % ("agent %s, SNMP credential %r" % (pub["agent"], pub["credential"]) if pub["nms"]
                           else "not set up (optional: an agent ID and an SNMP credential's name)"))
    if pub["from_env"]:
        print("From your environment: %s" % ", ".join(pub["from_env"]))
    r = portal.test(cfg)
    print(r["message"])
    return 0 if r["ok"] else 1


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="lab.py", description="Kentik training labs: a made-up network on this host.")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("up", help="start the lab network and add it to your portal (sudo)")
    s.add_argument("--no-portal", action="store_true", help="start it, but don't add anything to your portal")
    s.add_argument("--flow", choices=sorted(FLOWS),
                   help="what every device sends: netflow (NetFlow v9, the default) or sflow (sFlow, sampled). "
                        "Kept until you change it; on a running network it switches at once")
    s.set_defaults(fn=cmd_up)
    sub.add_parser("down", help="stop it and clean up this host (sudo)").set_defaults(fn=cmd_down)
    s = sub.add_parser("status", help="is it running, and which lab is open")
    s.add_argument("--reveal", action="store_true", help="instructor: show what is really going on")
    s.set_defaults(fn=cmd_status)
    sub.add_parser("labs", help="list the labs").set_defaults(fn=cmd_labs)
    s = sub.add_parser("start", help="open a lab (sudo)")
    s.add_argument("lab", type=int)
    s.add_argument("--in", dest="after", type=float, metavar="MINUTES",
                   help="lab 9 only: start the overnight event this many minutes from now (default 360)")
    s.set_defaults(fn=cmd_start)
    s = sub.add_parser("snmp", help="test SNMP on this host: snmp test <community>")
    s.add_argument("action", nargs="?")
    s.add_argument("community", nargs="?")
    s.set_defaults(fn=cmd_snmp)
    sub.add_parser("agent", help="show what the Universal Agent says about the flow it receives").set_defaults(fn=cmd_agent)
    sub.add_parser("ticket", help="read the open lab's ticket again").set_defaults(fn=cmd_ticket)
    s = sub.add_parser("ask", help="ask the customer a question")
    s.add_argument("topic", nargs="?", choices=list(labs.QUESTIONS))
    s.set_defaults(fn=cmd_ask)
    s = sub.add_parser("tell", help="ask the customer to change something (sudo)")
    s.add_argument("request", nargs="*")
    s.set_defaults(fn=cmd_tell)
    s = sub.add_parser("hint", help="a hint for the open lab")
    s.add_argument("n", nargs="?", type=int, default=1)
    s.set_defaults(fn=cmd_hint)
    sub.add_parser("fix", help="the customer fixes what you found, in labs that offer it (sudo)").set_defaults(fn=cmd_fix)
    sub.add_parser("check", help="is the open lab solved?").set_defaults(fn=cmd_check)
    s = sub.add_parser("ui", help="the lab site in your browser (sudo to launch labs from it)")
    s.add_argument("--port", type=int, default=8090)
    s.add_argument("--host", help="where to listen (default 127.0.0.1, this host only; 0.0.0.0 with --classroom)")
    s.add_argument("--classroom", action="store_true",
                   help="the class copy, run by the instructor: the room reads the labs in a browser and runs the "
                        "commands in their own hosts' terminals")
    s.add_argument("--key", help="the key in the link (default: a new one each time)")
    s.add_argument("--open", action="store_true", help="open it in this host's browser")
    s.set_defaults(fn=cmd_ui)
    s = sub.add_parser("onboard", help="add the labs' sites and devices to your portal (only what's missing)")
    s.add_argument("--dry-run", action="store_true", help="print what would be sent; call nothing")
    s.add_argument("--check", action="store_true",
                   help="check the three devices you added by hand: there, each with its flow IP; change nothing")
    s.add_argument("--update", action="store_true",
                   help="also set the labs' devices back to how the labs add them (undoes lab fixes made in the portal)")
    s.set_defaults(fn=cmd_onboard)
    s = sub.add_parser("portal", help="your Kentik portal's email and API token for the labs: portal, portal set, "
                                      "portal forget; portal reset takes the labs' sites and devices out of it")
    s.add_argument("action", nargs="?", choices=["show", "set", "forget", "reset"], default="show")
    s.add_argument("--yes", action="store_true", help="portal reset: don't ask first")
    s.add_argument("--dry-run", action="store_true", help="portal reset: only list what it would take out")
    s.set_defaults(fn=cmd_portal)
    s = sub.add_parser("listen", help="a stand-in for the agent, for testing")
    s.add_argument("--port", type=int, default=site.AGENT_PORT)
    s.add_argument("--seconds", type=float, default=0)
    s.set_defaults(fn=cmd_listen)
    args = p.parse_args(argv)
    if not getattr(args, "fn", None):
        p.print_help()
        return 0
    try:
        return args.fn(args)
    except PermissionError:
        print("This needs sudo:  sudo python3 lab.py %s" % " ".join(argv if argv is not None else sys.argv[1:]),
              file=sys.stderr)
        return 1
