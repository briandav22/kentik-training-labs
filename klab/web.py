"""The lab site: python3 lab.py ui. A small web server on this host, standard library only.

It serves the pages in klab/ui and a JSON API the pages call. The same functions as the terminal commands
do the work, so the site and the terminal always agree: launching a lab from the site is `lab.py start`.

Safety: it listens on 127.0.0.1 unless told otherwise, every API call needs the key printed with the link
(so another page open in the browser can't drive it), the Host header must be this server's (so a web page
can't reach it through DNS tricks), and it only serves files from klab/ui. Launching labs needs root, as the
commands do: run it with sudo, or the site shows the command to run instead.

The class copy (lab.py ui --classroom) is for lab hosts with only a terminal (Brian, Nov 21, 2026: the Launchpad
host has a Linux terminal, no browser). The instructor runs it next to the course; the room reads the labs,
asks the customer and takes hints there, and every button shows the command to run in their own host's
terminal. It runs nothing and keeps nothing: no lab state, no portal details. Only the answers need the key.
"""
import argparse
import base64
import contextlib
import hmac
import http.server
import io
import ipaddress
import json
import mimetypes
import os
import socket
import socketserver
import sys
import threading
import time
import urllib.parse
from typing import Callable, Dict, Optional, Tuple

from . import catalog, cli, labs, portal, site, state, system

UI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
LOCK = threading.Lock()                      # one lab action at a time, as in one terminal

# What the class copy answers without the key: the labs themselves, and the commands to run on your own host.
CLASS_OPEN = {("GET", "/api/catalog"), ("GET", "/api/status"), ("GET", "/api/hint"), ("GET", "/api/reset"),
              ("POST", "/api/ask"), ("POST", "/api/launch"), ("POST", "/api/check"), ("POST", "/api/healthy"),
              ("POST", "/api/stop"), ("POST", "/api/tell"), ("POST", "/api/reset")}


def is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


@contextlib.contextmanager
def _captured(out):
    """Both stdout and stderr into out. (contextlib.redirect_stderr is Python 3.5+; lab hosts run 3.4.)"""
    old = sys.stdout, sys.stderr
    sys.stdout = sys.stderr = out
    try:
        yield
    finally:
        sys.stdout, sys.stderr = old


def run(fn: Callable, **kw) -> Dict:
    """Run a lab.py command and return what it printed, as the terminal would have shown it."""
    args = argparse.Namespace(**kw)
    out = io.StringIO()
    with LOCK, _captured(out):
        try:
            rc = fn(args)
        except PermissionError:
            print("This needs sudo. Start the site with: sudo python3 lab.py ui")
            rc = 1
        except Exception as e:                 # a broken command must not take the site down with it
            print("Something went wrong: %s" % e)
            rc = 1
    return {"ok": rc == 0, "output": out.getvalue().strip()}


def status() -> Dict:
    st, stats = state.load(), state.read_json("stats.json")
    pid = cli._pid()
    n = st.get("lab") or 0
    open_lab = catalog.for_engine(n) if n else None
    sc = st.get("scenario")
    now = time.time()
    case = None
    if sc and sc.get("start"):
        case = {"starts_in": max(0, int(sc["start"] - now)), "ends_in": max(0, int(sc["end"] - now)),
                "running": sc["start"] <= now < sc["end"], "finished": now >= sc["end"]}
    return {
        "root": is_root(), "linux": sys.platform.startswith("linux"),
        "network": bool(pid), "flow": st.get("flow", "netflow"), "open": n,
        "open_id": open_lab["id"] if open_lab else None,
        "open_title": labs.LABS[n]["title"] if n else None, "case": case,
        # Whether the agent is up on its own port, never the port the lab's devices send to: that, and how much
        # each device sends, would give labs 2 and 5 away. lab.py status --reveal has them, for the instructor.
        "listening": system.listening(site.AGENT_PORT), "agent_port": site.AGENT_PORT,
        "sending_for": int(stats["updated"] - stats["since"]) if pid and stats.get("since") else 0,
        "portal": portal.public(portal.load()),
    }


def class_status() -> Dict:
    """The class copy's status: it runs no lab, so there is nothing of this machine's to report."""
    return {"classroom": True, "root": False, "linux": True, "network": False, "open": 0, "open_id": None,
            "open_title": None, "case": None, "listening": False, "agent_port": site.AGENT_PORT, "sending_for": 0,
            "portal": None}


def terminal(cmd: str) -> Dict:
    """The answer to a button on the class copy: what to run in your own lab host's terminal."""
    return {"ok": False, "terminal": True, "cmd": cmd, "output": "Run this in your lab host's terminal:\n  " + cmd}


