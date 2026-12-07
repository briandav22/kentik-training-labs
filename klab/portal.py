"""Your Kentik portal, as the labs see it: the connection details, and what a reset takes out.

A first pass (Nov 20, 2026). Brian: "The crux is going to be API creds and emails, as a placeholder let's put
that in the UI you build and figure it out later." So the site keeps the portal's email, API token and region
on this host, can try them with one read-only call (the device list), and shows exactly what a reset would
remove.

Dec 4, 2026: the details are environment variables too (Brian: "put their API Email + API token into the
environment variables so they are all stored and ready to go"). `python3 lab.py portal set` writes them to
~/.kentik.env as export lines and adds one line to ~/.bashrc that reads it, so every new terminal has
KENTIK_EMAIL and KENTIK_API_TOKEN. Variables already in the environment win over the file; under plain sudo,
which drops them, the file still works. `lab.py up` uses them to add the labs' devices and sites to the portal
(onboard.py). The lab site's own buttons still change nothing in the portal (PORTAL_WRITES).

The details live in ~/.kentik.env (of the user who ran sudo, if anyone did), readable only by that user, as
Brian's other labs keep them. They never go in the repo, and the site never sends the token back to a page.
Each student uses their own API token (Brian, Nov 21, 2026).
"""
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Tuple

from . import catalog, sites, state

# The lab site's buttons (Set it up for me, the portal half of a reset). Off until tested against a real portal;
# `lab.py up` and `lab.py onboard` add devices and sites from the terminal.
PORTAL_WRITES = False

REGIONS = {"us": "https://api.kentik.com/api/v5", "eu": "https://api.kentik.eu/api/v5"}
# variable -> field. The last three are optional: the Universal Agent that polls the devices and the name of the
# SNMP credential it uses (both for NMS), and the plan the devices go on (found from the portal when unset).
FIELDS = (("KENTIK_EMAIL", "email"), ("KENTIK_API_TOKEN", "token"), ("KENTIK_REGION", "region"),
          ("KENTIK_AGENT_ID", "agent"), ("KENTIK_SNMP_CREDENTIAL", "credential"), ("KENTIK_PLAN_ID", "plan"))
KEYS = tuple(k for k, _ in FIELDS)
MARK = "# klab"


def env_path() -> str:
    if os.environ.get("KLAB_PORTAL_FILE"):
        return os.environ["KLAB_PORTAL_FILE"]
    return os.path.join(_home(), ".kentik.env")


def _home() -> str:
    user = os.environ.get("SUDO_USER")
    if user:
        try:
            import pwd
            return pwd.getpwnam(user).pw_dir
        except (ImportError, KeyError):
            pass
    return os.path.expanduser("~")


def bashrc_path() -> Optional[str]:
    """The shell file that reads ~/.kentik.env in every new terminal. None when the details live somewhere else
    (KLAB_PORTAL_FILE, the tests) unless KLAB_BASHRC says where."""
    if os.environ.get("KLAB_BASHRC"):
        return os.environ["KLAB_BASHRC"]
    if os.environ.get("KLAB_PORTAL_FILE"):
        return None
    return os.path.join(_home(), ".bashrc")


def _key(line: str) -> str:
    """The variable a line of the file sets, written with or without export."""
    k = line.strip().partition("=")[0].strip()
    return k[len("export "):].strip() if k.startswith("export ") else k


def _from_file() -> Dict[str, str]:
    out = {}
    names = dict(FIELDS)
    try:
        with open(env_path()) as f:
            for line in f:
                k = _key(line)
                if k in names:
                    out[names[k]] = line.partition("=")[2].strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def load() -> Dict[str, str]:
    """The portal details: email, token, region, agent, credential and plan ('' when unset, region us).
    A variable in the environment wins over the same one in the file."""
    out = {"email": "", "token": "", "region": "us", "agent": "", "credential": "", "plan": ""}
    saved = _from_file()
    for k, field in FIELDS:
        v = os.environ.get(k, "").strip() or saved.get(field, "")
        if field == "region":
            if v.lower() in REGIONS:
                out["region"] = v.lower()
        elif v:
            out[field] = v
    return out


def from_env() -> List[str]:
    """Which details the environment set (the rest come from the file)."""
    return [field for k, field in FIELDS if os.environ.get(k, "").strip()]


_SAFE = re.compile(r"^[^\s'\"\\`$]*$")


