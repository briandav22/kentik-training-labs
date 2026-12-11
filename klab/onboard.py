"""Add the labs' sites and devices to your portal through the Kentik API, and take them out again.

`sudo python3 lab.py up` runs this once it finds your portal details (`python3 lab.py portal set`, or KENTIK_EMAIL
and KENTIK_API_TOKEN in the environment); `python3 lab.py onboard` runs it on its own, and `--dry-run` prints what
it would send without calling anything. It only adds: a site or device your portal already has, by name, is left
as it is, so running it again is safe, and nothing is ever removed. `--update` sets the labs' devices back to how
the labs add them (and adds NMS to them), which undoes any lab fix made to them in the portal.

`python3 lab.py portal reset` (reset() below; Brian, Dec 6, 2026: "remove everything from my portal and start
fresh") removes the labs' eight devices and six sites, found by name, after asking. Nothing else: the Universal
Agent stays, as the labs need it, and so does anything the labs didn't add. Delete calls from Kentik's public API
schema (github.com/kentik/api-schema-public, read Dec 6, 2026): DELETE /device/v202504beta2/device/{id} and
DELETE /site/v202509/sites/{id}. Not yet run against a real portal.

Ported from Brian's vxlanlab (vxlanlab/kentik.py and its `kentik onboard`), which he ran against a real portal:
Site API v202509, Device API v202504beta2. Kentik's batch calls answer 200 even when some devices fail, so each
failure is retried alone to get Kentik's reason, and the device list is read back to check. HTTP 429 is retried
with backoff.

Sites: "Lab network" for the labs' own three devices, then one per use case (sites.SITES).
Devices: all eight, each in its site, sending flow from its loopback address, sample rate 1 (the labs send every
flow), on the portal's Free Flowpak Plan. With a Universal Agent ID and the name of an SNMP credential in the portal (SNMP v2c, community public),
each device also gets NMS polling of that same address, through that agent.

Brian, Dec 6, 2026: flow devices always go on the Free Flowpak Plan. The first run against a real portal (his)
added the five sites, then put the devices on the plan with the most room, a DNS Analytics plan, and Kentik refused
them: those plans take only DNS Server devices. So the labs find the Free Flowpak Plan by name and never fall back
to another plan; KENTIK_PLAN_ID picks one by hand. Kentik SE team: confirm the site types (a portal that refuses
the branch type gets a data center, without saying so) and whether device names may have hyphens (if a portal
refuses one, the device is added with underscores instead: edge_rtr_01).
"""
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

from . import portal, sflow, site, sites

GRPC = {"us": "https://grpc.api.kentik.com", "eu": "https://grpc.api.kentik.eu"}
DEVICE_PATH = "/device/v202504beta2/device"
SITE_PATH = "/site/v202509/sites"
DATA_CENTER, BRANCH = "SITE_TYPE_DATA_CENTER", "SITE_TYPE_BRANCH"
SITE_TYPE = {"slow": BRANCH, "dns": BRANCH, "web": DATA_CENTER, "branch": BRANCH, "grid": DATA_CENTER}   # the lab network: data center
PAUSE = 0.5                 # seconds between calls, well inside the API's rate limits
LOTS = 1000000              # a plan that doesn't say how many devices it takes
FLOW_PLAN = "Free Flowpak Plan"     # where flow devices go (Brian, Dec 6, 2026); other plans can refuse them


class KentikError(Exception):
    def __init__(self, msg: str, code: int = 0):
        Exception.__init__(self, msg)
        self.code = code


def _retry_after(value: Optional[str], attempt: int) -> float:
    try:
        return min(30.0, max(1.0, float(value)))
    except (TypeError, ValueError):
        return min(30.0, 2.0 ** attempt)