def start_cmd(lab: Dict, when: Optional[str] = None) -> str:
    n = lab["engine"]
    if n == 9 and when == "soon":
        return "sudo python3 lab.py start 9 --in 5"
    return "sudo python3 lab.py start %d" % n


def launch(lab: Dict, when: Optional[str] = None) -> Dict:
    """Start a lab the way its steps do: the network first if it isn't up, then lab.py start."""
    n = lab["engine"]
    if n is None:
        return {"ok": True, "output": "Nothing to launch on this host for this one: follow its steps."}
    if not is_root():
        cmd = "sudo python3 lab.py start %d" % n
        if not cli._pid():
            cmd = "sudo python3 lab.py up && " + cmd
        return {"ok": False, "needs_root": True, "cmd": cmd,
                "output": "The site isn't running with sudo, so it can't launch labs. Run this in a terminal:\n  " + cmd}
    outputs = []
    if not cli._pid():
        r = run(cli.cmd_up, no_portal=True, flow=None)     # the site changes nothing in the portal
        # up's own "Next: ..." line is for the terminal; here the next step is the lab being launched.
        outputs.append("\n".join(x for x in r["output"].splitlines() if not x.startswith("Next:")))
        if not r["ok"]:
            return {"ok": False, "output": "\n".join(outputs)}
    after = None
    if n == 9:
        after = 5 if when == "soon" else 360
    r = run(cli.cmd_start, lab=n, after=after)
    outputs.append(r["output"])
    return {"ok": r["ok"], "output": "\n\n".join(o for o in outputs if o)}