def save(email: str, token: str, region: str, agent: Optional[str] = None,
         credential: Optional[str] = None) -> Optional[str]:
    """Write the details as export lines, keeping any other lines in the file, and make every new terminal read
    them. An empty token keeps the saved one; agent and credential stay as they are when None, and go when ''.
    Returns a problem, or None."""
    email, token, region = email.strip(), token.strip(), (region or "us").strip().lower()
    if "@" not in email or len(email) > 254 or not _SAFE.match(email):
        return "That doesn't look like an email address."
    if region not in REGIONS:
        return "The region is US or EU."
    if token and (len(token) > 200 or not _SAFE.match(token)):
        return "That doesn't look like an API token."
    old = _from_file()
    agent = old.get("agent", "") if agent is None else agent.strip()
    credential = old.get("credential", "") if credential is None else credential.strip()
    if agent and not re.match(r"^[A-Za-z0-9_-]{1,64}$", agent):
        return "That doesn't look like an agent ID: copy it from the agent's page in your portal."
    if credential and (len(credential) > 100 or "'" in credential or "\\" in credential):
        return "That doesn't look like a credential name."
    token = token or old.get("token", "")              # an empty token field keeps the saved one
    path = env_path()
    keep = []
    try:
        with open(path) as f:
            keep = [line.rstrip("\n") for line in f if _key(line) not in KEYS]
    except OSError:
        pass
    values = [("KENTIK_EMAIL", email), ("KENTIK_API_TOKEN", token), ("KENTIK_REGION", region),
              ("KENTIK_AGENT_ID", agent), ("KENTIK_SNMP_CREDENTIAL", credential),
              ("KENTIK_PLAN_ID", old.get("plan", ""))]
    lines = keep + ["export %s='%s'" % (k, v) for k, v in values if v]
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(path + ".tmp", path)
    os.chmod(path, 0o600)
    _give_to_sudo_user(path)
    _shell(True)
    return None


def _source_line() -> str:
    path = env_path()
    return "[ -f '%s' ] && . '%s'  %s" % (path, path, MARK)


def _shell(on: bool) -> Optional[str]:
    """Add (or remove) the one line in ~/.bashrc that reads the details in every new terminal. Returns the file
    changed, or None."""
    rc = bashrc_path()
    if not rc or "'" in env_path():
        return None
    try:
        with open(rc) as f:
            lines = f.read().splitlines()
    except OSError:
        lines = None
    kept = [ln for ln in (lines or []) if not (ln.rstrip().endswith(MARK) and "kentik.env" in ln)]
    want = kept + [_source_line()] if on else kept
    if lines is not None and want == lines:
        return None
    if lines is None and not on:
        return None
    try:
        with open(rc, "w") as f:
            f.write("\n".join(want) + "\n")
    except OSError:
        return None
    _give_to_sudo_user(rc)
    return rc


def shell_file() -> Optional[str]:
    """The shell file that reads the details, if it does."""
    rc = bashrc_path()
    try:
        with open(rc) as f:
            return rc if any(ln.rstrip().endswith(MARK) and "kentik.env" in ln for ln in f) else None
    except (OSError, TypeError):
        return None


def forget() -> None:
    _shell(False)
    path = env_path()
    try:
        with open(path) as f:
            keep = [line.rstrip("\n") for line in f if _key(line) not in KEYS]
    except OSError:
        return
    if any(line.strip() for line in keep):
        with open(path, "w") as f:
            f.write("\n".join(keep) + "\n")
    else:
        os.remove(path)


def _give_to_sudo_user(path: str) -> None:
    """When the site runs under sudo, the file still belongs to the person who ran it."""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if uid and gid and hasattr(os, "chown"):
        try:
            os.chown(path, int(uid), int(gid))
        except OSError:
            pass


def public(cfg: Dict[str, str]) -> Dict:
    """What a page may see: never the token, only whether one is saved and its last four characters."""
    tok = cfg.get("token", "")
    return {"email": cfg.get("email", ""), "region": cfg.get("region", "us"), "token_set": bool(tok),
            "token_end": tok[-4:] if len(tok) >= 8 else "", "connected": bool(cfg.get("email") and tok),
            "agent": cfg.get("agent", ""), "credential": cfg.get("credential", ""),
            "nms": bool(cfg.get("agent") and cfg.get("credential")), "from_env": from_env(),
            "file": env_path(), "writes": PORTAL_WRITES, "tested": _last_test()}


def base(cfg: Dict[str, str]) -> str:
    return os.environ.get("KLAB_PORTAL_BASE") or REGIONS.get(cfg.get("region", "us"), REGIONS["us"])


