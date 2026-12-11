"""The labs. In each one the student is the SE and the lab plays the customer.

A lab is a ticket, what the customer says when asked, what is really going on (the fault), hints, and a check.
Nothing a student can print without asking for a hint may give the fault away: not the ticket, not `status`.
"""
import time
from typing import Callable, Dict, List, Tuple

from . import site, sites, snmp, system

CUSTOMER = "Maya, network lead at the customer"

BASE_ANSWERS = {
    "devices": "Three, all sending NetFlow v9: edge-rtr-01 (router), core-sw-01 (switch), branch-rtr-01 (router).",
    "ips": "Each one exports from its Loopback0: " + ", ".join(
        "%s is %s" % (n, d["ip"]) for n, d in site.DEVICES.items()) + ".",
    "port": "UDP %d, to the Universal Agent on this host." % site.AGENT_PORT,
    "sampling": "No sampling. Every packet is counted.",
    "firewall": "Nothing changed on our firewalls that I know of.",
    "changes": "Nothing has changed recently.",
    "snmp": "We don't run SNMP on anything here yet.",
}

# What the customer says instead when the lab network sends sFlow (lab.py up --flow sflow), unless a lab says otherwise.
SFLOW_ANSWERS = {
    "devices": "Three, all sending sFlow: edge-rtr-01 (router), core-sw-01 (switch), branch-rtr-01 (router).",
    "sampling": "They all run sFlow, so they sample: 1 packet in 10. Each sample says so.",
}

QUESTIONS = {
    "devices": "Which devices are sending flow?",
    "ips": "Which address does each device send from?",
    "port": "Which port do they send to?",
    "sampling": "Do any of them sample?",
    "firewall": "Is a firewall involved?",
    "changes": "What changed recently?",
    "snmp": "What are the SNMP details?",
}


def _healthy(st: Dict) -> None:
    pass


def _wrong_port(st: Dict) -> None:
    st["ports"] = {"edge-rtr-01": 2055}


def _fix_port(st: Dict) -> str:
    st["ports"] = {}
    return "Done. edge-rtr-01 now exports to UDP %d, like the other two." % st["port"]


def _wrong_source(st: Dict) -> None:
    st["source"]["edge-rtr-01"] = "other_ip"


def _firewall(st: Dict) -> None:
    st["firewall"] = True


def _sampled(st: Dict) -> None:
    st["sample"]["core-sw-01"] = 100


def _check_1(st: Dict) -> Tuple[bool, List[str]]:
    if not system.listening(st["port"]):
        return False, ["Nothing on this host is listening on UDP %d. Is the Universal Agent installed and running?"
                       % st["port"]]
    from . import portal
    cfg = portal.load()
    if not (cfg["email"] and cfg["token"]):
        return True, ["Flow is reaching the agent's port on this host.",
                      "Your portal details aren't on this host, so look in the portal yourself:",
                      "you're done when you can show each device sending, and the traffic by site, application and device."]
    r = portal.test(cfg)
    if not r["ok"]:
        return False, [r["message"]]
    ours = {portal.same(n) for n in sites.devices()}
    found = {portal.same(n) for n in r.get("devices", [])} & ours
    if len(found) < len(ours):
        return False, ["%d of the %d lab devices are in your portal. Add the rest:  python3 lab.py onboard"
                       % (len(found), len(ours))]
    return True, ["All %d lab devices are in your portal, and flow is reaching the agent." % len(ours),
                  "You're done when you can show each device sending, and the traffic by site, application and device."]


def _check_2(st: Dict) -> Tuple[bool, List[str]]:
    port = int((st.get("ports") or {}).get("edge-rtr-01") or st["port"])
    if system.listening(port):
        return True, ["edge-rtr-01 sends to UDP %d and something on this host is listening there." % port,
                      "Give it a few minutes, then look for its traffic in the portal."]
    return False, ["edge-rtr-01 is sending, but nothing on this host is listening where it sends."]


def _check_3(st: Dict) -> Tuple[bool, List[str]]:
    if st["source"]["edge-rtr-01"] == "ip":
        return True, ["edge-rtr-01 now sends from the address the customer gave you.",
                      "Give it a few minutes, then look for its traffic in the portal."]
    return False, ["On this host nothing has changed. If you fixed it in Kentik instead, that can be right too:",
                   "you're done when edge-rtr-01 shows traffic in the portal."]


def _check_4(st: Dict) -> Tuple[bool, List[str]]:
    if system.firewall_present(st["port"]):
        return False, ["Flow still isn't reaching the agent."]
    return True, ["Flow is reaching the agent again.", "Give it a few minutes, then confirm in the portal."]


def _check_5(st: Dict) -> Tuple[bool, List[str]]:
    return False, ["The fix for this one is in Kentik, so this host can't see it.",
                   "You're done when core-sw-01 and edge-rtr-01 show about the same traffic for HQ users."]


