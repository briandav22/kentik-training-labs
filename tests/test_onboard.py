"""Onboarding (klab/onboard.py): adding the labs' sites and devices to a portal, against a stand-in for
Kentik's two APIs (the v5 plans list, and the Site and Device APIs)."""
import contextlib
import http.server
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

os.environ.setdefault("KLAB_HOME", tempfile.mkdtemp(prefix="klab-test-"))

from klab import cli, onboard, portal, sflow, sites   # noqa: E402

EMAIL, TOKEN = "student@example.com", "abcdefgh12345678"
CFG = {"email": EMAIL, "token": TOKEN, "region": "us", "agent": "", "credential": "", "plan": ""}


class FakeKentik(object):
    """The portal's side: sites and devices in memory, and the calls it was sent."""

    def __init__(self, hyphens=True, branch=True, busy=1, plans=None):
        self.hyphens, self.branch, self.busy = hyphens, branch, busy
        self.archive_first, self.archived, self.stuck = False, set(), set()   # deletes: see _delete
        self.plans = plans if plans is not None else [     # like Brian's portal, Dec 6, 2026: more room on the DNS plan
            {"id": 13, "name": "DNS Analytics Plan", "active": True, "max_devices": 10000, "devices": []},
            {"id": 11, "name": "Free Flowpak Plan", "active": True, "max_devices": 10, "devices": []},
            {"id": 12, "name": "Old plan", "active": False, "max_devices": 100, "devices": []}]
        self.sites, self.devices, self.calls = [], [], []

    def _site(self, body):
        site = body["site"]
        if site["type"] == onboard.BRANCH and not self.branch:
            return 400, {"error": "invalid site type"}
        site = dict(site, id=str(100 + len(self.sites)))
        self.sites.append(site)
        return 200, {"site": site}

    DNS_ONLY = ("internal validation (_dns_analytics_plan_requires_dns_server: DNS Analytics plans can only be used "
                "with DNS Server devices.)")      # what Kentik said to Brian's portal, Dec 6, 2026

    def _refused(self, dev):
        """Why the portal refuses a device, or ''."""
        plan = [p for p in self.plans if p["id"] == dev.get("planId")]
        if plan and "DNS Analytics" in plan[0].get("name", ""):
            return self.DNS_ONLY
        if not self.hyphens and "-" in dev["deviceName"]:
            return "deviceName may only have letters, digits and underscores"
        return ""

    def _add(self, dev):
        dev = dict(dev, id=str(500 + len(self.devices)))
        self.devices.append(dev)
        return dev

    def _delete(self, items, item_id, label):
        """DELETE one device or site. With archive_first, a device's first delete only archives it (it stays
        listed); anything named in stuck is refused, as a site with other devices in it might be."""
        item = [x for x in items if x["id"] == item_id]
        if not item:
            return 404, {"code": 5, "message": "not found"}
        if item[0].get(label) in self.stuck:
            return 400, {"code": 9, "message": "it can't be deleted yet"}
        if self.archive_first and label == "deviceName" and item_id not in self.archived:
            self.archived.add(item_id)
            return 200, {}
        items.remove(item[0])
        return 200, {}

    def handle(self, method, path, body, headers):
        self.calls.append((method, path, body))
        if headers.get("X-CH-Auth-Email") != EMAIL or headers.get("X-CH-Auth-API-Token") != TOKEN:
            return 401, {"error": "unauthorized"}
        route = urllib.parse.urlsplit(path).path
        if (method, route) == ("GET", "/api/v5/plans"):
            return 200, {"plans": self.plans}
        if (method, route) == ("GET", onboard.SITE_PATH):
            return 200, {"sites": self.sites}
        if (method, route) == ("POST", onboard.SITE_PATH):
            return self._site(body)
        if (method, route) == ("GET", onboard.DEVICE_PATH):
            return 200, {"devices": [{"id": d["id"], "deviceName": d["deviceName"]} for d in self.devices]}
        if (method, route) == ("POST", onboard.DEVICE_PATH + "/batch_create"):
            if self.busy:
                self.busy -= 1
                return 429, {"error": "slow down"}
            done = [self._add(d) for d in body["devices"] if not self._refused(d)]
            return 200, {"devices": done, "failedDevices": [d["deviceName"] for d in body["devices"] if self._refused(d)]}
        if (method, route) == ("POST", onboard.DEVICE_PATH):
            why = self._refused(body["device"])
            if why:
                return 400, {"code": 3, "message": why, "details": []}
            return 200, {"device": self._add(body["device"])}
        if (method, route) == ("PUT", onboard.DEVICE_PATH + "/batch_update"):
            return 200, {"devices": [{"id": d["id"]} for d in body["devices"]], "failedDevices": []}
        if method == "DELETE" and route.startswith(onboard.DEVICE_PATH + "/"):
            return self._delete(self.devices, route.rsplit("/", 1)[1], "deviceName")
        if method == "DELETE" and route.startswith(onboard.SITE_PATH + "/"):
            return self._delete(self.sites, route.rsplit("/", 1)[1], "title")
        return 404, {"error": "no such call"}


class OnboardTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeKentik()
        fake = self.fake

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode()) if n else None
                code, out = fake.handle(self.command, self.path, body, self.headers)
                raw = json.dumps(out).encode()
                self.send_response(code)
                if code == 429:
                    self.send_header("Retry-After", "0")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_DELETE = _any

        self.srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        os.environ["KLAB_GRPC_BASE"] = base
        os.environ["KLAB_PORTAL_BASE"] = base + "/api/v5"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.environ.pop("KLAB_GRPC_BASE", None)
        os.environ.pop("KLAB_PORTAL_BASE", None)

    def run_it(self, cfg=CFG, update=False, **kw):
        said = []
        ok = onboard.onboard(cfg, update=update, say=said.append,
                             client=onboard.Client(cfg, sleep=lambda s: None), **kw)
        return ok, "\n".join(said)

    def test_adds_six_sites_and_eight_devices_then_checks(self):
        ok, text = self.run_it()
        self.assertTrue(ok, text)
        self.assertIn("Checked: all 8 devices and 6 sites are in your portal.", text)
        types = {s["title"]: s["type"] for s in self.fake.sites}
        self.assertEqual(set(types), set(sites.site_names()))
        self.assertEqual(types["Branch outage"], onboard.BRANCH)
        self.assertEqual(types["Lab network"], onboard.DATA_CENTER)
        ids = {s["title"]: s["id"] for s in self.fake.sites}
        want = sites.devices()
        self.assertEqual({d["deviceName"] for d in self.fake.devices}, set(want))
        for d in self.fake.devices:
            self.assertEqual(d["siteId"], ids[want[d["deviceName"]]["site"]])
            self.assertEqual(d["sendingIps"], [want[d["deviceName"]]["ip"]])
            self.assertEqual((d["planId"], d["deviceSampleRate"]), (11, 1))      # Free Flowpak, not the DNS plan
            self.assertNotIn("nms", d)
        self.assertIn("NMS:     not set up", text)
        posts = [c for c in self.fake.calls if c[1].endswith("/batch_create")]
        self.assertEqual(len(posts), 2)                                       # busy once, then done

    def test_running_it_again_adds_nothing(self):
        self.run_it()
        before = len(self.fake.calls)
        ok, text = self.run_it()
        self.assertTrue(ok, text)
        self.assertFalse([c for c in self.fake.calls[before:] if c[0] != "GET" and "plans" not in c[1]])
        self.assertIn("already there", text)
        self.assertEqual(len(self.fake.devices), 8)

    def test_with_an_agent_and_a_credential_each_device_gets_nms(self):
        ok, text = self.run_it(dict(CFG, agent="12345", credential="klab"))
        self.assertTrue(ok, text)
        for d in self.fake.devices:
            self.assertEqual(d["nms"], {"agentId": "12345", "ipAddress": d["sendingIps"][0],
                                        "snmp": {"credentialName": "klab", "port": 161}})
        self.assertIn("polled at its own address by agent 12345", text)

    def test_a_portal_that_refuses_hyphens_gets_underscores(self):
        self.fake.hyphens = False
        ok, text = self.run_it()
        self.assertTrue(ok, text)
        self.assertIn("edge_rtr_01", {d["deviceName"] for d in self.fake.devices})
        self.assertIn("underscores", text)
        ok, text = self.run_it()                     # and the next run finds them under those names
        self.assertTrue(ok, text)
        self.assertEqual(len(self.fake.devices), 8)

    def test_a_portal_that_refuses_the_branch_type_gets_data_centers(self):
        self.fake.branch = False
        ok, text = self.run_it()
        self.assertTrue(ok, text)
        self.assertEqual({s["type"] for s in self.fake.sites}, {onboard.DATA_CENTER})

    def test_a_token_kentik_refuses_stops_plainly_and_is_never_printed(self):
        ok, text = self.run_it(dict(CFG, token="wrongtoken123456"))
        self.assertFalse(ok)
        self.assertIn("didn't accept", text)
        self.assertNotIn("wrongtoken123456", text)
        self.assertEqual(self.fake.devices, [])

    def test_no_active_plan_says_what_to_do(self):
        self.fake.plans = [{"id": 12, "name": "Old plan", "active": False}]
        ok, text = self.run_it()
        self.assertFalse(ok)
        self.assertIn("KENTIK_PLAN_ID", text)
        ok, text = self.run_it(dict(CFG, plan="77"))
        self.assertTrue(ok, text)
        self.assertEqual({d["planId"] for d in self.fake.devices}, {77})

    def test_a_dns_analytics_plan_refuses_the_devices_as_it_did_in_brians_portal(self):
        ok, text = self.run_it(dict(CFG, plan="13"))         # KENTIK_PLAN_ID still picks a plan by hand
        self.assertFalse(ok)
        self.assertIn("Plan:    id 13, from KENTIK_PLAN_ID", text)
        self.assertIn("couldn't add edge-rtr-01", text)
        self.assertIn("DNS Analytics plans can only be used with DNS Server devices", text)
        self.assertEqual(len(self.fake.sites), 6)
        self.assertEqual(self.fake.devices, [])

    def test_without_a_free_flowpak_plan_it_adds_nothing_and_lists_the_plans(self):
        self.fake.plans = [{"id": 13, "name": "DNS Analytics Plan", "active": True, "max_devices": 10000},
                           {"id": 12, "name": "Old plan", "active": False}]
        ok, text = self.run_it()
        self.assertFalse(ok)
        self.assertIn("no Free Flowpak Plan", text)
        self.assertIn("(its plans: DNS Analytics Plan, id 13)", text)
        self.assertIn("KENTIK_PLAN_ID", text)
        self.assertEqual((self.fake.sites, self.fake.devices), ([], []))

    def test_update_sets_the_devices_back(self):
        self.run_it()
        ok, text = self.run_it(update=True)
        self.assertTrue(ok, text)
        puts = [c for c in self.fake.calls if c[0] == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(sorted(d["deviceName"] for d in puts[0][2]["devices"]), sorted(sites.devices()))
        self.assertTrue(all(d.get("id") for d in puts[0][2]["devices"]))
        self.assertIn("set back to the labs' settings", text)

    def test_with_sflow_each_device_gets_the_rate_it_samples_at(self):
        ok, text = self.run_it(flow="sflow", switched=True)
        self.assertTrue(ok, text)
        self.assertEqual({d["deviceName"]: d["deviceSampleRate"] for d in self.fake.devices},
                         {n: 1 if d["kind"] == "paloalto" else sflow.rate(n) for n, d in sites.devices().items()})
        self.assertNotIn("Sample rate:", text)                 # just added, so already right

    def test_switching_says_how_to_set_the_rate_again(self):
        self.run_it()
        ok, text = self.run_it(flow="sflow", switched=True)
        self.assertTrue(ok, text)
        self.assertIn("python3 lab.py onboard --update", text)
        self.assertEqual({d["deviceSampleRate"] for d in self.fake.devices}, {1})     # nothing changed unasked
        ok, text = self.run_it(update=True, flow="sflow", switched=True)
        self.assertNotIn("Sample rate:", text)
        puts = [c for c in self.fake.calls if c[0] == "PUT"]
        self.assertEqual({d["deviceName"]: d["deviceSampleRate"] for d in puts[-1][2]["devices"]},
                         {n: 1 if d["kind"] == "paloalto" else sflow.rate(n) for n, d in sites.devices().items()})
        ok, text = self.run_it(flow="sflow")                     # no switch, no note
        self.assertNotIn("Sample rate:", text)

    def reset_it(self, answer="yes", **kw):
        said = []
        ok = onboard.reset(CFG, say=said.append, ask=None if answer is None else (lambda q: answer),
                           client=onboard.Client(CFG, sleep=lambda s: None), **kw)
        return ok, "\n".join(said)

    def test_reset_takes_out_only_what_the_labs_added(self):
        self.run_it()
        self.fake.devices.append({"id": "900", "deviceName": "core-router-hq"})
        self.fake.sites.append({"id": "990", "title": "HQ", "type": onboard.DATA_CENTER})
        ok, text = self.reset_it()
        self.assertTrue(ok, text)
        self.assertEqual([d["deviceName"] for d in self.fake.devices], ["core-router-hq"])
        self.assertEqual([x["title"] for x in self.fake.sites], ["HQ"])
        self.assertIn("Kept:    your Universal Agent", text)
        self.assertIn("Removed 8 devices and 6 sites.", text)
        self.assertNotIn(TOKEN, text)
        deletes = [c[1] for c in self.fake.calls if c[0] == "DELETE"]
        self.assertEqual(len(deletes), 14)
        self.assertTrue(all(onboard.DEVICE_PATH in x for x in deletes[:8]))          # the devices first
        self.assertTrue(all(onboard.SITE_PATH in x for x in deletes[8:]))
        ok, text = self.run_it()                                                      # and up adds them again
        self.assertTrue(ok, text)
        self.assertEqual((len(self.fake.devices), len(self.fake.sites)), (9, 7))

    def test_reset_asks_first(self):
        self.run_it()
        ok, text = self.reset_it(answer="no")
        self.assertFalse(ok)
        self.assertIn("Nothing removed.", text)
        self.assertEqual((len(self.fake.devices), len(self.fake.sites)), (8, 6))
        self.assertFalse([c for c in self.fake.calls if c[0] == "DELETE"])

    def test_a_dry_run_only_lists(self):
        self.run_it()
        ok, text = self.reset_it(answer=None, dry_run=True)
        self.assertTrue(ok, text)
        self.assertIn("dry run", text)
        for name in list(sites.devices()) + sites.site_names():
            self.assertIn(name, text)
        self.assertEqual((len(self.fake.devices), len(self.fake.sites)), (8, 6))

    def test_reset_with_nothing_there_says_so(self):
        ok, text = self.reset_it()
        self.assertTrue(ok, text)
        self.assertIn("Nothing to remove", text)

    def test_a_device_that_a_first_delete_only_archives_still_goes(self):
        self.fake.archive_first = True
        self.run_it()
        ok, text = self.reset_it(answer=None)
        self.assertTrue(ok, text)
        self.assertEqual((self.fake.devices, self.fake.sites), ([], []))

    def test_reset_finds_the_names_with_underscores(self):
        self.fake.hyphens = False
        self.run_it()
        ok, text = self.reset_it(answer=None)
        self.assertTrue(ok, text)
        self.assertIn("edge_rtr_01", text)
        self.assertEqual(self.fake.devices, [])

    def test_a_delete_kentik_refuses_is_reported_with_its_reason(self):
        self.run_it()
        self.fake.stuck = {"Branch outage"}
        ok, text = self.reset_it(answer=None)
        self.assertFalse(ok)
        self.assertIn("Still in your portal: Branch outage", text)
        self.assertIn("can't be deleted yet", text)
        self.assertEqual(self.fake.devices, [])
        self.assertEqual([x["title"] for x in self.fake.sites], ["Branch outage"])

    def test_the_command_asks_then_says_how_to_add_them_again(self):
        self.run_it()
        out = io.StringIO()
        with mock.patch.object(portal, "load", return_value=CFG), mock.patch.object(onboard, "PAUSE", 0), \
                mock.patch("builtins.input", return_value="yes") as asked, contextlib.redirect_stdout(out):
            rc = cli.main(["portal", "reset"])
        self.assertEqual(rc, 0, out.getvalue())
        asked.assert_called_once()
        self.assertIn("sudo python3 lab.py up", out.getvalue())
        self.assertEqual((self.fake.devices, self.fake.sites), ([], []))

    def test_up_without_portal_details_says_how_to_add_them(self):
        said = []
        self.assertFalse(onboard.onboard(dict(CFG, email="", token=""), say=said.append))
        self.assertIn("lab.py portal set", said[0])
        self.assertEqual(self.fake.calls, [])


class OnboardPartsTest(unittest.TestCase):
    def test_the_dry_run_calls_nothing_and_shows_everything(self):
        os.environ["KLAB_PORTAL_FILE"] = os.path.join(tempfile.mkdtemp(prefix="klab-portal-"), ".kentik.env")
        self.addCleanup(os.environ.pop, "KLAB_PORTAL_FILE", None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["onboard", "--dry-run"])
        text = out.getvalue()
        for name in list(sites.devices()) + sites.site_names():
            self.assertIn(name, text)
        self.assertNotIn("abcdefgh", text)

    def test_flow_devices_go_on_the_free_flowpak_plan(self):
        dns = {"id": 1, "name": "DNS Analytics Plan", "active": True, "max_devices": 10000, "devices": []}
        free = {"id": 2, "name": "Free Flowpak Plan", "active": True, "max_devices": "20", "devices": [{}] * 4}
        pick = onboard.pick_plan
        self.assertEqual(pick([dns, free]), (2, "Free Flowpak Plan (id 2, room for 16 more devices)"))
        self.assertEqual(pick([dns, dict(free, name=" free  FLOWPAK plan ")])[0], 2)          # case and spaces
        self.assertEqual(pick([dns, dict(free, name="Free FlowPak")])[0], 2)                  # Flowpak in the name
        self.assertEqual(pick([dict(free, id=3, name="Flow Pak 2"), free])[0], 2)             # the exact name first
        self.assertEqual(pick([dns, dict(free, active=False)])[0], None)                      # not active
        self.assertEqual(pick([dns]), (None, "your portal has no Free Flowpak Plan, the plan for flow devices "
                                             "(its plans: DNS Analytics Plan, id 1)"))
        self.assertEqual(pick([]), (None, "your portal shows no active plan"))

    def test_a_batch_failure_is_anything_not_done(self):
        sent = [{"deviceName": n} for n in ("a", "b", "c")]
        resp = {"devices": [{"deviceName": "a"}], "failedDevices": ["b"]}
        self.assertEqual(onboard.failures(resp, sent, "deviceName"), sent[1:])


class StandInClient(object):
    """Just what onboard.check and the IP matching read: the device list, and one device."""
    def __init__(self, devices):
        self.devices_ = devices

    def device_rows(self):
        return [{"id": d["id"], "deviceName": d["deviceName"], "sendingIps": d.get("sendingIps", [])}
                for d in self.devices_]

    def device(self, dev_id):
        return [d for d in self.devices_ if str(d["id"]) == str(dev_id)][0]


class ManualOnboardTest(unittest.TestCase):
    """Brian, Dec 7, 2026: students add the lab network's three devices by hand, then lab.py up adds the rest."""
    def check(self, devices):
        out = []
        ok = onboard.check(CFG, say=out.append, client=StandInClient(devices))
        return ok, "\n".join(out)

    def test_all_three_with_their_flow_ips(self):
        devs = [{"id": 1, "deviceName": "edge-rtr-01", "sendingIps": ["10.1.0.1"], "nms": {"ipAddress": "10.1.0.1"}},
                {"id": 2, "deviceName": "core_sw_01", "sendingIps": ["10.1.0.2"]},
                {"id": 3, "deviceName": "branch-gw", "sendingIps": ["10.2.0.1"]}]          # renamed: found by IP
        ok, said = self.check(devs)
        self.assertTrue(ok)
        self.assertIn("SNMP at 10.1.0.1", said)
        self.assertIn("(as branch-gw)", said)
        self.assertIn("All 3 are set up", said)

    def test_says_what_is_missing(self):
        devs = [{"id": 1, "deviceName": "edge-rtr-01", "sendingIps": []},
                {"id": 2, "deviceName": "core-sw-01", "sendingIps": ["10.9.9.9"]}]
        ok, said = self.check(devs)
        self.assertFalse(ok)
        self.assertIn("no flow IP yet. Set it to 10.1.0.1", said)
        self.assertIn("its flow IP is 10.9.9.9", said)
        self.assertIn("Discover 10.2.0.1 and add it", said)
        self.assertIn("0 of 3 set up", said)

    def test_without_portal_details(self):
        out = []
        self.assertFalse(onboard.check({}, say=out.append, client=StandInClient([])))
        self.assertIn("portal set", out[0])

    def test_up_skips_a_device_added_by_hand_under_another_name(self):
        rows = [{"id": 7, "deviceName": "branch-gw", "sendingIps": ["10.2.0.1"]}]
        self.assertEqual(onboard.by_ip(rows), {"10.2.0.1": "branch-gw"})
        known = onboard._known(rows)
        self.assertEqual(known["branch-rtr-01"], "7")
        self.assertNotIn("edge-rtr-01", known)


if __name__ == "__main__":
    unittest.main()