class LabSite(object):
    """The lab site's pages and API, apart from any server, so that two servers can share it: lab.py ui serves it
    on its own, and the course's serve.py serves the class copy inside the course, under /labs/ (Brian, Dec 3,
    2026: one app, with a Labs button in the course and a way back).

    handle() takes a request and returns (code, content type, body, extra headers). The path is the site's own:
    serve.py takes /labs off the front first. course is the course's address, for "Back to the course"."""

    def __init__(self, key: str, classroom: bool = False, hosts=None, port: Optional[int] = None,
                 course: Optional[str] = None) -> None:
        self.key = key
        self.classroom = classroom
        self.hosts = hosts or set()
        self.port = port
        self.course = course

    # ---- plumbing
    @staticmethod
    def _json(code: int, obj) -> Tuple:
        return code, "application/json", json.dumps(obj).encode(), None

    def _host_ok(self, headers) -> bool:
        """This server's own name or an address, on its own port. A name that isn't ours is how a web page
        reaches a local server through DNS tricks, so it's refused; a plain address can't be used that way,
        and lets a laptop open the site on a host started with --host 0.0.0.0."""
        if self.classroom:                       # nothing on the class copy is private but the answers, behind the key
            return True
        host = (headers.get("Host") or "").lower()
        if host in self.hosts:
            return True
        name, _, port = host.rpartition(":")
        if port != str(self.port):
            return False
        try:
            ipaddress.ip_address(name.strip("[]"))
            return True
        except ValueError:
            return False

    def _key_ok(self, headers) -> bool:
        given = (headers.get("X-Lab-Key") or "").encode("utf-8")
        return hmac.compare_digest(given, self.key.encode("utf-8"))

    def _allowed(self, method: str, path: str, headers) -> bool:
        return self._key_ok(headers) or (self.classroom and (method, path) in CLASS_OPEN)

    @staticmethod
    def _body(raw: bytes) -> Dict:
        try:
            data = json.loads(raw.decode() or "{}") if raw else {}
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    # ---- requests
    def handle(self, method: str, raw_path: str, headers, raw_body: bytes = b"") -> Tuple:
        if not self._host_ok(headers):
            return self._json(403, {"error": "Wrong host"})
        url = urllib.parse.urlsplit(raw_path)
        refused = {"error": "instructor" if self.classroom else "key"}
        if method == "GET":
            if url.path.startswith("/api/"):
                if not self._allowed("GET", url.path, headers):
                    return self._json(403, refused)
                return self._api("GET", url.path, dict(urllib.parse.parse_qsl(url.query)), {})
            return self._static(url.path)
        if method == "POST":
            if not url.path.startswith("/api/") or not self._allowed("POST", url.path, headers):
                return self._json(403, refused)
            if not (headers.get("Content-Type") or "").startswith("application/json"):
                return self._json(415, {"error": "JSON only"})
            return self._api("POST", url.path, {}, self._body(raw_body))
        return self._json(405, {"error": "GET or POST only"})

    def _static(self, path: str) -> Tuple:
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        full = os.path.normpath(os.path.join(UI, rel))
        if not full.startswith(UI + os.sep) or not os.path.isfile(full):
            return 404, "text/plain", b"Not found", None
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            return 200, ctype, f.read(), {"Content-Security-Policy":
                                         "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                         "script-src 'self'; connect-src 'self'; frame-ancestors 'none'"}

    def _api(self, method: str, path: str, q: Dict, body: Dict) -> Tuple:
        route = (method, path)
        lab = catalog.by_id(body.get("id") or q.get("id") or "")
        if self.classroom:
            answered = self._class_api(route, lab, body)
            if answered:
                return answered
        if route == ("GET", "/api/catalog"):
            return self._json(200, catalog.catalog())
        if route == ("GET", "/api/status"):
            return self._json(200, dict(status(), course=self.course))
        if route == ("GET", "/api/hint"):
            if not lab or not lab["engine"] or lab.get("replay"):
                return self._json(404, {"error": "No hints for this one: its steps say what to look for."})
            hints = labs.LABS[lab["engine"]]["hints"]
            k = max(1, min(int(q.get("n") or 1), len(hints)))
            return self._json(200, {"n": k, "of": len(hints), "text": hints[k - 1]})
        if route == ("GET", "/api/answer"):
            if not lab:
                return self._json(404, {"error": "No such lab"})
            reveal = run(cli.cmd_status, reveal=True)["output"] if lab["engine"] and state.load().get("lab") == lab["engine"] else ""
            return self._json(200, {"answer": lab.get("answer", ""), "reveal": reveal})
        if route == ("GET", "/api/agent"):
            return self._json(200, run(cli.cmd_agent))
        if route == ("GET", "/api/portal"):
            return self._json(200, portal.public(portal.load()))
        if route == ("GET", "/api/reset"):
            return self._json(200, portal.plan())
        if route == ("POST", "/api/ask"):
            topic = body.get("topic")
            if not lab or topic not in labs.QUESTIONS:
                return self._json(400, {"error": "Ask about one of: " + ", ".join(labs.QUESTIONS)})
            n = lab["engine"] or 0
            return self._json(200, {"q": labs.QUESTIONS[topic], "a": labs.answer(n, topic, state.load().get("flow", "netflow")),
                                    "who": labs.CUSTOMER.split(",")[0]})
        if route == ("POST", "/api/launch"):
            if not lab:
                return self._json(404, {"error": "No such lab"})
            return self._json(200, launch(lab, body.get("when")))
        if route == ("POST", "/api/check"):
            return self._json(200, run(cli.cmd_check))
        if route == ("POST", "/api/healthy"):
            if not is_root():
                return self._json(200, {"ok": False, "needs_root": True, "cmd": "sudo python3 lab.py start 0",
                                        "output": "Run this in a terminal:\n  sudo python3 lab.py start 0"})
            return self._json(200, run(cli.cmd_start, lab=0, after=None))
        if route == ("POST", "/api/stop"):
            if not is_root():
                return self._json(200, {"ok": False, "needs_root": True, "cmd": "sudo python3 lab.py down",
                                        "output": "Run this in a terminal:\n  sudo python3 lab.py down"})
            return self._json(200, run(cli.cmd_down))
        if route == ("POST", "/api/tell"):
            req = [str(x) for x in (body.get("request") or [])][:3]
            if not is_root():
                cmd = "sudo python3 lab.py tell " + " ".join(req)
                return self._json(200, {"ok": False, "needs_root": True, "cmd": cmd, "output": "Run this in a terminal:\n  " + cmd})
            return self._json(200, run(cli.cmd_tell, request=req))
        if route == ("POST", "/api/portal"):
            problem = portal.save(str(body.get("email", "")), str(body.get("token", "")), str(body.get("region", "us")))
            if problem:
                return self._json(400, {"error": problem})
            return self._json(200, portal.public(portal.load()))
        if route == ("POST", "/api/portal/test"):
            return self._json(200, portal.test(portal.load()))
        if route == ("POST", "/api/portal/forget"):
            portal.forget()
            return self._json(200, portal.public(portal.load()))
        if route == ("POST", "/api/reset"):
            result = {"plan": portal.plan(), "host": None}
            if is_root():
                result["host"] = run(cli.cmd_down)
            else:
                result["host"] = {"ok": False, "needs_root": True, "cmd": "sudo python3 lab.py down",
                                  "output": "Run this in a terminal to stop the lab network:\n  sudo python3 lab.py down"}
            return self._json(200, result)
        return self._json(404, {"error": "No such call"})

    def _class_api(self, route: Tuple[str, str], lab: Optional[Dict], body: Dict) -> Optional[Tuple]:
        """The class copy runs nothing: a button answers with the command for your own host. None if not ours."""
        method, path = route
        if route == ("GET", "/api/status"):
            return self._json(200, dict(class_status(), course=self.course))
        if path.startswith("/api/portal"):
            return self._json(400, {"error": "Your portal details stay on your own lab host. In its terminal: "
                                             "python3 lab.py portal set"})
        if route == ("POST", "/api/launch"):
            if not lab:
                return self._json(404, {"error": "No such lab"})
            if lab["engine"] is None:
                return self._json(200, {"ok": True, "output": "Nothing to launch on your host for this one: follow its steps."})
            return self._json(200, terminal(start_cmd(lab, body.get("when"))))
        if route == ("POST", "/api/check"):
            return self._json(200, terminal("sudo python3 lab.py check"))
        if route == ("POST", "/api/healthy"):
            return self._json(200, terminal("sudo python3 lab.py start 0"))
        if route in (("POST", "/api/stop"), ("POST", "/api/reset")):
            out = terminal("sudo python3 lab.py down")
            return self._json(200, {"plan": portal.plan(), "host": out} if path == "/api/reset" else out)
        if route == ("POST", "/api/tell"):
            return self._json(200, terminal("sudo python3 lab.py tell " + " ".join(str(x) for x in (body.get("request") or [])[:3])))
        return None


def response_headers(ctype: str, body: bytes, extra: Optional[Dict] = None) -> list:
    """The headers every answer from the lab site carries, whichever server sends it."""
    out = [("Content-Type", ctype), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
           ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer")]
    return out + list((extra or {}).items())


class Handler(http.server.BaseHTTPRequestHandler):
    """lab.py ui's own server: it hands every request to its LabSite."""
    server_version = "klab"
    site = None                                      # a LabSite, set by make_server

    def log_message(self, fmt, *args):                 # quiet: the terminal stays readable
        pass

    def _reply(self, result: Tuple) -> None:
        code, ctype, body, extra = result
        self.send_response(code)
        for k, v in response_headers(ctype, body, extra):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._reply(self.site.handle("GET", self.path, self.headers))

    def do_POST(self):
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 65536)
        except ValueError:
            n = 0
        self._reply(self.site.handle("POST", self.path, self.headers, self.rfile.read(n) if n > 0 else b""))


def new_key() -> str:
    """Twelve random URL-safe characters. (The secrets module is Python 3.6+.)"""
    return base64.urlsafe_b64encode(os.urandom(9)).decode()


def _lan_address() -> str:
    """This host's address on its main network, for the link a laptop opens. Connecting a UDP socket sends
    nothing; it only asks the kernel which address it would use (192.0.2.1 is a documentation address)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(host: str, port: int, key: str, classroom: bool = False) -> Server:
    handler = type("LabHandler", (Handler,), {})
    httpd = Server((host, port), handler)
    real_port = httpd.server_address[1]
    names = {"127.0.0.1", "localhost", host}
    hosts = {"%s:%d" % (n, real_port) for n in names if n not in ("", "0.0.0.0")}
    handler.site = LabSite(key, classroom=classroom, hosts=hosts, port=real_port)
    return httpd


def serve(host: str = "127.0.0.1", port: int = 8090, key: Optional[str] = None, open_browser: bool = False,
          classroom: bool = False) -> int:
    key = key or os.environ.get("KLAB_KEY") or new_key()
    try:
        httpd = make_server(host, port, key, classroom)
    except OSError as e:
        print("Can't start the lab site on %s:%d: %s" % (host, port, e.strerror), file=sys.stderr)
        return 1
    port = httpd.server_address[1]
    if classroom:
        lan = (_lan_address() or "127.0.0.1") if host in ("0.0.0.0", "") else host
        print("The class copy of the lab site is running.\n\nFor the room (no key needed):\n\n  http://%s:%d/\n\n"
              "For you, with the answers (keep this link to yourself):\n\n  http://%s:%d/?key=%s\n\n"
              "Students run each lab's commands in their own lab host's terminal.\nCtrl-C to stop." % (lan, port, lan, port, key))
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0
    shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
    url = "http://%s:%d/?key=%s" % (shown, port, key)
    print("The lab site is running. Open:\n\n  %s\n" % url)
    if host not in ("127.0.0.1", "localhost"):
        lan = _lan_address() if host in ("0.0.0.0", "") else host
        if lan and lan != shown:
            print("From your laptop:\n\n  http://%s:%d/?key=%s\n" % (lan, port, key))
        print("Other machines can reach it with the key, so keep the link to yourself.\n")
    if not is_root():
        print("Started without sudo: you can read every lab, but launching them needs sudo python3 lab.py ui.\n")
    print("Ctrl-C to stop.")
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