LABS = {
    1: {"title": "First look",
        "ticket": ["Our network is in your Kentik portal now. Before we look at any problem, show me around: are all",
                   "our devices in and sending, and what does our traffic look like by site, by application and by device?"],
        "fault": _healthy,
        "answers": {"devices": "Whatever your script added. Our three are in the site called Lab network; the other "
                               "four sites have one router each."},
        "check": _check_1,
        "hints": ["Start with the list of devices in your portal: are all seven there, and which are sending? "
                  "lab.py status lists them too.",
                  "In Data Explorer, show the last hour grouped by site, then by application, then by device.",
                  "The site isn't in the flow record; Kentik adds it from the device. Filter on one site, and "
                  "everything you see is that site's."]},
    2: {"title": "Still nothing",
        # Brian, Dec 11, 2026: guided from the page. One device, one tcpdump, and lab.py fix has the customer fix it.
        "ticket": ["We're onboarding our devices into Kentik with you. edge-rtr-01 answers SNMP, and its flow IP,",
                   "10.1.0.1, is set in the portal. But Kentik shows no flow from it. Can you find out why?"],
        "fault": _wrong_port,
        "fix": _fix_port,
        "answers": {"port": "The default, I assume. Our engineer built it from an old template and he's out today.",
                    "changes": "We set up flow export on edge-rtr-01 yesterday. It hasn't shown any flow yet."},
        "check": _check_2,
        "hints": ["Don't take anyone's word for it. Is edge-rtr-01's flow arriving at this host? You can look.",
                  "sudo tcpdump -i any -n host 10.1.0.1    Read where its flow goes: the address and port after the "
                  "arrow. Where does the Universal Agent listen?",
                  "edge-rtr-01 sends its flow to a port the agent doesn't listen on. sudo python3 lab.py fix has the "
                  "customer point it at the agent's port."]},
    3: {"title": "One device missing",
        "ticket": ["Two of our three devices look fine in Kentik now. edge-rtr-01 shows nothing.",
                   "It's our internet edge, so it's the one we care about most."],
        "fault": _wrong_source,
        "answers": {"changes": "We swapped edge-rtr-01's hardware last night and loaded its config again."},
        "check": _check_3,
        "hints": ["The other two work, so the agent and the port are fine. What is different about this device?",
                  "sudo tcpdump -i lo -n udp port %d    Leave out the four sites' routers (10.11 to 10.14) and "
                  "compare each source address with what the customer told you." % site.AGENT_PORT,
                  "edge-rtr-01 exports from an interface address, not its Loopback0. Fix it at the customer "
                  "(lab.py tell source edge-rtr-01 loopback) or change the device's sending IP in Kentik."]},
    4: {"title": "It was working yesterday",
        "ticket": ["Everything was fine yesterday. This morning Kentik shows no new flow from any of our three devices.",
                   "Our network team swears nothing changed on the routers."],
        "fault": _firewall,
        "answers": {"changes": "The server team hardened this Linux host last night. They said it was routine.",
                    "firewall": "Not on the network. But the server team did something on this host."},
        "check": _check_4,
        "hints": ["Is flow still arriving at this host? And is the agent still listening? Check both.",
                  "tcpdump shows the packets, and the agent is listening, yet the agent gets nothing. tcpdump sees "
                  "a packet before the host's firewall does.",
                  "sudo iptables -L INPUT -n -v --line-numbers    One rule drops the flow; watch its packet "
                  "counter climb. Delete that rule with sudo iptables -D INPUT <its number>."]},
    5: {"title": "The numbers are wrong",
        "ticket": ["Kentik says core-sw-01 carries far less traffic than edge-rtr-01 for the same HQ users.",
                   "Our own tools say they carry about the same. Which one is lying?"],
        "fault": _sampled,
        "answers": {"sampling": "Oh. core-sw-01 samples 1 packet in 100, it's a busy switch. Did we not say?"},
        "check": _check_5,
        "hints": ["Flow is arriving, so this isn't about delivery. How far off are the numbers? Is it a round figure?",
                  "Ask the customer about sampling: lab.py ask sampling",
                  "The switch samples but doesn't say so in its flow. Set the device's sample rate in Kentik so "
                  "Kentik multiplies its numbers back up."]},
}


def _case(name: str) -> Callable[[Dict], None]:
    def fault(st: Dict) -> None:
        st["scenario"] = {"name": name}          # the command line fills in when it starts and ends
    return fault


def _site_now(site_id: str) -> Callable[[Dict], None]:
    """A case that lives on a site: its trouble runs on the clock anyway; opening the lab starts it again now."""
    def fault(st: Dict) -> None:
        st["sites"] = dict(st.get("sites") or {})
        st["sites"][site_id] = time.time()
    return fault


def _snmp_on(st: Dict) -> None:
    st["snmp"] = True


def _check_case(st: Dict) -> Tuple[bool, List[str]]:
    return False, ["This case is solved in Kentik, not on this host.", "Close it in the course when you have your answer."]


def _check_11(st: Dict) -> Tuple[bool, List[str]]:
    if snmp.test(snmp.COMMUNITY) is None:
        return False, ["This host isn't answering SNMP. Run: sudo python3 lab.py start 11"]
    return True, ["This host answers SNMP on 127.0.0.1 with the right community string.",
                  "The rest is in Kentik: you're done when the host shows health data in NMS."]


