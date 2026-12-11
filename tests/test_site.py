"""The lab site (python3 lab.py ui): its catalog, the portal details, the server and its class copy."""
import argparse
import builtins
import contextlib
import getpass
import http.client
import io
import http.server
import json
import os
import re
import stat
import tempfile
import threading
import unittest

os.environ.setdefault("KLAB_HOME", tempfile.mkdtemp(prefix="klab-test-"))

from klab import catalog, cli, labs, portal, site, state, web   # noqa: E402
from giveaways import GIVEAWAYS                                   # noqa: E402  (the same words as test_klab.py)

UI = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "klab", "ui")


def strings(obj):
    """Every piece of text in a catalog entry, however deep."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from strings(v)


def drawings():
    """The source of each tile drawing in ui/art.js, by key."""
    with open(os.path.join(UI, "art.js")) as f:
        src = f.read()
    body = src[src.index("const ART = {"):]
    keys = list(re.finditer(r"^    '?([a-z][a-z-]*)'?: \(\) =>", body, re.M))
    return {m.group(1): body[m.start():(keys[i + 1].start() if i + 1 < len(keys) else len(body))]
            for i, m in enumerate(keys)}


class CatalogTest(unittest.TestCase):
    def test_every_lab_in_lab_py_has_one_page(self):
        for n in labs.LABS:
            pages = [lab for lab in catalog.LABS if lab["engine"] == n and not lab.get("replay")]
            self.assertEqual(len(pages), 1, "lab %d" % n)
            self.assertIs(catalog.for_engine(n), pages[0])

    def test_every_entry_is_complete(self):
        ids, tracks, art = set(), {t["id"] for t in catalog.TRACKS}, drawings()
        for lab in catalog.LABS:
            self.assertNotIn(lab["id"], ids)
            ids.add(lab["id"])
            self.assertIn(lab["track"], tracks, lab["id"])
            self.assertIn(lab["art"], art, lab["id"])
            for k in ("label", "line", "goal", "level", "course"):
                self.assertTrue(lab.get(k), "%s has no %s" % (lab["id"], k))
            self.assertIsInstance(lab["time"], int)
            self.assertTrue(lab.get("title") or lab["engine"], lab["id"])
            for k in lab["needs"] + lab["adds"]:
                self.assertIn(k, catalog.ADDS, lab["id"])
            if lab.get("page"):
                continue
            self.assertTrue(lab["steps"] and lab["look"] and lab["stuck"] and lab["key"] and lab["answer"], lab["id"])
            for s in lab["steps"]:
                # A step is text, or text with a command to run, or text with a screenshot of the portal.
                self.assertTrue(isinstance(s, str) or (s.get("text") and (s.get("cmd") or s.get("shot"))), lab["id"])
                if isinstance(s, dict) and s.get("shot"):
                    self.assertTrue(os.path.isfile(os.path.join(UI, s["shot"]["src"])) and s["shot"].get("alt"),
                                    lab["id"])
            if lab.get("tour") or lab.get("portal_only"):     # nothing to run, ask or hint on its page
                # A value to paste into the portal (an address, an AI Advisor prompt) is fine; a command isn't.
                self.assertFalse(any(isinstance(s, dict) and s.get("cmd") and not s.get("portal")
                                     for s in lab["steps"]), lab["id"])
                pub = catalog.public(lab)
                self.assertEqual((pub["hints"], pub.get("asks")), (0, None), lab["id"])
            elif lab["engine"] is not None:
                self.assertTrue(any("lab.py" in s.get("cmd", "") for s in lab["steps"] if isinstance(s, dict)),
                                "%s: a step should start it from the terminal too" % lab["id"])

    def test_nothing_a_student_reads_first_gives_a_lab_away(self):
        # Tile, page, ticket, steps, what to look for, what it adds, and the tile's drawing. Not the hints after
        # the first, the takeaway shown when done, or the instructor's answer.
        art = drawings()
        for lab in catalog.LABS:
            n = lab["engine"]
            if not n or lab.get("replay"):
                continue
            pub = catalog.public(lab)
            pub.pop("key")                  # shown once the lab is marked done
            pub.pop("asks", None)           # the same questions on every lab, as lab.py ask lists them
            text = " ".join(strings(pub)) + " " + art[lab["art"]]
            for w in GIVEAWAYS.get(n, []):
                self.assertNotIn(w.lower(), text.lower(), "%s leaks %r" % (lab["id"], w))

    def test_the_answers_stay_out_of_the_catalog(self):
        cat = catalog.catalog()
        self.assertFalse(any("answer" in lab for lab in cat["labs"]))
        dump = json.dumps(cat)
        for lab in catalog.LABS:
            if lab.get("answer"):
                self.assertNotIn(lab["answer"], dump)

    def test_a_replay_brings_back_traffic_not_a_ticket(self):
        for lab in catalog.LABS:
            if lab.get("replay"):
                pub = catalog.public(lab)
                self.assertNotIn("ticket", pub)
                self.assertEqual(pub["hints"], 0)

    def test_every_drawing_is_used_and_uses_only_the_course_colors(self):
        art = drawings()
        self.assertEqual(set(art), {lab["art"] for lab in catalog.LABS})
        for key, src in art.items():
            self.assertNotRegex(src, r"#[0-9a-fA-F]{3,6}\b", key)


def details(email="", token="", region="us", agent="", credential="", plan=""):
    return {"email": email, "token": token, "region": region, "agent": agent, "credential": credential, "plan": plan}


class PortalTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="klab-portal-")
        self.file = os.path.join(self.dir, ".kentik.env")
        os.environ["KLAB_PORTAL_FILE"] = self.file
        self.saved_env = {k: os.environ.pop(k) for k in portal.KEYS + ("KLAB_PORTAL_BASE", "KLAB_BASHRC")
                          if k in os.environ}

    def tearDown(self):
        for k in portal.KEYS + ("KLAB_PORTAL_FILE", "KLAB_PORTAL_BASE", "KLAB_BASHRC"):
            os.environ.pop(k, None)
        os.environ.update({k: v for k, v in self.saved_env.items() if k != "KLAB_PORTAL_FILE"})

    def test_details_are_kept_for_this_user_only(self):
        self.assertIsNone(portal.save("student@example.com", "abcdefgh12345678", "eu"))
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)
        self.assertEqual(portal.load(), details("student@example.com", "abcdefgh12345678", "eu"))

    def test_they_are_export_lines_a_shell_can_read(self):
        portal.save("student@example.com", "abcdefgh12345678", "eu", agent="4321", credential="klab")
        with open(self.file) as f:
            text = f.read()
        self.assertIn("export KENTIK_EMAIL='student@example.com'\n", text)
        self.assertIn("export KENTIK_SNMP_CREDENTIAL='klab'\n", text)
        import subprocess
        out = subprocess.check_output(["bash", "-c", '. "$1" && echo "$KENTIK_API_TOKEN $KENTIK_AGENT_ID"', "-",
                                       self.file], universal_newlines=True)
        self.assertEqual(out.strip(), "abcdefgh12345678 4321")

    def test_a_file_written_by_hand_is_read_too(self):
        with open(self.file, "w") as f:
            f.write('# mine\nKENTIK_EMAIL=student@example.com\nexport KENTIK_API_TOKEN="abcdefgh12345678"\n'
                    "export KENTIK_PLAN_ID=77\n")
        self.assertEqual(portal.load(), details("student@example.com", "abcdefgh12345678", plan="77"))
        portal.save("student@example.com", "", "us")              # a save keeps the plan and the other lines
        self.assertEqual(portal.load()["plan"], "77")
        with open(self.file) as f:
            self.assertTrue(f.read().startswith("# mine\n"))

    def test_the_environment_wins_over_the_file(self):
        portal.save("student@example.com", "abcdefgh12345678", "us")
        os.environ["KENTIK_EMAIL"] = "other@example.com"
        os.environ["KENTIK_REGION"] = "EU"
        self.assertEqual(portal.load(), details("other@example.com", "abcdefgh12345678", "eu"))
        self.assertEqual(portal.from_env(), ["email", "region"])
        self.assertEqual(portal.public(portal.load())["from_env"], ["email", "region"])

    def test_every_new_terminal_reads_the_file(self):
        rc = os.path.join(self.dir, ".bashrc")
        with open(rc, "w") as f:
            f.write("alias ll='ls -l'\n")
        os.environ["KLAB_BASHRC"] = rc
        portal.save("student@example.com", "abcdefgh12345678", "us")
        portal.save("student@example.com", "", "us")
        with open(rc) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[0], "alias ll='ls -l'")
        self.assertEqual(len([ln for ln in lines if ln.endswith(portal.MARK)]), 1)       # once, however often
        self.assertIn(". '%s'" % self.file, lines[1])
        self.assertEqual(portal.shell_file(), rc)
        portal.forget()
        with open(rc) as f:
            self.assertEqual(f.read(), "alias ll='ls -l'\n")
        self.assertIsNone(portal.shell_file())

    def test_the_nms_details_are_kept_and_checked(self):
        portal.save("student@example.com", "abcdefgh12345678", "us", agent="ab12-cd34", credential="klab v2c")
        portal.save("student@example.com", "", "us")                  # None keeps them
        cfg = portal.load()
        self.assertEqual((cfg["agent"], cfg["credential"]), ("ab12-cd34", "klab v2c"))
        self.assertTrue(portal.public(cfg)["nms"])
        self.assertTrue(portal.save("student@example.com", "", "us", agent="has space"))
        self.assertTrue(portal.save("student@example.com", "", "us", credential="it's"))
        portal.save("student@example.com", "", "us", agent="", credential="")     # '' clears them
        self.assertFalse(portal.public(portal.load())["nms"])

    def test_a_page_never_sees_the_token(self):
        portal.save("student@example.com", "abcdefgh12345678", "us")
        pub = portal.public(portal.load())
        self.assertNotIn("abcdefgh12345678", json.dumps(pub))
        self.assertEqual(pub["token_end"], "5678")
        self.assertTrue(pub["connected"])

    def test_an_empty_token_keeps_the_saved_one(self):
        portal.save("student@example.com", "abcdefgh12345678", "us")
        portal.save("other@example.com", "", "us")
        self.assertEqual(portal.load()["token"], "abcdefgh12345678")

    def test_bad_details_are_refused(self):
        self.assertTrue(portal.save("not an email", "abc", "us"))
        self.assertTrue(portal.save("student@example.com", "has a space", "us"))
        self.assertTrue(portal.save("student@example.com", "abcdefgh", "mars"))
        self.assertFalse(os.path.exists(self.file))

    def test_forget_keeps_the_files_other_lines(self):
        with open(self.file, "w") as f:
            f.write("OTHER_TOOL=1\n")
        portal.save("student@example.com", "abcdefgh12345678", "us")
        portal.forget()
        with open(self.file) as f:
            self.assertEqual(f.read(), "OTHER_TOOL=1\n")

    def test_an_unreachable_portal_says_so_plainly(self):
        portal.save("student@example.com", "abcdefgh12345678", "us")
        os.environ["KLAB_PORTAL_BASE"] = "http://127.0.0.1:9/api/v5"
        r = portal.test(portal.load())
        self.assertFalse(r["ok"])
        self.assertIn("Couldn't reach", r["message"])

    def test_the_test_reads_the_device_list_with_the_users_details(self):
        seen = {}

        class FakeKentik(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.update(path=self.path, email=self.headers.get("X-CH-Auth-Email"),
                            token=self.headers.get("X-CH-Auth-API-Token"))
                ok = seen["token"] == "abcdefgh12345678"
                body = json.dumps({"devices": [{"device_name": "edge-rtr-01"}, {"device_name": "a-real-router"}]}
                                  if ok else {"error": "no"}).encode()
                self.send_response(200 if ok else 401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), FakeKentik)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            os.environ["KLAB_PORTAL_BASE"] = "http://127.0.0.1:%d/api/v5" % srv.server_address[1]
            portal.save("student@example.com", "abcdefgh12345678", "us")
            r = portal.test(portal.load())
            self.assertTrue(r["ok"], r)
            self.assertEqual(seen, {"path": "/api/v5/devices", "email": "student@example.com", "token": "abcdefgh12345678"})
            self.assertIn("2 devices, 1 of them the lab's", r["message"])
            portal.save("student@example.com", "wrongtoken123456", "us")
            self.assertIn("didn't accept", portal.test(portal.load())["message"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_a_reset_takes_out_what_the_labs_added_and_keeps_the_agent(self):
        plan = portal.plan()
        self.assertIn("Universal Agent", " ".join(plan["keep"]))
        self.assertNotIn("agent", [x["kind"] for x in plan["portal"]])
        added = {a for lab in catalog.LABS for a in lab["adds"]} - {"agent"}
        self.assertEqual({x["kind"] for x in plan["portal"]}, added)
        for x in plan["portal"]:
            self.assertTrue(x["how"], x["kind"])

    def run_portal(self, action, answers=()):
        """lab.py portal <action>, typing the answers in turn."""
        typed = list(answers)
        real_input, real_getpass = builtins.input, getpass.getpass
        builtins.input = lambda prompt="": typed.pop(0)
        getpass.getpass = lambda prompt="": typed.pop(0)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = cli.cmd_portal(argparse.Namespace(action=action))
        finally:
            builtins.input, getpass.getpass = real_input, real_getpass
        return rc, out.getvalue()

    def test_the_terminal_saves_tests_and_forgets_the_details(self):
        os.environ["KLAB_PORTAL_BASE"] = "http://127.0.0.1:9/api/v5"
        rc, text = self.run_portal("set", ["student@example.com", "abcdefgh12345678", "eu", "4321", "klab"])
        self.assertIn("Saved in", text)
        self.assertIn("Couldn't reach", text)              # saved, but the portal can't be reached from here
        self.assertEqual(rc, 1)
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)
        self.assertEqual(portal.load()["region"], "eu")
        rc, text = self.run_portal("show")
        self.assertIn("ends 5678", text)
        self.assertIn("agent 4321, SNMP credential 'klab'", text)
        self.assertNotIn("abcdefgh12345678", text)
        rc, text = self.run_portal("set", ["", "", "", "", ""])    # Enter keeps everything
        self.assertEqual(portal.load(), details("student@example.com", "abcdefgh12345678", "eu", "4321", "klab"))
        self.run_portal("forget")
        self.assertFalse(os.path.exists(self.file))
        self.assertIn("lab.py portal set", self.run_portal("show")[1])


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = os.path.join(tempfile.mkdtemp(prefix="klab-portal-"), ".kentik.env")
        os.environ["KLAB_PORTAL_FILE"] = cls.env
        portal.save("student@example.com", "abcdefgh12345678", "us")
        cls.httpd = web.make_server("127.0.0.1", 0, "test-key")
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        os.environ.pop("KLAB_PORTAL_FILE", None)

    def req(self, method, path, body=None, key="test-key", host=None, ctype="application/json"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": host or "127.0.0.1:%d" % self.port}
        if key:
            headers["X-Lab-Key"] = key
        data = None
        if body is not None:
            data = json.dumps(body).encode() if ctype == "application/json" else body.encode()
            headers["Content-Type"] = ctype
        c.request(method, path, body=data, headers=headers)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw.decode()), r
        except ValueError:
            return r.status, raw, r

    def test_every_call_needs_the_key(self):
        self.assertEqual(self.req("GET", "/api/status", key=None)[0], 403)
        self.assertEqual(self.req("GET", "/api/status", key="wrong")[0], 403)
        self.assertEqual(self.req("GET", "/api/status", key="t\u00e9st-key")[0], 403)     # not ASCII: still just a no
        self.assertRegex(web.new_key(), r"^[A-Za-z0-9_-]{12}$")
        self.assertEqual(self.req("POST", "/api/check", {}, key=None)[0], 403)
        self.assertEqual(self.req("GET", "/api/status")[0], 200)

    def test_another_host_name_is_refused(self):
        self.assertEqual(self.req("GET", "/api/status", host="attacker.example:%d" % self.port)[0], 403)
        self.assertEqual(self.req("GET", "/", host="attacker.example")[0], 403)
        self.assertEqual(self.req("GET", "/api/status", host="10.9.8.7:%d" % (self.port + 1))[0], 403)

    def test_a_laptop_can_use_the_hosts_address(self):
        self.assertEqual(self.req("GET", "/api/status", host="10.9.8.7:%d" % self.port)[0], 200)
        self.assertEqual(self.req("GET", "/api/status", host="[::1]:%d" % self.port)[0], 200)
        self.assertEqual(self.req("GET", "/api/status", host="localhost:%d" % self.port)[0], 200)

    def test_it_serves_its_pages_and_nothing_else(self):
        code, body, r = self.req("GET", "/", key=None)
        self.assertEqual(code, 200)
        self.assertIn(b"app.js", body)
        self.assertIn("script-src 'self'", r.getheader("Content-Security-Policy"))
        for path in ("/../web.py", "/..%2fweb.py", "/../../lab.py", "/nothing.js"):
            self.assertEqual(self.req("GET", path, key=None)[0], 404, path)

    def test_a_change_must_come_as_json(self):
        self.assertEqual(self.req("POST", "/api/check", "x", ctype="text/plain")[0], 415)

    def test_the_status_never_hints_at_a_fault(self):
        code, st, _ = self.req("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertNotIn("devices", st)                  # how much each device sends would give lab 5 away
        self.assertEqual(st["agent_port"], site.AGENT_PORT)
        self.assertNotIn("abcdefgh12345678", json.dumps(st))
        self.assertEqual(st["portal"]["token_end"], "5678")

    def test_the_customer_answers_for_that_lab(self):
        code, r, _ = self.req("POST", "/api/ask", {"id": "lab-2", "topic": "port"})
        self.assertEqual(code, 200)
        self.assertEqual(r["a"], labs.answer(2, "port"))
        self.assertEqual(self.req("POST", "/api/ask", {"id": "lab-2", "topic": "secrets"})[0], 400)

    def test_hints_step_and_stop_at_the_last(self):
        self.assertEqual(self.req("GET", "/api/hint?id=lab-2&n=1")[1]["text"], labs.LABS[2]["hints"][0])
        self.assertEqual(self.req("GET", "/api/hint?id=lab-2&n=9")[1]["n"], 3)
        self.assertEqual(self.req("GET", "/api/hint?id=setup")[0], 404)
        self.assertEqual(self.req("GET", "/api/hint?id=alerting")[0], 404)

    def test_the_answer_comes_only_from_its_own_call(self):
        code, r, _ = self.req("GET", "/api/answer?id=lab-2")
        self.assertEqual(code, 200)
        self.assertIn("2055", r["answer"])
        self.assertNotIn("2055", json.dumps(self.req("GET", "/api/catalog")[1]))

    def test_the_reset_plan_keeps_the_agent(self):
        code, r, _ = self.req("GET", "/api/reset")
        self.assertEqual(code, 200)
        self.assertIn("Universal Agent", " ".join(r["keep"]))

    def test_without_sudo_the_site_shows_the_command(self):
        real = web.is_root
        web.is_root = lambda: False
        try:
            for path, body in (("/api/launch", {"id": "lab-2"}), ("/api/healthy", {}), ("/api/stop", {}),
                               ("/api/tell", {"request": ["port", "9995"]})):
                code, r, _ = self.req("POST", path, body)
                self.assertEqual(code, 200, path)
                self.assertTrue(r["needs_root"], path)
                self.assertIn("sudo python3 lab.py", r["cmd"], path)
            self.assertIn("start 2", self.req("POST", "/api/launch", {"id": "lab-2"})[1]["cmd"])
        finally:
            web.is_root = real

    def test_a_lab_with_nothing_to_launch_says_so(self):
        code, r, _ = self.req("POST", "/api/launch", {"id": "synthetics"})
        self.assertEqual(code, 200)
        self.assertIn("Nothing to launch", r["output"])
        self.assertEqual(self.req("POST", "/api/launch", {"id": "no-such-lab"})[0], 404)


class ClassCopyTest(unittest.TestCase):
    """lab.py ui --classroom: the instructor's copy for the room. It runs nothing; only the answers need the key."""
    @classmethod
    def setUpClass(cls):
        cls.httpd = web.make_server("127.0.0.1", 0, "test-key", classroom=True)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    req = ServerTest.req

    def test_the_room_reads_the_labs_without_the_key(self):
        self.assertEqual(self.req("GET", "/api/catalog", key=None)[0], 200)
        code, st, _ = self.req("GET", "/api/status", key=None, host="instructor-laptop.local:%d" % self.port)
        self.assertEqual(code, 200)
        self.assertTrue(st["classroom"])
        self.assertIsNone(st["portal"])
        self.assertFalse(st["network"])
        self.assertEqual(self.req("GET", "/api/hint?id=lab-2&n=1", key=None)[0], 200)
        code, r, _ = self.req("POST", "/api/ask", {"id": "lab-2", "topic": "ips"}, key=None)
        self.assertEqual(r["a"], labs.answer(2, "ips"))

    def test_the_answers_need_the_key(self):
        code, r, _ = self.req("GET", "/api/answer?id=lab-2", key=None)
        self.assertEqual((code, r["error"]), (403, "instructor"))
        self.assertIn("2055", self.req("GET", "/api/answer?id=lab-2")[1]["answer"])

    def test_every_button_gives_the_command_for_your_own_host(self):
        before = state.load()
        want = [("/api/launch", {"id": "lab-2"}, "sudo python3 lab.py start 2"),
                ("/api/launch", {"id": "grid"}, "sudo python3 lab.py start 13"),
                ("/api/check", {}, "sudo python3 lab.py check"),
                ("/api/healthy", {}, "sudo python3 lab.py start 0"),
                ("/api/stop", {}, "sudo python3 lab.py down"),
                ("/api/tell", {"request": ["port", "9995"]}, "sudo python3 lab.py tell port 9995")]
        for path, body, cmd in want:
            code, r, _ = self.req("POST", path, body, key=None)
            self.assertEqual((code, r["terminal"], r["cmd"]), (200, True, cmd), path)
        code, r, _ = self.req("POST", "/api/reset", {}, key=None)
        self.assertEqual(r["host"]["cmd"], "sudo python3 lab.py down")
        self.assertIn("Nothing to launch", self.req("POST", "/api/launch", {"id": "synthetics"}, key=None)[1]["output"])
        self.assertEqual(state.load(), before)               # nothing ran here

    def test_portal_details_never_reach_the_class_copy(self):
        code, r, _ = self.req("POST", "/api/portal", {"email": "a@example.com", "token": "abcdefgh12345678"})
        self.assertEqual(code, 400)
        self.assertIn("lab.py portal set", r["error"])
        self.assertEqual(self.req("POST", "/api/portal/test", {})[0], 400)


if __name__ == "__main__":
    unittest.main()