class Client(object):
    """The calls the labs make. The token goes in a header and nowhere else: never in a message or a log."""

    def __init__(self, cfg: Dict[str, str], sleep: Callable = time.sleep, retries: int = 6):
        region = cfg.get("region", "us")
        self.grpc = (os.environ.get("KLAB_GRPC_BASE") or GRPC.get(region, GRPC["us"])).rstrip("/")
        self.v5 = portal.base(cfg).rstrip("/")
        self.headers = {"X-CH-Auth-Email": cfg.get("email", ""), "X-CH-Auth-API-Token": cfg.get("token", ""),
                        "Content-Type": "application/json", "Accept": "application/json",
                        "User-Agent": "kentik-training-labs"}
        self.sleep, self.retries = sleep, retries
        self.calls = 0

    def _call(self, method: str, url: str, body: Optional[Dict] = None) -> Dict:
        data = json.dumps(body).encode() if body is not None else None
        where = urllib.parse.urlsplit(url).path
        for attempt in range(self.retries + 1):
            if self.calls:
                self.sleep(PAUSE)
            self.calls += 1
            req = urllib.request.Request(url, data=data, method=method, headers=self.headers)
            try:
                with urllib.request.urlopen(req, timeout=30, context=ssl.create_default_context()) as r:
                    raw = r.read().decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < self.retries:
                    self.sleep(_retry_after(e.headers.get("Retry-After"), attempt))
                    continue
                detail = " ".join(e.read().decode("utf-8", "replace").split())[:300]
                raise KentikError("%s %s answered HTTP %d%s" % (method, where, e.code, ": " + detail if detail else ""),
                                  e.code)
            except ValueError:
                raise KentikError("%s %s answered with something that isn't JSON" % (method, where))
            except (urllib.error.URLError, OSError) as e:
                raise KentikError("couldn't reach %s (%s). Can this host reach the internet over HTTPS?"
                                  % (urllib.parse.urlsplit(url).netloc, getattr(e, "reason", e)))
        raise KentikError("%s %s: still too many requests after %d tries" % (method, where, self.retries + 1), 429)

    def plans(self) -> List[Dict]:
        return self._call("GET", self.v5 + "/plans").get("plans") or []

    def sites(self) -> List[Dict]:
        return self._call("GET", self.grpc + SITE_PATH).get("sites") or []

    def create_site(self, site: Dict) -> Dict:
        return self._call("POST", self.grpc + SITE_PATH, {"site": site}).get("site") or {}

    def device_rows(self) -> List[Dict]:
        """Every device in the portal, as the list returns them."""
        resp = self._call("GET", self.grpc + DEVICE_PATH + "?" + urllib.parse.urlencode({"view": "DEVICE_VIEW_BASIC"}))
        return [d for d in resp.get("devices") or [] if d.get("deviceName")]

    def devices(self) -> Dict[str, str]:
        """Device name -> id, for every device in the portal. A device found by its flow IP instead of its name
        (one a student added by hand under another name) is listed under the labs' name too: see by_ip."""
        return {d["deviceName"]: str(d.get("id", "")) for d in self.device_rows()}

    def device(self, dev_id: str) -> Dict:
        """One device, with all its settings."""
        return self._call("GET", self.grpc + DEVICE_PATH + "/" + urllib.parse.quote(str(dev_id))).get("device") or {}

    def batch_create(self, devices: List[Dict]) -> Dict:
        return self._call("POST", self.grpc + DEVICE_PATH + "/batch_create", {"devices": devices})

    def batch_update(self, devices: List[Dict]) -> Dict:
        return self._call("PUT", self.grpc + DEVICE_PATH + "/batch_update", {"devices": devices})

    def create(self, device: Dict) -> Dict:
        """One device. Unlike batch_create, a failure comes back as an HTTP error with Kentik's reason."""
        return self._call("POST", self.grpc + DEVICE_PATH, {"device": device})

    def update(self, device: Dict) -> Dict:
        return self._call("PUT", self.grpc + DEVICE_PATH + "/" + urllib.parse.quote(device["id"]), {"device": device})

    def delete_device(self, dev_id: str) -> Dict:
        return self._call("DELETE", self.grpc + DEVICE_PATH + "/" + urllib.parse.quote(str(dev_id)))

    def delete_site(self, site_id: str) -> Dict:
        return self._call("DELETE", self.grpc + SITE_PATH + "/" + urllib.parse.quote(str(site_id)))


# ------------------------------------------------------------------ what to send

def _room(p: Dict) -> int:
    cap = p.get("max_devices")
    return int(cap) - len(p.get("devices") or []) if str(cap).isdigit() else LOTS


