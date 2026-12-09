"""Patch 7 amendment tests: temporary read-only viewer accounts.

Design note: "Multiple users can be provisioned.
But those users that are provisioned are read only" — provisioning
lives in Config -> Security beside change-password.

Covers: provision/list/disable/delete/reset in Auth; per-user
lockout; session revocation on disable/delete/reset; legacy
(username-less) sessions still resolve to the admin; over HTTP —
viewer login, viewer GETs pass (Dashboard, Queue, Logs, Needs
Attention view, Compliance reports, Config view without secrets
or the Ombi token), every mutating POST returns 403 for a viewer
session, the admin is unaffected, and passwords never reach the
app-actions log or app_state in plain text.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import http.client
import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from convertarr_app.auth import AppState, Auth  # noqa: E402
from convertarr_app.config_store import DEFAULTS, SETTING_NAMES  # noqa: E402
from convertarr_app.server import ConvertarrApp, serve  # noqa: E402
from convertarr_app.supervisor import EncoderSupervisor  # noqa: E402

ADMIN_PW = "correct horse"
VIEWER_PW = "viewer secret pw"


class AuthUsersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = AppState(Path(self.tmp.name) / "app_state.json")
        self.auth = Auth(self.state)
        self.auth.create_admin("Admin", ADMIN_PW)

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_and_verify_roles(self):
        ok, _ = self.auth.create_user("Sister", VIEWER_PW)
        self.assertTrue(ok)
        found = self.auth.verify_user("Sister", VIEWER_PW, "sister|127.0.0.1")
        self.assertEqual(found, {"username": "Sister", "role": "readonly"})
        found = self.auth.verify_user("admin", ADMIN_PW, "admin|127.0.0.1")
        self.assertEqual(found, {"username": "Admin", "role": "admin"})
        self.assertIsNone(self.auth.verify_user("Sister", "nope-nope", "sister|127.0.0.1"))
        self.assertTrue(self.auth.verify("Admin", ADMIN_PW, "admin|127.0.0.1"))

    def test_create_validation(self):
        self.assertFalse(self.auth.create_user("Admin", VIEWER_PW)[0])       # admin collision
        self.assertFalse(self.auth.create_user("admin", VIEWER_PW)[0])       # case-insensitive
        self.assertFalse(self.auth.create_user("has space", VIEWER_PW)[0])
        self.assertFalse(self.auth.create_user("", VIEWER_PW)[0])
        self.assertFalse(self.auth.create_user("Shorty", "short")[0])
        self.assertTrue(self.auth.create_user("Sister", VIEWER_PW)[0])
        self.assertFalse(self.auth.create_user("SISTER", VIEWER_PW)[0])     # duplicate

    def test_list_users_hides_secrets(self):
        self.auth.create_user("Sister", VIEWER_PW)
        listed = self.auth.list_users()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["username"], "Sister")
        self.assertTrue(listed[0]["enabled"])
        blob = json.dumps(listed)
        self.assertNotIn("password_hash", blob)
        self.assertNotIn("salt", blob)
        self.assertNotIn(VIEWER_PW, blob)
        raw = Path(self.tmp.name, "app_state.json").read_text(encoding="utf-8")
        self.assertNotIn(VIEWER_PW, raw)
        self.assertNotIn(ADMIN_PW, raw)

    def test_disable_delete_reset_revoke_sessions(self):
        self.auth.create_user("Sister", VIEWER_PW)
        token = self.auth.create_session(False, username="Sister", role="readonly")
        self.assertEqual(self.auth.session_user(token)["role"], "readonly")
        ok, _ = self.auth.set_user_enabled("Sister", False)
        self.assertTrue(ok)
        self.assertIsNone(self.auth.session_user(token))
        self.assertIsNone(self.auth.verify_user("Sister", VIEWER_PW, "sister|127.0.0.1"))
        self.auth.set_user_enabled("Sister", True)
        token = self.auth.create_session(False, username="Sister", role="readonly")
        ok, _ = self.auth.reset_user_password("Sister", "brand new pw")
        self.assertTrue(ok)
        self.assertIsNone(self.auth.session_user(token))
        self.assertIsNone(self.auth.verify_user("Sister", VIEWER_PW, "sister|127.0.0.1"))
        self.assertIsNotNone(self.auth.verify_user("Sister", "brand new pw", "sister|127.0.0.1"))
        token = self.auth.create_session(False, username="Sister", role="readonly")
        ok, _ = self.auth.delete_user("Sister")
        self.assertTrue(ok)
        self.assertIsNone(self.auth.session_user(token))
        self.assertEqual(self.auth.list_users(), [])

    def test_lockout_is_per_user(self):
        self.auth.create_user("Sister", VIEWER_PW)
        for _ in range(5):
            self.assertIsNone(self.auth.verify_user("Sister", "wrong-pw", "sister|127.0.0.1"))
        # Viewer locked even with the right password...
        self.assertIsNone(self.auth.verify_user("Sister", VIEWER_PW, "sister|127.0.0.1"))
        self.assertGreater(self.auth.lockout_remaining("sister|127.0.0.1"), 0)
        # ...but the admin, same IP, signs in fine.
        self.assertIsNotNone(self.auth.verify_user("Admin", ADMIN_PW, "admin|127.0.0.1"))

    def test_legacy_session_resolves_to_admin(self):
        # Sessions minted before viewer accounts carry no username.
        token = self.auth.create_session(False, username="", role="admin")
        sessions = dict(self.state.get("sessions"))
        only = next(iter(sessions.values()))
        only.pop("username", None)
        only.pop("role", None)
        self.state.set("sessions", sessions)
        self.assertEqual(self.auth.session_user(token),
                         {"username": "Admin", "role": "admin"})
        self.assertTrue(self.auth.session_valid(token))


MUTATING_POSTS = [
    "/encoder/pause", "/encoder/resume", "/encoder/start",
    "/encoder/restart", "/encoder/diagnostic",
    "/config/power/confirm", "/config/power/execute",
    "/attention/retag", "/attention/retag-all",
    "/attention/flagged-convert",
    "/attention/belowgate-close", "/attention/belowgate-close-all",
    "/attention/belowgate-preview", "/attention/belowgate-ignore",
    "/attention/compliance-ignore", "/attention/compliance-fix",
    "/attention/apply-selected", "/attention/apply-selected-execute",
    "/setup/run-checks", "/setup/create-demo-login",
    "/config/ombi", "/compliance/run",
    "/config/save", "/config/appearance", "/config/password",
    "/config/users/create", "/config/users/toggle",
    "/config/users/reset", "/config/users/delete",
]


class ViewerHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.install = Path(cls.tmp.name) / "EncodeAutomation"
        cls.install.mkdir(parents=True)
        cls.media = cls.install / "media"
        cls.media.mkdir()
        cls.pending_file = cls.media / "Show - S01E01.mkv"
        cls.pending_file.write_bytes(b"fake-mkv")
        settings = {k: DEFAULTS[k] for k in SETTING_NAMES}
        settings.update({
            "WatchFolders": [str(cls.media)],
            "SonarrUrl": "http://127.0.0.1:9",
            "RadarrUrl": "http://127.0.0.1:9",
            "EmbyUrl": "http://127.0.0.1:9",
        })
        (cls.install / "config.json").write_text(json.dumps(
            {"ConfigVersion": 1, "Settings": settings, "Secrets": {}}, indent=2), encoding="utf-8")
        (cls.install / "state.json").write_text(json.dumps(
            {"Processed": [], "Retries": [], "Flagged": [],
             "CompliantSkips": [], "Placements": [],
             "RetagDecisions": [], "RetagAlerts": []}), encoding="utf-8")
        (cls.install / "pending-retag.json").write_text(json.dumps(
            [{"Path": str(cls.pending_file), "Key": "kp1",
              "AddedAt": "2026-12-07T09:00:00"}]), encoding="utf-8")
        (cls.install / "retag-decisions.json").write_text("[]", encoding="utf-8")
        (cls.install / "encode-automation.log").write_text(
            "[2026-12-07 10:00:00] [INFO] Convertarr version: 10.4.0\n", encoding="utf-8")
        (cls.install / "handbrake-last-run.log").write_text("Encoding: 10 %\n", encoding="utf-8")
        supervisor = EncoderSupervisor(
            cls.install, command_override=[sys.executable, "-c",
                                           "import time; time.sleep(60)"])
        cls.app = ConvertarrApp(cls.install, supervisor=supervisor)
        cls.httpd = serve(cls.app, host="127.0.0.1", port=0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.admin_cookie = None
        cls.viewer_cookie = None

    @classmethod
    def tearDownClass(cls):
        cls.app.supervisor.stop()
        cls.httpd.shutdown()
        cls.tmp.cleanup()

    # -- http helpers ---------------------------------------------------
    def req(self, method, path, form=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        headers = {}
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if cookie:
            headers["Cookie"] = cookie
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        set_cookie = resp.getheader("Set-Cookie") or ""
        location = resp.getheader("Location")
        conn.close()
        return resp.status, data, set_cookie, location

    def csrf_for(self, cookie):
        status, body, _, _ = self.req("GET", "/attention", cookie=cookie)
        m = re.search(r'name="csrf" value="([0-9a-f]+)"', body)
        return m.group(1) if m else ""

    def login(self, username, password):
        status, body, set_cookie, loc = self.req(
            "POST", "/login", {"username": username, "password": password})
        cookie = set_cookie.split(";")[0] if "convertarr_session=" in set_cookie else None
        return status, body, cookie, loc

    # -- tests (ordered) --------------------------------------------------
    def test_01_admin_provisions_viewer_in_security(self):
        status, _, set_cookie, _ = self.req(
            "POST", "/setup",
            {"username": "Admin", "password": ADMIN_PW, "confirm": ADMIN_PW})
        self.assertEqual(status, 303)
        type(self).admin_cookie = set_cookie.split(";")[0]
        csrf = self.csrf_for(self.admin_cookie)
        # Enable Ombi so the token exists; viewers must never see it.
        self.req("POST", "/config/ombi", {"csrf": csrf, "op": "enable"},
                 cookie=self.admin_cookie)
        self.assertTrue(self.app.ombi.token)
        status, _, _, loc = self.req(
            "POST", "/config/users/create",
            {"csrf": csrf, "username": "Sister", "password": VIEWER_PW,
             "confirm_password": VIEWER_PW}, cookie=self.admin_cookie)
        self.assertEqual(status, 303)
        self.assertIn("section=Security", loc)
        status, body, _, _ = self.req("GET", "/config?section=Security",
                                      cookie=self.admin_cookie)
        self.assertEqual(status, 200)
        self.assertIn("Demo Mode", body)
        self.assertIn("Temporary feature: Demo Mode provisions read-only viewer accounts", body)
        self.assertIn("Sister", body)
        self.assertIn("Create Demo Mode viewer", body)
        # Passwords never logged.
        log_text = "\n".join(self.app.actions.action_log_lines(100))
        self.assertIn("Demo Mode viewer account created: Sister", log_text)
        self.assertNotIn(VIEWER_PW, log_text)

    def test_02_viewer_login_and_gets(self):
        status, _, cookie, _ = self.login("Sister", VIEWER_PW)
        self.assertEqual(status, 303)
        self.assertTrue(cookie)
        type(self).viewer_cookie = cookie
        for path in ("/", "/attention", "/queue", "/logs", "/audit",
                     "/config", "/config?section=Compliance",
                     "/config?section=Connections", "/api/status",
                     "/api/attention"):
            status, body, _, _ = self.req("GET", path, cookie=cookie)
            self.assertEqual(status, 200, path)
        status, body, _, _ = self.req("GET", "/", cookie=cookie)
        self.assertIn("Demo Mode — view only", body)
        self.assertIn("Sister", body)
        self.assertNotIn('action="/encoder/pause"', body)
        self.assertNotIn('action="/encoder/start"', body)
        self.assertNotIn("Tag and convert", body)
        status, body, _, _ = self.req("GET", "/attention", cookie=cookie)
        self.assertIn("Show - S01E01.mkv", body)
        self.assertNotIn("Tag and convert", body)
        self.assertNotIn("Tag all as English", body)
        self.assertNotIn("attn-check", body)
        self.assertIn("Demo Mode — view only", body)
        status, body, _, _ = self.req("GET", "/api/status", cookie=cookie)
        self.assertEqual(json.loads(body)["user"]["role"], "readonly")
        # Config view: inputs disabled, no secrets, no Ombi token.
        status, body, _, _ = self.req("GET", "/config?section=Connections",
                                      cookie=cookie)
        self.assertIn("<fieldset disabled>", body)
        self.assertNotIn('name="secret_SonarrApiKey"', body)
        self.assertNotIn(self.app.ombi.token, body)
        self.assertNotIn("Regenerate token", body)
        status, body, _, _ = self.req("GET", "/config?section=Compliance",
                                      cookie=cookie)
        self.assertNotIn('action="/compliance/run"', body)
        # Admin-only sections and First-Run are closed to viewers.
        for path in ("/config?section=Security",
                     "/config?section=Restart%2FShutdown"):
            status, body, _, _ = self.req("GET", path, cookie=cookie)
            self.assertEqual(status, 200, path)
            self.assertIn("admin-only", body)
            self.assertNotIn("Create Demo Mode viewer", body)
        status, body, _, _ = self.req("GET", "/setup", cookie=cookie)
        self.assertEqual(status, 403)
        self.assertIn("Demo Mode — view only", body)

    def test_03_every_mutating_post_is_403_for_viewer(self):
        csrf = self.csrf_for(self.viewer_cookie)
        self.assertTrue(csrf)
        for path in MUTATING_POSTS:
            status, body, _, _ = self.req(
                "POST", path,
                {"csrf": csrf, "path": str(self.pending_file), "answer": "Y",
                 "check": "format-census", "op": "regenerate",
                 "action": "restart-encoder", "confirm": "yes",
                 "section": "General", "username": "Mallory",
                 "password": "mallory pw 1", "confirm_password": "mallory pw 1",
                 "new_password": "mallory pw 1", "finding": "x",
                 "selected": "retag:" + str(self.pending_file)},
                cookie=self.viewer_cookie)
            self.assertEqual(status, 403, path)
            self.assertIn("Demo Mode — view only", body, path)
        # Nothing moved: no decision written, no user created.
        decisions = json.loads((self.install / "retag-decisions.json").read_text(encoding="utf-8"))
        self.assertEqual(decisions, [])
        self.assertEqual([u["username"] for u in self.app.auth.list_users()],
                         ["Sister"])
        # Logout is the one POST a viewer may make.
        status, _, _, loc = self.req("POST", "/logout", {"csrf": csrf},
                                     cookie=self.viewer_cookie)
        self.assertEqual(status, 303)
        self.assertEqual(loc, "/login")
        status, _, cookie, _ = self.login("Sister", VIEWER_PW)
        self.assertEqual(status, 303)
        type(self).viewer_cookie = cookie

    def test_04_admin_unaffected(self):
        csrf = self.csrf_for(self.admin_cookie)
        status, _, _, _ = self.req(
            "POST", "/attention/retag",
            {"csrf": csrf, "path": str(self.pending_file), "answer": "Q"},
            cookie=self.admin_cookie)
        self.assertEqual(status, 303)
        status, body, _, _ = self.req("GET", "/attention",
                                      cookie=self.admin_cookie)
        self.assertIn("Tag and convert", body)
        status, _, _, _ = self.req("POST", "/encoder/pause", {"csrf": csrf},
                                   cookie=self.admin_cookie)
        self.assertEqual(status, 303)

    def test_05_disable_and_delete_revoke_viewer_session(self):
        csrf = self.csrf_for(self.admin_cookie)
        status, _, _, _ = self.req(
            "POST", "/config/users/toggle",
            {"csrf": csrf, "username": "Sister", "op": "disable"},
            cookie=self.admin_cookie)
        self.assertEqual(status, 303)
        status, _, _, loc = self.req("GET", "/", cookie=self.viewer_cookie)
        self.assertEqual(status, 303)
        self.assertEqual(loc, "/login")
        status, _, _, _ = self.login("Sister", VIEWER_PW)
        self.assertEqual(status, 401)
        self.req("POST", "/config/users/toggle",
                 {"csrf": csrf, "username": "Sister", "op": "enable"},
                 cookie=self.admin_cookie)
        status, _, cookie, _ = self.login("Sister", VIEWER_PW)
        self.assertEqual(status, 303)
        # Reset: old password dies, session revoked, new password works.
        self.req("POST", "/config/users/reset",
                 {"csrf": csrf, "username": "Sister",
                  "new_password": "replacement pw",
                  "confirm_password": "replacement pw"},
                 cookie=self.admin_cookie)
        status, _, _, loc = self.req("GET", "/", cookie=cookie)
        self.assertEqual(loc, "/login")
        status, _, _, _ = self.login("Sister", VIEWER_PW)
        self.assertEqual(status, 401)
        status, _, cookie, _ = self.login("Sister", "replacement pw")
        self.assertEqual(status, 303)
        # Delete: session revoked, login gone.
        self.req("POST", "/config/users/delete",
                 {"csrf": csrf, "username": "Sister"}, cookie=self.admin_cookie)
        status, _, _, loc = self.req("GET", "/", cookie=cookie)
        self.assertEqual(loc, "/login")
        status, _, _, _ = self.login("Sister", "replacement pw")
        self.assertEqual(status, 401)

    def test_06_lockout_per_user_over_http(self):
        csrf = self.csrf_for(self.admin_cookie)
        self.req("POST", "/config/users/create",
                 {"csrf": csrf, "username": "Viewer2", "password": VIEWER_PW,
                  "confirm_password": VIEWER_PW}, cookie=self.admin_cookie)
        for _ in range(5):
            self.login("Viewer2", "wrong-pw")
        status, _, _, _ = self.login("Viewer2", VIEWER_PW)
        self.assertEqual(status, 429)
        status, _, cookie, _ = self.login("Admin", ADMIN_PW)
        self.assertEqual(status, 303)
        self.assertTrue(cookie)

    def test_07_live_data_stays_fresh_for_readonly(self):
        # Design note: Demo Mode has to be LIVE — the
        # polling endpoints a read-only session depends on must
        # return fresh data, never a frozen snapshot.
        csrf = self.csrf_for(self.admin_cookie)
        self.req("POST", "/config/users/create",
                 {"csrf": csrf, "username": "LiveViewer",
                  "password": VIEWER_PW, "confirm_password": VIEWER_PW},
                 cookie=self.admin_cookie)
        status, _, cookie, _ = self.login("LiveViewer", VIEWER_PW)
        self.assertEqual(status, 303)
        status, body, _, _ = self.req("GET", "/api/status", cookie=cookie)
        self.assertEqual(status, 200)
        before = json.loads(body)
        self.assertEqual(before["counts"]["needs_attention"], 1)
        self.assertEqual(before["up_next"], [])
        # The encoder queues a file and a new language prompt lands.
        queued = self.media / "Live Join - S01E02.mkv"
        queued.write_bytes(b"fake-mkv-2")
        from datetime import datetime, timezone
        snap = {"UpdatedAt": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"),
                "BatchStartedAt": "2026-12-07T22:00:00Z",
                "Entries": [{"Path": str(queued), "Name": queued.name,
                             "SizeBytes": 10, "Tier": "", "Decided": False,
                             "Status": "Queued"}]}
        (self.install / "queue.json").write_text(json.dumps(snap), encoding="utf-8")
        pending = json.loads((self.install / "pending-retag.json").read_text(encoding="utf-8"))
        second = self.media / "Second Prompt - S01E03.mkv"
        second.write_bytes(b"fake-mkv-3")
        pending.append({"Path": str(second), "Key": "kp2",
                        "AddedAt": "2026-12-07T22:05:00"})
        (self.install / "pending-retag.json").write_text(json.dumps(pending), encoding="utf-8")
        # Next poll: Up Next and the Needs Attention count moved.
        status, body, _, _ = self.req("GET", "/api/status", cookie=cookie)
        after = json.loads(body)
        self.assertEqual(after["counts"]["needs_attention"], 2)
        self.assertEqual([u["name"] for u in after["up_next"]],
                         ["Live Join - S01E02.mkv"])
        status, body, _, _ = self.req("GET", "/api/attention", cookie=cookie)
        self.assertEqual(len(json.loads(body)["pending"]), 2)
        # Logs tail: a line appended after page load shows on the
        # next /api/logs poll.
        with open(self.install / "encode-automation.log", "a",
                  encoding="utf-8") as fh:
            fh.write("[2026-12-07 22:11:00] [INFO] Live tail line\n")
        status, body, _, _ = self.req("GET", "/api/logs", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn("Live tail line", json.loads(body)["encoder"][-1])
        # The Logs page carries the live panes the poller updates.
        status, body, _, _ = self.req("GET", "/logs", cookie=cookie)
        self.assertIn('id="log-encoder"', body)
        self.assertIn('id="log-actions"', body)
        self.assertIn('id="log-handbrake"', body)


class AuthRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = AppState(Path(self.tmp.name) / "app_state.json")
        self.auth = Auth(self.state)
        self.auth.create_admin("Admin", ADMIN_PW)
        self.auth.create_user("Sister", VIEWER_PW)

    def tearDown(self):
        self.tmp.cleanup()

    def test_recovery_code_single_use(self):
        code = self.auth.generate_recovery_code()
        self.assertRegex(code, r"^[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$")
        # Wrong username (even a real viewer) and wrong code fail alike.
        self.assertFalse(self.auth.redeem_recovery_code("Sister", code, "new admin pw"))
        self.assertFalse(self.auth.redeem_recovery_code("Admin", "AAAA-AAAA-AAAA", "new admin pw"))
        self.assertTrue(self.auth.redeem_recovery_code("admin", code.lower(), "new admin pw"))
        # Single use: the same code never works twice.
        self.assertFalse(self.auth.redeem_recovery_code("Admin", code, "another pw 1"))
        self.assertIsNotNone(self.auth.verify_user("Admin", "new admin pw", "admin|127.0.0.1"))
        self.assertIsNone(self.auth.verify_user("Admin", ADMIN_PW, "admin|127.0.0.1"))

    def test_recovery_code_expiry_and_burn(self):
        code = self.auth.generate_recovery_code()
        recovery = dict(self.state.get("admin_recovery"))
        recovery["expires_at"] = 1  # long past
        self.state.set("admin_recovery", recovery)
        self.assertFalse(self.auth.redeem_recovery_code("Admin", code, "new admin pw"))
        code = self.auth.generate_recovery_code()
        for _ in range(5):
            self.assertFalse(self.auth.redeem_recovery_code("Admin", "ZZZZ-ZZZZ-ZZZZ", "new admin pw"))
        # Five wrong codes burn it: even the right code now fails.
        self.assertFalse(self.auth.redeem_recovery_code("Admin", code, "new admin pw"))

    def test_reset_token_single_use_and_expiry(self):
        token = self.auth.create_reset_token()
        self.assertTrue(self.auth.reset_token_valid(token))
        self.assertTrue(self.auth.redeem_reset_token(token, "emailed new pw"))
        self.assertFalse(self.auth.redeem_reset_token(token, "emailed new pw"))
        token = self.auth.create_reset_token()
        tokens = dict(self.state.get("admin_reset_tokens"))
        for entry in tokens.values():
            entry["expires_at"] = 1
        self.state.set("admin_reset_tokens", tokens)
        self.assertFalse(self.auth.reset_token_valid(token))
        self.assertFalse(self.auth.redeem_reset_token(token, "emailed new pw"))

    def test_reset_email_rate_limit(self):
        for _ in range(3):
            self.assertTrue(self.auth.note_reset_email_request("10.0.0.1"))
        self.assertFalse(self.auth.note_reset_email_request("10.0.0.1"))
        self.assertTrue(self.auth.note_reset_email_request("10.0.0.2"))


class SetupAndForgotHttpTest(ViewerHttpTest):
    """Runs after ViewerHttpTest's ordered tests (shared class state
    is rebuilt per class, so this class gets a fresh install)."""

    def test_10_setup_create_login_makes_only_demo_mode(self):
        # Inherited tests already created the admin; sign in (or
        # create it if this class ran standalone).
        status, _, cookie, _ = self.login("Admin", ADMIN_PW)
        if status != 303:
            status, _, set_cookie, _ = self.req(
                "POST", "/setup",
                {"username": "Admin", "password": ADMIN_PW, "confirm": ADMIN_PW})
            self.assertEqual(status, 303)
            cookie = set_cookie.split(";")[0]
        type(self).admin_cookie = cookie
        status, body, _, _ = self.req("GET", "/setup", cookie=self.admin_cookie)
        self.assertEqual(status, 200)
        self.assertIn("Demo Mode (optional)", body)
        self.assertIn("Create login", body)
        self.assertIn("Skip this step", body)
        self.assertIn("can never become an admin", body)
        csrf = self.csrf_for(self.admin_cookie)
        status, _, _, loc = self.req(
            "POST", "/setup/create-demo-login",
            {"csrf": csrf, "username": "Viewer", "password": VIEWER_PW,
             "confirm_password": VIEWER_PW}, cookie=self.admin_cookie)
        self.assertEqual(status, 303)
        self.assertEqual(loc, "/setup")
        found = self.app.auth.verify_user("Viewer", VIEWER_PW, "viewer|127.0.0.1")
        self.assertEqual(found["role"], "readonly")
        # Setup completion untouched by provisioning.
        self.assertFalse(self.app.app_state.get("setup_completed"))
        status, body, _, _ = self.req("GET", "/setup", cookie=self.admin_cookie)
        self.assertIn("Viewer", body)
        # The create-admin path is closed once an admin exists:
        # posting /setup cannot mint or replace an admin.
        status, _, _, _ = self.req(
            "POST", "/setup",
            {"username": "Mallory", "password": "mallory pw 1",
             "confirm": "mallory pw 1"}, cookie=self.admin_cookie)
        self.assertNotEqual(status, 303)
        self.assertIsNone(self.app.auth.verify_user("Mallory", "mallory pw 1", "m|127.0.0.1"))
        self.assertIsNotNone(self.app.auth.verify_user("Admin", ADMIN_PW, "admin|127.0.0.1"))
        # A Demo Mode session cannot use the create-login path either.
        status, _, cookie, _ = self.login("Viewer", VIEWER_PW)
        self.assertEqual(status, 303)
        type(self).viewer_cookie = cookie
        vcsrf = self.csrf_for(cookie)
        status, body, _, _ = self.req(
            "POST", "/setup/create-demo-login",
            {"csrf": vcsrf, "username": "Mallory", "password": "mallory pw 1",
             "confirm_password": "mallory pw 1"}, cookie=cookie)
        self.assertEqual(status, 403)
        self.assertIn("Demo Mode — view only", body)

    def test_11_forgot_page_and_recovery_code_flow(self):
        status, body, _, _ = self.req("GET", "/login")
        self.assertIn("Forgot your password?", body)
        status, body, _, _ = self.req("GET", "/forgot")
        self.assertEqual(status, 200)
        self.assertIn("Demo Mode viewers:", body)
        self.assertIn("Config → Security", body)
        self.assertIn("Reset admin password", body)
        # Tray-side generation (same helper the tray menu calls).
        from convertarr_app.app import generate_admin_recovery_code
        code = generate_admin_recovery_code(self.app)
        log_text = "\n".join(self.app.actions.action_log_lines(100))
        self.assertIn("Admin recovery code generated from the tray menu", log_text)
        self.assertNotIn(code, log_text)
        # Wrong code: generic failure, password unchanged.
        status, body, _, _ = self.req(
            "POST", "/forgot/redeem",
            {"username": "Admin", "code": "AAAA-AAAA-AAAA",
             "new_password": "recovered pw 1", "confirm_password": "recovered pw 1"})
        self.assertEqual(status, 401)
        self.assertIn("Check the username and recovery code", body)
        # Right code: password resets, old sessions die.
        status, body, _, _ = self.req(
            "POST", "/forgot/redeem",
            {"username": "Admin", "code": code,
             "new_password": "recovered pw 1", "confirm_password": "recovered pw 1"})
        self.assertEqual(status, 200)
        self.assertIn("Password reset", body)
        status, _, _, loc = self.req("GET", "/", cookie=self.admin_cookie)
        self.assertEqual(loc, "/login")
        status, _, _, _ = self.login("Admin", ADMIN_PW)
        self.assertEqual(status, 401)
        status, _, cookie, _ = self.login("Admin", "recovered pw 1")
        self.assertEqual(status, 303)
        type(self).admin_cookie = cookie
        # Code reuse fails.
        status, _, _, _ = self.req(
            "POST", "/forgot/redeem",
            {"username": "Admin", "code": code,
             "new_password": "recovered pw 2", "confirm_password": "recovered pw 2"})
        self.assertEqual(status, 401)

    def test_12_recovery_rate_limit_does_not_lock_login(self):
        from convertarr_app.app import generate_admin_recovery_code
        generate_admin_recovery_code(self.app)
        for _ in range(5):
            self.req("POST", "/forgot/redeem",
                     {"username": "Admin", "code": "BBBB-BBBB-BBBB",
                      "new_password": "recovered pw 9",
                      "confirm_password": "recovered pw 9"})
        status, _, _, _ = self.req(
            "POST", "/forgot/redeem",
            {"username": "Admin", "code": "BBBB-BBBB-BBBB",
             "new_password": "recovered pw 9", "confirm_password": "recovered pw 9"})
        self.assertEqual(status, 429)
        # Login lockout is a separate throttle: admin still signs in.
        status, _, cookie, _ = self.login("Admin", "recovered pw 1")
        self.assertEqual(status, 303)
        type(self).admin_cookie = cookie

    def test_13_email_reset_only_when_smtp_configured_no_enumeration(self):
        sent = []
        self.app._smtp_send = lambda message: sent.append(message)
        # Unconfigure SMTP: no email, generic answer.
        self.app.config.save({"SmtpServer": "", "EmailTo": ""})
        self.assertFalse(self.app.smtp_configured())
        status, body_admin, _, _ = self.req(
            "POST", "/forgot/request", {"username": "Admin"})
        self.assertEqual(status, 200)
        self.assertEqual(sent, [])
        # Configure SMTP: admin gets a link; viewer/unknown get
        # the byte-identical generic page and no email.
        self.app.config.save({"SmtpServer": "smtp.example.com",
                              "EmailTo": "admin@example.com",
                              "EmailFrom": "convertarr@example.com"})
        self.assertTrue(self.app.smtp_configured())
        status, body_admin, _, _ = self.req(
            "POST", "/forgot/request", {"username": "Admin"})
        self.assertEqual(status, 200)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["To"], "admin@example.com")
        link = re.search(r"/forgot/reset\?token=(\S+)", sent[0].get_content())
        self.assertTrue(link)
        token = link.group(1)
        for username in ("Viewer", "NoSuchUser"):
            status, body, _, _ = self.req(
                "POST", "/forgot/request", {"username": username})
            self.assertEqual(status, 200)
            self.assertEqual(body, body_admin)  # no enumeration
        self.assertEqual(len(sent), 1)
        # Redeem the emailed link once.
        status, body, _, _ = self.req("GET", f"/forgot/reset?token={token}")
        self.assertEqual(status, 200)
        self.assertIn("Set a new admin password", body)
        status, body, _, _ = self.req(
            "POST", "/forgot/reset",
            {"token": token, "new_password": "emailed pw 1",
             "confirm_password": "emailed pw 1"})
        self.assertEqual(status, 200)
        self.assertIn("Password reset", body)
        status, _, cookie, _ = self.login("Admin", "emailed pw 1")
        self.assertEqual(status, 303)
        type(self).admin_cookie = cookie
        status, _, _, _ = self.req(
            "POST", "/forgot/reset",
            {"token": token, "new_password": "emailed pw 2",
             "confirm_password": "emailed pw 2"})
        self.assertEqual(status, 400)
        status, _, _, _ = self.req("GET", "/forgot/reset?token=bogus")
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