def _get(cfg: Dict[str, str], path: str, timeout: float = 8) -> Tuple[int, Dict]:
    req = urllib.request.Request(base(cfg) + path, headers={
        "X-CH-Auth-Email": cfg["email"], "X-CH-Auth-API-Token": cfg["token"],
        "Accept": "application/json", "User-Agent": "kentik-training-labs"})
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.status, json.loads(r.read().decode() or "{}")


def test(cfg: Dict[str, str]) -> Dict:
    """One read-only call: list the portal's devices. Says whether the details work, and what it found."""
    if not (cfg.get("email") and cfg.get("token")):
        return _remember({"ok": False, "message": "Save your email and API token first."})
    try:
        _, body = _get(cfg, "/devices")
    except urllib.error.HTTPError as e:
        msg = ("Kentik didn't accept that email and API token." if e.code in (401, 403)
               else "Kentik answered with an error (HTTP %d)." % e.code)
        return _remember({"ok": False, "message": msg})
    except (urllib.error.URLError, OSError, ValueError) as e:
        why = getattr(e, "reason", e)
        return _remember({"ok": False, "message": "Couldn't reach %s: %s. Can this host reach the internet over HTTPS?"
                          % (base(cfg).split("/api")[0], why)})
    devices = body.get("devices", []) if isinstance(body, dict) else []
    names = sorted(d.get("device_name", "") for d in devices if isinstance(d, dict))
    ours = {same(n) for n in sites.devices()}
    lab = [n for n in names if same(n) in ours]
    return _remember({"ok": True, "message": "Connected. Your portal has %d device%s%s." % (
        len(names), "" if len(names) == 1 else "s",
        ", %d of them the lab's" % len(lab) if lab else ""), "devices": names})


def same(name: str) -> str:
    """A device name as the portal may have stored it: the labs fall back to edge_rtr_01 where a portal won't
    take edge-rtr-01 (onboard.py)."""
    return name.replace("_", "-").lower()


def _remember(result: Dict) -> Dict:
    result["at"] = time.time()
    try:
        os.makedirs(state.home(), exist_ok=True)
        with open(state.path("portal-test.json"), "w") as f:
            json.dump({k: result[k] for k in ("ok", "message", "at")}, f)
    except OSError:
        pass
    return result


def _last_test() -> Dict:
    return state.read_json("portal-test.json")


def plan() -> Dict:
    """What a reset does, on this host and in the portal. The Universal Agent always stays: the labs need it, and
    reinstalling one is a chore (Brian, Nov 21, 2026: most labs will always have one)."""
    host = ["Stop the lab network: the devices' addresses on loopback, the background sender, the lab's firewall "
            "rule and its SNMP lines come off this host (the same as lab.py down)",
            "Clear the site's progress: steps ticked and labs marked done"]
    seen = []
    for lab in catalog.LABS:
        for a in lab["adds"]:
            if a not in seen and a != "agent":
                seen.append(a)
    return {"host": host, "portal": [{"what": catalog.ADDS[a], "kind": a, "how": _how(a)} for a in seen],
            "keep": ["Your Universal Agent, installed and authorized, so the next lab starts straight away"],
            "writes": PORTAL_WRITES,
            "note": "" if PORTAL_WRITES else
            "The site doesn't change your portal. From your host's terminal, python3 lab.py portal reset takes "
            "the labs' devices and sites out of it; remove the rest by hand."}


def _how(kind: str) -> str:
    return {
        "devices": "From your host's terminal, python3 lab.py portal reset takes out the seven lab devices "
                   "(edge-rtr-01, core-sw-01, branch-rtr-01 and the four sites' routers) and the five sites: Lab "
                   "network, Slow internet, DNS alert, Website down and Branch outage. Their old traffic may stay.",
        "manual": "python3 lab.py portal reset takes these out with the rest, found by name.",
        "device-setting": "Goes with the devices.",
        "alert-policy": "In your portal's alerting, delete the policy you built for web-01.",
        "nms-device": "In your portal's NMS, remove the device at 127.0.0.1.",
        "tests": "In your portal's synthetics, delete the two tests to example.com.",
        "network-context": "In AI Advisor's custom network context, remove the two lines you added about the Slow "
                           "internet site.",
        "runbook": "Delete the runbook \"Full internet link\".",
        "custom-dimension": "In Settings, Custom Dimensions, delete Network Assets.",
        "custom-apps": "In Settings, Custom Applications, delete CRM and Orders App.",
    }.get(kind, "")


def lab_devices() -> List[Dict]:
    """The devices the labs expect in the portal: name, sending address, kind and site. lab.py up adds them."""
    return [{"name": n, "ip": d["ip"], "kind": d["kind"], "site": d["site"]} for n, d in sites.devices().items()]