def _plan_name(p: Dict) -> str:
    return " ".join(str(p.get("name") or "").lower().split())


def pick_plan(plans: List[Dict]) -> Tuple[Optional[int], str]:
    """The portal's Free Flowpak Plan -> (id, how to say it), or (None, why not). Brian, Dec 6, 2026: flow devices
    always go on it. Other plans can refuse them (a DNS Analytics plan takes only DNS Server devices), so there is
    no fallback to the plan with the most room. Case and spacing don't matter, and a name with Flowpak in it is
    taken when no plan has the exact name."""
    active = [p for p in plans if isinstance(p, dict) and p.get("id") is not None and p.get("active") is not False]
    if not active:
        return None, "your portal shows no active plan"
    exact = [p for p in active if _plan_name(p) == FLOW_PLAN.lower()]
    close = [p for p in active if "flowpak" in _plan_name(p).replace(" ", "")]
    for found in (exact, close):
        if found:
            p = max(found, key=_room)
            room = _room(p)
            return int(p["id"]), "%s (id %s%s)" % (p.get("name"), p["id"],
                                                  ", room for %d more devices" % room if room < LOTS else "")
    return None, "your portal has no %s, the plan for flow devices (its plans: %s)" % (
        FLOW_PLAN, "; ".join("%s, id %s" % (p.get("name") or "no name", p["id"]) for p in active))


def nms(cfg: Dict[str, str]) -> bool:
    return bool(cfg.get("agent") and cfg.get("credential"))


def new_site(s_id: Optional[str], name: str) -> Dict:
    return {"title": name, "type": SITE_TYPE.get(s_id, DATA_CENTER)}


def build_devices(cfg: Dict[str, str], plan_id, site_ids: Dict[str, object], flow: str = "netflow") -> List[Dict]:
    """The eight devices, as the Device API takes them, without ids. With sFlow, each device's sample rate is the
    one it samples at, which every sample carries too; with NetFlow the devices don't sample, so it's 1."""
    out = []
    for name, d in sites.devices().items():
        dev = {"deviceName": name,
               # A Palo Alto firewall goes in as one, so Kentik reads its Firewall Event, App-ID and User-ID.
               "deviceSubtype": "paloalto" if d["kind"] == "paloalto" else "router",
               "deviceDescription": "Kentik training labs: %s" % d["site"],
               "sendingIps": [d["ip"]],
               "deviceSampleRate": sflow.rate(name) if flow == "sflow" and d["kind"] != "paloalto" else 1,
               "deviceBgpType": "none",
               "deviceBgpFlowspec": False,
               "minimizeSnmp": False,          # required for routers on create
               "planId": plan_id,
               "siteId": site_ids.get(d["site"])}
        if nms(cfg):
            dev["nms"] = {"agentId": str(cfg["agent"]), "ipAddress": d["ip"],
                          "snmp": {"credentialName": cfg["credential"], "port": 161}}
        out.append(dev)
    return out


def failures(resp: Dict, sent: List[Dict], key: str) -> List[Dict]:
    """The devices a batch call didn't apply. Kentik lists failures in failedDevices (names for create, ids for
    update) and only the devices that worked under devices; anything sent that is in neither failed too."""
    done = {str(d.get(key)) for d in resp.get("devices") or []}
    failed = {str(x) for x in resp.get("failedDevices") or []}
    return [d for d in sent if str(d[key]) in failed or str(d[key]) not in done]


def _find(names: Dict[str, str], name: str) -> Optional[str]:
    """The portal's name for one of the labs' devices: as the labs name it, or with underscores."""
    for have in names:
        if portal.same(have) == portal.same(name):
            return have
    return None


def by_ip(rows: List[Dict]) -> Dict[str, str]:
    """Flow IP -> the portal's name for the device that sends from it, where the list says (Brian, Dec 7, 2026:
    students add the lab network's three devices by hand, and may not keep the names discovery gave them)."""
    out = {}
    for d in rows:
        for ip in d.get("sendingIps") or []:
            out.setdefault(str(ip), d["deviceName"])
    return out