_CASE_HINTS = ["Start from the total and split it: group by one thing at a time until something stands out.",
               "Stay on one device so each conversation is counted once. Then change the time range.",
               "Compare with the same view from before the trouble started. What is there now that wasn't then?"]

LABS.update({
    6: {"title": "The internet is crawling",
        "ticket": ["Phones are ringing at one of our offices. Video calls drop and pages take forever to load, and",
                   "it keeps coming back. The ISP says their side looks fine. Is it them, or us?"],
        "fault": _site_now("slow"),
        "answers": {"changes": "Nothing on the network. It seems to start on the hour and the half hour, if that helps."},
        "check": _check_case, "hints": _CASE_HINTS},
    7: {"title": "One DNS alert",
        "ticket": ["Our DNS security service just flagged %s for looking up a known bad domain," % sites.TRAIL_LAPTOP,
                   "%s, which resolves to %s. That's all the alert tells us." % (sites.BAD_DOMAIN, sites.BAD_HOST),
                   "What has that laptop been doing, since when, and did anything leave the network?"],
        "fault": _site_now("dns"), "answers": {"changes": "Nothing we know of. The alert is the first we heard."},
        "check": _check_case,
        "hints": ["An alert is one moment. Follow the one address backwards and forwards in time.",
                  "Filter to the laptop as the source and group by destination. Widen the time range to the whole day.",
                  "Look at what the laptop did inside the network just before its traffic to the outside grew."]},
    8: {"title": "Under attack",
        "ticket": ["Our web server web-01 keeps going quiet. Each time, the internet link is pinned near 100%",
                   "and almost none of it looks like customers. Are we being attacked? Can you tell us what it is?"],
        "fault": _site_now("web"), "answers": {"changes": "Nothing. It comes out of nowhere, and goes again."},
        "check": _check_case,
        "hints": ["Look at what arrives from the internet, not what leaves. What is the top destination?",
                  "Filter to that destination. Group by protocol, then by source port. Count the sources.",
                  "Describe it in one sentence: what kind of packet, from how many places, at which address."]},
    9: {"title": "What happened overnight?",
        "ticket": ["Our server team says a few of the HQ servers logged a burst of refused connections during the night.",
                   "Nobody was in the office. Can you tell us what touched those servers, from where, and when?"],
        "fault": _case("scan"), "answers": {"changes": "Nothing was scheduled overnight."},
        "check": _check_case,
        "hints": ["Set the time range to cover the night, and filter to the servers as the destination.",
                  "Group by source address. For each source, how many different destination ports did it use?",
                  "Look at the size of that source's flows. One packet each means it was asking, not talking."]},
    10: {"title": "The cold case",
         "ticket": ["You've had our network in Kentik for two days. Before we sign anything, show me something",
                    "we didn't know. Is there anything leaving this network that shouldn't be?"],
         "fault": _case("cold"), "answers": {"changes": "I'm asking you."},
         "check": _check_case,
         "hints": ["No hints on this one. You have two days of your own data and everything you've learned."] * 3},
    11: {"title": "The server with no health",
         "ticket": ["We'd like to see the health of this Linux host in Kentik NMS as a first test before we add the routers.",
                    "We turned SNMP on and added it in Kentik, but no metrics appear. I've sent you the community string."],
         "fault": _snmp_on,
         "answers": {"snmp": "SNMP version 2c on 127.0.0.1, community string %s. It's in our runbook document."
                             % snmp.WRONG_COMMUNITY,
                     "changes": "Oh. We renamed the community string to %s last week. The document is out of date."
                                % snmp.COMMUNITY},
         "check": _check_11,
         "hints": ["Before you look at Kentik: does this host answer SNMP with what the customer gave you? Test it.",
                   "python3 lab.py snmp test <community>    No answer means the string is wrong. Ask what changed.",
                   "Use the community string that gets an answer when you add the host to NMS, polled at 127.0.0.1 "
                   "by your Universal Agent."]},
    12: {"title": "The branch keeps cutting out",
         "ticket": ["Branch users say the network drops for a minute, then everything crawls for a while, and then",
                    "it's fine again. It has happened more than once today. What is going on?"],
         "fault": _site_now("branch"), "answers": {"changes": "Nothing we changed. It comes and goes on its own."},
         "check": _check_case,
         "hints": ["Line up the times. When does the branch's traffic change, and what else happens at that moment?",
                   "Group the branch's traffic by interface. Then look at its router in NMS, and at its syslog and "
                   "traps, at the same times.",
                   "Find which link stops, where the traffic goes meanwhile, and how big that other link is."]},
})

SCENARIO_LABS = {n for n, lab in LABS.items() if n in (6, 7, 8, 9, 10, 12)}


def answer(lab: int, topic: str, flow: str = "netflow") -> str:
    base = SFLOW_ANSWERS.get(topic, BASE_ANSWERS[topic]) if flow == "sflow" else BASE_ANSWERS[topic]
    return LABS.get(lab, {}).get("answers", {}).get(topic, base)