def _known(rows: List[Dict]) -> Dict[str, str]:
    """Name -> id, plus each lab device that is there under another name but sends from its address."""
    names = {d["deviceName"]: str(d.get("id", "")) for d in rows}
    ips = by_ip(rows)
    for lab_name, d in sites.devices().items():
        other = ips.get(d["ip"])
        if other and not _find(names, lab_name):
            names[lab_name] = names[other]
    return names


# ------------------------------------------------------------------ the two commands

def dry_run(cfg: Dict[str, str], say: Callable = print, flow: str = "netflow") -> None:
    """What onboarding would send. Calls nothing."""
    plan = int(cfg["plan"]) if str(cfg.get("plan", "")).isdigit() else "(the id of your portal's %s, found when it runs)" % FLOW_PLAN
    say("# Sites, added unless your portal has one with the same name: POST %s" % SITE_PATH)
    for s_id, name in [(None, sites.LAB_SITE)] + [(s["id"], s["name"]) for s in sites.SITES]:
        say(json.dumps({"site": new_site(s_id, name)}))
    say("# Devices, added unless your portal has one with the same name: POST %s/batch_create" % DEVICE_PATH)
    ids = {n: "(the id of site %s)" % n for n in sites.site_names()}
    say(json.dumps({"devices": build_devices(cfg, plan, ids, flow)}, indent=1))
    if not nms(cfg):
        say("# No NMS block: that needs your Universal Agent's ID and an SNMP credential's name (lab.py portal set).")


def onboard(cfg: Dict[str, str], update: bool = False, say: Callable = print,
            client: Optional[Client] = None, flow: str = "netflow", switched: bool = False) -> bool:
    """Add what's missing, then check. Returns True when all six sites and eight devices are in the portal.
    flow: what the devices send, which sets their sample rate; switched: it just changed (lab.py up --flow)."""
    if not (cfg.get("email") and cfg.get("token")):
        say("No portal details on this host yet. Add yours:  python3 lab.py portal set")
        return False
    c = client or Client(cfg)
    say("Adding the labs to your portal (%s, %s):" % (cfg["email"], cfg.get("region", "us").upper()))
    try:
        if str(cfg.get("plan", "")).isdigit():
            plan, how = int(cfg["plan"]), "id %s, from KENTIK_PLAN_ID" % cfg["plan"]
        else:
            plan, how = pick_plan(c.plans())
            if plan is None:
                say("  Can't add devices: %s. Ask your instructor which plan to use, set KENTIK_PLAN_ID to its id, "
                    "and try again." % how)
                return False
        say("  Plan:    %s" % how)
        site_ids = _sites(c, say)
        devices = build_devices(cfg, plan, site_ids, flow)
        names, there = _devices(c, devices, update, say)
        have = _known(c.device_rows())
        sites_now = {s.get("title") for s in c.sites()}
    except KentikError as e:
        say("  Stopped: %s" % e)
        if e.code in (401, 403):
            say("  Kentik didn't accept your email and API token, or the token can't make changes. "
                "Check them with: python3 lab.py portal")
        return False
    missing = [d["deviceName"] for d in devices if not _find(have, d["deviceName"])]
    missing_sites = [n for n in sites.site_names() if n not in sites_now]
    if missing or missing_sites:
        say("  Not in your portal yet: %s" % ", ".join(missing_sites + missing))
        return False
    renamed = [names[n] for n in names if names[n] != n]
    if renamed:
        say("  Your portal didn't take hyphens in device names, so the labs used underscores: %s."
            % ", ".join(renamed))
    if nms(cfg):
        say("  NMS:     each device is polled at its own address by agent %s, with the SNMP credential %r."
            % (cfg["agent"], cfg["credential"]))
    else:
        say("  NMS:     not set up. Flow works without it. To add it, see python3 lab.py portal set.")
    if switched and there and not update:
        say("  Sample rate: the devices that were already there keep the one they were added with. They send %s "
            "now, so set it again:  python3 lab.py onboard --update" % ("sFlow" if flow == "sflow" else "NetFlow"))
    say("  Checked: all %d devices and %d sites are in your portal." % (len(devices), len(sites.site_names())))
    return True


def check(cfg: Dict[str, str], say: Callable = print, client: Optional[Client] = None) -> bool:
    """The Onboard devices step (Brian, Dec 7, 2026): are the lab network's three devices in the portal, each with
    its flow IP? Changes nothing. True when all three are there and send from the right address."""
    if not (cfg.get("email") and cfg.get("token")):
        say("No portal details on this host yet. Add yours:  python3 lab.py portal set")
        return False
    c = client or Client(cfg)
    say("Your lab network's devices in your portal (%s):" % cfg["email"])
    good = 0
    try:
        rows = c.device_rows()
        names = {r["deviceName"]: str(r.get("id", "")) for r in rows}
        ips = by_ip(rows)
        for lab_name in site.DEVICES:
            ip = site.DEVICES[lab_name]["ip"]
            have = _find(names, lab_name) or ips.get(ip)
            if not have:
                say("  %-14s not there yet. Discover %s and add it." % (lab_name, ip))
                continue
            dev = c.device(names[have])
            sent = [str(x) for x in dev.get("sendingIps") or []]
            nms_ip = (dev.get("nms") or {}).get("ipAddress")
            called = "" if portal.same(have) == portal.same(lab_name) else " (as %s)" % have
            if ip in sent:
                good += 1
                say("  %-14s there%s, flow IP %s%s" % (lab_name, called, ip,
                                                        ", SNMP at %s" % nms_ip if nms_ip else ""))
            elif sent:
                say("  %-14s there%s, but its flow IP is %s. It sends from %s." % (lab_name, called, ", ".join(sent), ip))
            else:
                say("  %-14s there%s, with no flow IP yet. Set it to %s in its settings." % (lab_name, called, ip))
    except KentikError as e:
        say("  Stopped: %s" % e)
        return False
    n = len(site.DEVICES)
    say("  %s" % ("All %d are set up. Next: onboard the rest of the labs." % n if good == n
                   else "%d of %d set up so far." % (good, n)))
    return good == n


def _sites(c: Client, say: Callable) -> Dict[str, object]:
    """Site name -> id, adding the missing ones. A portal that refuses the branch type gets a data center."""
    have = {s.get("title"): s.get("id") for s in c.sites()}
    added = []
    for s_id, name in [(None, sites.LAB_SITE)] + [(s["id"], s["name"]) for s in sites.SITES]:
        if have.get(name) is not None:
            continue
        body = new_site(s_id, name)
        try:
            made = c.create_site(body)
        except KentikError as e:
            if e.code != 400 or body["type"] == DATA_CENTER:
                raise
            made = c.create_site(dict(body, type=DATA_CENTER))
        if made.get("id") is None:
            raise KentikError("adding the site %r returned no id" % name)
        have[name] = made["id"]
        added.append(name)
    there = [n for n in sites.site_names() if n not in added]
    say("  Sites:   %s" % "; ".join(x for x in ("added " + ", ".join(added) if added else "",
                                               "already there: " + ", ".join(there) if there else "") if x))
    return have


def _devices(c: Client, devices: List[Dict], update: bool, say: Callable) -> Tuple[Dict[str, str], List[str]]:
    """Add the missing devices (and with update, set the others back). Returns (lab name -> the portal's name,
    the lab names that were there already)."""
    rows = c.device_rows()
    existing = {r["deviceName"]: str(r.get("id", "")) for r in rows}
    ips = by_ip(rows)
    names, create, change = {}, [], []
    for d in devices:
        have = _find(existing, d["deviceName"]) or ips.get(d["sendingIps"][0])
        if have:
            names[d["deviceName"]] = have
            if update:
                change.append(dict(d, deviceName=have, id=existing[have]))
        else:
            create.append(d)
    if create:
        resp = c.batch_create(create)
        failed = failures(resp, create, "deviceName")
        for d in create:
            if d not in failed:
                names[d["deviceName"]] = d["deviceName"]
        for d in failed:
            names[d["deviceName"]] = _one(c.create, d)
    if change:
        resp = c.batch_update(change)
        for d in failures(resp, change, "id"):
            c.update(d)
    there = [n for n in names if n not in [d["deviceName"] for d in create]]
    say("  Devices: %s" % "; ".join(x for x in (
        "added " + ", ".join(names[d["deviceName"]] for d in create) if create else "",
        ("set back to the labs' settings: " if update else "already there: ") + ", ".join(names[n] for n in there)
        if there else "") if x))
    return names, there


def _one(send: Callable, dev: Dict) -> str:
    """Retry one device alone, for Kentik's reason. A name with hyphens that fails gets one more try with
    underscores. Returns the name it was added under; raises with the reason when it can't be added."""
    try:
        send(dev)
        return dev["deviceName"]
    except KentikError as e:
        if e.code != 400 or "-" not in dev["deviceName"]:
            raise KentikError("couldn't add %s: %s" % (dev["deviceName"], e), e.code)
        first = e
    alt = dev["deviceName"].replace("-", "_")
    try:
        send(dict(dev, deviceName=alt))
    except KentikError:
        raise KentikError("couldn't add %s: %s" % (dev["deviceName"], first), first.code)
    return alt


# ------------------------------------------------------------------ taking them out again

def lab_items(c: Client) -> Tuple[Dict[str, str], Dict[str, str]]:
    """What the portal has of the labs' own: device name (as the portal names it) -> id, site title -> id."""
    have = c.devices()
    devices = {}
    for name in sites.devices():
        found = _find(have, name)
        if found:
            devices[found] = have[found]
    titles = sites.site_names()
    found_sites = {s.get("title"): str(s.get("id")) for s in c.sites()
                   if s.get("title") in titles and s.get("id") is not None}
    return devices, found_sites


def _delete(send: Callable, item_id: str) -> str:
    """Delete one thing. Returns Kentik's reason when it can't, or ''. Already gone counts as done."""
    try:
        send(item_id)
    except KentikError as e:
        if e.code != 404:
            return str(e)
    return ""


def reset(cfg: Dict[str, str], say: Callable = print, ask: Optional[Callable] = None,
          client: Optional[Client] = None, dry_run: bool = False) -> bool:
    """Remove the labs' devices and sites from the portal. ask(question) -> answer; None doesn't ask (--yes).
    Devices go first, then the sites they were in. Returns True when it did what was asked."""
    if not (cfg.get("email") and cfg.get("token")):
        say("No portal details on this host yet. Add yours:  python3 lab.py portal set")
        return False
    c = client or Client(cfg)
    say("The labs in your portal (%s, %s):" % (cfg["email"], cfg.get("region", "us").upper()))
    try:
        devices, found_sites = lab_items(c)
        if not devices and not found_sites:
            say("  None of the labs' devices or sites are there. Nothing to remove.")
            return True
        say("  Devices: %s" % (", ".join(devices) or "none"))
        say("  Sites:   %s" % (", ".join(found_sites) or "none"))
        say("  Kept:    your Universal Agent, and everything else the labs didn't add.")
        if dry_run:
            say("  Nothing removed: this was a dry run.")
            return True
        if ask is not None and ask("Remove them from your portal? Type yes to go on: ").strip().lower() != "yes":
            say("  Nothing removed.")
            return False
        failed = {}
        for name, dev_id in devices.items():
            failed[name] = _delete(c.delete_device, dev_id)
        for name, dev_id in lab_items(c)[0].items():     # deleted yet still listed: once more, in case the
            if not failed.get(name):                       # first delete only archived it
                failed[name] = _delete(c.delete_device, dev_id)
        for title, site_id in found_sites.items():
            failed[title] = _delete(c.delete_site, site_id)
        left_devices, left_sites = lab_items(c)
    except KentikError as e:
        say("  Stopped: %s" % e)
        if e.code in (401, 403):
            say("  Kentik didn't accept your email and API token, or the token can't make changes. "
                "Check them with: python3 lab.py portal")
        return False
    left = list(left_devices) + list(left_sites)
    if left:
        say("  Still in your portal: %s" % ", ".join(left))
        for name in left:
            if failed.get(name):
                say("  %s: %s" % (name, failed[name]))
        return False
    say("  Removed %d devices and %d sites. Checked: none of the labs' devices or sites are left."
        % (len(devices), len(found_sites)))
    return True
