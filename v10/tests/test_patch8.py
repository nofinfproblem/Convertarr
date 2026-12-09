"""Patch 8 tests (Convertarr 10.5.0).

Covers: Now Encoding freshness regression (Dec 8 live defect:
card read Idle at 90-99% and through decode after pause/resume),
fluid layout CSS, invite-code Demo account creation, encode-always
trust classification (census) and the below-gate .convertarr.mp4
close rename.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import os
import sys
import tempfile
import re
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from convertarr_app import templates  # noqa: E402
from convertarr_app.actions import Actions  # noqa: E402
from convertarr_app.auth import AppState, Auth  # noqa: E402
from convertarr_app.compliance import ComplianceRunner  # noqa: E402
from convertarr_app.server import ConvertarrApp, serve  # noqa: E402
from convertarr_app.supervisor import EncoderSupervisor  # noqa: E402
from convertarr_app.config_store import ConfigStore, DEFAULTS, SETTING_NAMES  # noqa: E402
from convertarr_app.state_reader import StateReader  # noqa: E402

V10 = Path(__file__).resolve().parent.parent
STATIC = V10 / "convertarr_app" / "static"


class Patch8Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.install = Path(self.tmp.name) / "EncodeAutomation"
        self.install.mkdir(parents=True)
        self.media = self.install / "media"
        self.media.mkdir(parents=True)
        cfg = {
            "Settings": {
                "WatchFolders": [str(self.media)],
                "StateFile": str(self.install / "state.json"),
                "LogFile": str(self.install / "encode.log"),
                "HandBrakeLog": str(self.install / "handbrake.log"),
                "ModeMigration": "10.5.0",
            },
            "Secrets": {},
        }
        (self.install / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        (self.install / "state.json").write_text(json.dumps(
            {"Processed": [], "Placements": [], "Retries": []}), encoding="utf-8")
        self.config = ConfigStore(self.install)
        self.reader = StateReader(self.config)

    def tearDown(self):
        self.tmp.cleanup()

    def write_progress(self, state="Encoding", percent=96.1, age=0,
                       name="Recap (2027) - S01E01 - Episode 1.mkv"):
        now = datetime.now(timezone.utc).timestamp() - age
        payload = {
            "State": state,
            "Path": str(self.media / name),
            "Name": name,
            "Percent": percent,
            "Fps": 50.0,
            "EtaSeconds": 47,
            "StartedAt": datetime.fromtimestamp(
                now - 1200, timezone.utc).isoformat(),
            "UpdatedAt": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        }
        p = self.install / "encoding-progress.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        os.utime(p, (now, now))
        return p

    def write_logs(self, hb_age=5, placed=False):
        name = "Recap (2027) - S01E01 - Episode 1.mkv"
        lines = [
            "[2026-12-08 08:39:16] [INFO] HandBrake starting: -i "
            f'"{self.media / name}" -o "temp" --format av_mp4',
            "[2026-12-08 08:46:09] [INFO] Paused: encode suspended in place at 32.4%",
            "[2026-12-08 08:47:14] [INFO] Resumed: encode continuing at 32.4%",
        ]
        if placed:
            lines.append(
                f"[2026-12-08 09:03:16] [INFO] PLACED: {name} -> out.mp4")
        (self.install / "encode.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        hb = self.install / "handbrake.log"
        hb.write_text("Encoding: task 1 of 1, 96.13 % (50.55 fps, ETA 00h00m47s)\n", encoding="utf-8")
        t = time.time() - hb_age
        os.utime(hb, (t, t))


class NowEncodingFreshness(Patch8Base):
    def test_stale_progress_but_live_handbrake_stays_encoding(self):
        # Dec 8 defect: the encoder's in-poll join scan can starve
        # progress writes past the 15s window while HandBrake is
        # still encoding. Fresh HandBrake log + no PLACED after the
        # start means the encode is alive — never Idle.
        self.write_progress(age=60)
        self.write_logs(hb_age=5)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc, "live encode read as Idle (Dec 8 defect)")
        self.assertAlmostEqual(enc["progress"], 96.1, places=1)
        self.assertFalse(enc.get("paused"))

    def test_stale_progress_and_stale_handbrake_is_idle(self):
        self.write_progress(age=600)
        self.write_logs(hb_age=600)
        self.assertIsNone(self.reader.now_encoding())

    def test_placed_after_start_is_idle_even_with_fresh_hb(self):
        self.write_progress(age=60)
        self.write_logs(hb_age=5, placed=True)
        self.assertIsNone(self.reader.now_encoding())

    def test_decoding_state_is_active_not_idle(self):
        self.write_progress(state="Decoding", percent=100.0, age=2)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc)
        self.assertEqual(enc.get("phase"), "Building file")  # Patch 15
        self.assertTrue(enc.get("building"))
        self.assertFalse(enc.get("paused"))

    def test_paused_still_truthful(self):
        self.write_progress(state="Paused", percent=32.4, age=2)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc)
        self.assertTrue(enc.get("paused"))
        self.assertAlmostEqual(enc["progress"], 32.4, places=1)


def _generated_code(message: str) -> str:
    """Patch 14: the generated code rides in the set message."""
    import re
    m = re.search(r"The code is: ([A-Z2-9-]+)", message)
    assert m, message
    return m.group(1)


class InviteCodeDemoAccounts(Patch8Base):
    def make_auth(self):
        state = AppState(self.install / "app_state.json")
        auth = Auth(state)
        auth.create_admin("Admin", "admin-password-1")
        return auth

    def test_login_page_demo_link_replaces_paragraph(self):
        page = templates.login_page(demo_enabled=True)
        self.assertIn("Create a Demo account", page)
        self.assertNotIn("Login is always required", page)
        self.assertNotIn("No default password is shipped", page)

    def test_login_page_no_demo_link_when_disabled(self):
        page = templates.login_page(demo_enabled=False)
        self.assertNotIn("Create a Demo account", page)

    def test_invite_code_hashed_and_verifies(self):
        # Patch 14: codes are auto-generated; the generated
        # code rides in the set message, shown once.
        auth = self.make_auth()
        ok, message = auth.set_invite_code()
        self.assertTrue(ok)
        code = _generated_code(message)
        raw = (self.install / "app_state.json").read_text(encoding="utf-8")
        self.assertNotIn(code, raw)
        self.assertTrue(auth.verify_invite_code(code, "invite|1.2.3.4"))
        self.assertFalse(auth.verify_invite_code("wrong-code", "invite|1.2.3.4"))

    def test_wrong_invite_attempts_throttle(self):
        auth = self.make_auth()
        _ok, message = auth.set_invite_code()
        code = _generated_code(message)
        for _ in range(5):
            self.assertFalse(auth.verify_invite_code("nope-nope", "invite|9.9.9.9"))
        # Locked: even the right code is refused during lockout.
        self.assertFalse(auth.verify_invite_code(code, "invite|9.9.9.9"))
        self.assertGreater(auth.lockout_remaining("invite|9.9.9.9"), 0)

    def test_toggle_off_refuses_and_no_code_refuses(self):
        auth = self.make_auth()
        self.assertFalse(auth.verify_invite_code("anything", "invite|1.1.1.1"))
        _ok, message = auth.set_invite_code()
        code = _generated_code(message)
        auth.set_demo_creation_enabled(False)
        self.assertFalse(auth.demo_creation_enabled)
        self.assertFalse(auth.verify_invite_code(code, "invite|1.1.1.1"))

    def test_invite_created_account_is_readonly(self):
        auth = self.make_auth()
        _ok, message = auth.set_invite_code()
        code = _generated_code(message)
        self.assertTrue(auth.verify_invite_code(code, "invite|2.2.2.2"))
        ok, _ = auth.create_user("Guest", "guest-password")
        self.assertTrue(ok)
        user = auth.verify_user("Guest", "guest-password", "guest|2.2.2.2")
        self.assertEqual(user["role"], "readonly")

    def test_rotate_invalidates_old_code(self):
        # Patch 14: generating a new Shared code revokes the old.
        auth = self.make_auth()
        _ok, first_msg = auth.set_invite_code()
        _ok, second_msg = auth.set_invite_code()
        first, second = _generated_code(first_msg), _generated_code(second_msg)
        self.assertNotEqual(first, second)
        self.assertFalse(auth.verify_invite_code(first, "invite|3.3.3.3"))
        self.assertTrue(auth.verify_invite_code(second, "invite|3.3.3.3"))


def streams(video_codec="h264", audios=(("aac", 2, "eng"),), subs=()):
    out = [{"codec_type": "video", "codec_name": video_codec,
            "duration": "100.0", "start_time": "0.0",
            "width": 1920, "height": 1080}]
    for codec, ch, lang in audios:
        out.append({"codec_type": "audio", "codec_name": codec,
                    "channels": ch, "duration": "100.0",
                    "start_time": "0.0", "tags": {"language": lang}})
    for codec, lang in subs:
        out.append({"codec_type": "subtitle", "codec_name": codec,
                    "tags": {"language": lang}})
    return {"streams": out, "format": {"duration": "100.0"}}


class FakeAppState:
    def __init__(self):
        self._data = {}

    def get(self, key, default=None):
        return self._data.get(key, default)

    def set(self, key, value):
        self._data[key] = value


class EncodeAlwaysClassification(Patch8Base):
    def write_state(self, placements, processed):
        (self.install / "state.json").write_text(json.dumps(
            {"Processed": processed, "Placements": placements, "Retries": []}), encoding="utf-8")
        self.reader = StateReader(self.config)

    def test_foreign_compliant_mp4_is_a_finding(self):
        foreign = self.media / "Foreign Movie (2020).mp4"
        foreign.write_bytes(b"x" * 1000)
        runner = ComplianceRunner(self.config, FakeAppState(),
                                  reader=self.reader)
        problems = runner.video_findings_for(foreign, streams())
        self.assertTrue(any("not Convertarr-made" in p for p in problems))

    def test_trusted_output_is_compliant(self):
        ours = self.media / "Our Movie (2020).mp4"
        ours.write_bytes(b"x" * 1000)
        self.write_state(
            placements=[{"OriginalPath": str(self.media / "Our Movie (2020).mkv"),
                         "OutputPath": str(ours),
                         "OriginalKey": "x|2000|1", "OutputKey": "y|1000|1",
                         "PlacedAt": "2026-12-08T00:00:00",
                         "UnmonitorStatus": "Done"}],
            processed=[])
        runner = ComplianceRunner(self.config, FakeAppState(),
                                  reader=self.reader)
        self.assertEqual(runner.video_findings_for(ours, streams()), [])

    def test_census_splits_trusted_and_foreign(self):
        ours = self.media / "Ours.mp4"
        ours.write_bytes(b"x" * 10)
        foreign = self.media / "Foreign.mp4"
        foreign.write_bytes(b"x" * 10)
        self.write_state(
            placements=[{"OriginalPath": str(self.media / "Ours.mkv"),
                         "OutputPath": str(ours),
                         "OriginalKey": "x|20|1", "OutputKey": "y|10|1",
                         "PlacedAt": "2026-12-08T00:00:00",
                         "UnmonitorStatus": "Done"}],
            processed=[])
        runner = ComplianceRunner(self.config, FakeAppState(),
                                  reader=self.reader)
        result = runner._census_work()
        self.assertEqual(result["trusted_mp4"], 1)
        self.assertEqual(result["foreign_mp4_candidates"], 1)


class BelowGateMp4CloseRename(Patch8Base):
    def test_close_renames_convertarr_output_into_place(self):
        original = self.media / "Show - S01E01.mp4"
        output = self.media / "Show - S01E01.convertarr.mp4"
        original.write_bytes(b"o" * 2000)
        output.write_bytes(b"n" * 1500)
        state = {"Processed": [], "Retries": [], "Placements": [{
            "OriginalPath": str(original), "OutputPath": str(output),
            "OriginalKey": f"{original}|2000|1",
            "OutputKey": f"{output}|1500|1",
            "PlacedAt": "2026-12-08T00:00:00",
            "UnmonitorStatus": "BelowGate", "ReplaceStatus": "Pending",
            "ArrKind": "", "EpisodeIds": [], "MovieId": None,
            "SeriesId": None, "SourceQualityName": "WEBDL-720p"}]}
        (self.install / "state.json").write_text(json.dumps(state), encoding="utf-8")
        self.reader = StateReader(self.config)
        from convertarr_app.arr_client import ArrClient
        actions = Actions(self.config, self.reader,
                          ArrClient(self.config, self.install / "posters"),
                          FakeAppState())
        actions.verify_mp4 = lambda p: (True, "")
        actions.arr.emby_check = lambda pair: ("clear", "")
        result = actions.below_gate_close(str(original))
        self.assertTrue(result["ok"], result)
        self.assertTrue(original.exists(), "converted file took the original name")
        self.assertEqual(original.read_bytes(), b"n" * 1500)
        self.assertFalse(output.exists())


class DemoHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import http.client  # noqa: F401
        cls.tmp = tempfile.TemporaryDirectory()
        cls.install = Path(cls.tmp.name) / "EncodeAutomation"
        (cls.install / "v10").mkdir(parents=True)
        media = cls.install / "media"
        media.mkdir()
        settings = {k: DEFAULTS[k] for k in SETTING_NAMES}
        settings.update({"WatchFolders": [str(media)]})
        (cls.install / "config.json").write_text(json.dumps(
            {"ConfigVersion": 1, "Settings": settings, "Secrets": {}}, indent=2), encoding="utf-8")
        (cls.install / "state.json").write_text(json.dumps(
            {"Processed": [], "Retries": [], "Flagged": [],
             "CompliantSkips": [], "Placements": []}), encoding="utf-8")
        (cls.install / "pending-retag.json").write_text("[]", encoding="utf-8")
        (cls.install / "retag-decisions.json").write_text("[]", encoding="utf-8")
        (cls.install / "encode-automation.log").write_text(
            "[2026-12-08 09:00:00] [INFO] Convertarr version: 10.5.0\n", encoding="utf-8")
        supervisor = EncoderSupervisor(
            cls.install, command_override=[sys.executable, "-c",
                                           "import time; time.sleep(60)"])
        cls.app = ConvertarrApp(cls.install, supervisor=supervisor)
        cls.httpd = serve(cls.app, host="127.0.0.1", port=0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.app.supervisor.stop()
        cls.httpd.shutdown()
        cls.tmp.cleanup()

    def req(self, method, path, form=None, cookie=""):
        import http.client
        import urllib.parse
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
        _, body, _, _ = self.req("GET", "/config", cookie=cookie)
        m = re.search(r'name="csrf" value="([0-9a-f]+)"', body)
        return m.group(1) if m else ""

    def test_demo_flow_end_to_end(self):
        # Admin setup + invite code.
        status, _, set_cookie, _ = self.req(
            "POST", "/setup",
            {"username": "Admin", "password": "correct horse",
             "confirm": "correct horse"})
        self.assertEqual(status, 303)
        admin = set_cookie.split(";")[0]
        csrf = self.csrf_for(admin)
        # Patch 14: Convertarr generates the code from the
        # name label; it is shown once in the flash.
        status, body, _, loc = self.req(
            "POST", "/config/security/demo-invite-add",
            {"csrf": csrf, "label": "Guest"}, cookie=admin)
        self.assertEqual(status, 303)
        self.assertIn("section=Security", loc or "")
        self.assertTrue(self.app.auth.demo_invite_set)
        status, body, _, _ = self.req(
            "GET", "/config?section=Security", cookie=admin)
        import re as _re
        m = _re.search(r"The code is: ([A-Z2-9-]+)", body)
        self.assertIsNotNone(m, body[:2000])
        crew_code = m.group(1)

        # Sign-in screen: new link, old paragraph gone.
        status, body, _, _ = self.req("GET", "/login")
        self.assertEqual(status, 200)
        self.assertIn("Create a Demo account", body)
        self.assertNotIn("reachable from a public address", body)

        # Wrong code refuses; right code creates a read-only account.
        status, body, _, _ = self.req("GET", "/demo")
        self.assertEqual(status, 200)
        self.assertIn("invite code", body.lower())
        status, body, _, _ = self.req(
            "POST", "/demo/create",
            {"invite_code": "wrong-code", "username": "Guest",
             "password": "guest demo pw", "confirm_password": "guest demo pw"})
        self.assertEqual(status, 401)
        status, body, _, _ = self.req(
            "POST", "/demo/create",
            {"invite_code": crew_code, "username": "Guest",
             "password": "guest demo pw", "confirm_password": "guest demo pw"})
        self.assertEqual(status, 200)
        self.assertIn("Demo account created", body)

        # Demo session: reads pass, mutations 403.
        status, _, set_cookie, loc = self.req(
            "POST", "/login", {"username": "Guest", "password": "guest demo pw"})
        self.assertEqual(status, 303)
        demo = set_cookie.split(";")[0]
        status, body, _, _ = self.req("GET", "/", cookie=demo)
        self.assertEqual(status, 200)
        csrf_demo = self.csrf_for(demo)
        status, _, _, _ = self.req(
            "POST", "/config/security/demo-toggle",
            {"csrf": csrf_demo}, cookie=demo)
        self.assertEqual(status, 403, "viewer sessions cannot change security")

        # Toggle off: link gone, endpoint refuses.
        csrf = self.csrf_for(admin)
        status, body, _, _ = self.req(
            "POST", "/config/security/demo-toggle",
            {"csrf": csrf, "enabled": "0"}, cookie=admin)
        self.assertEqual(status, 303)
        self.assertFalse(self.app.auth.demo_creation_enabled)
        status, body, _, _ = self.req("GET", "/login")
        self.assertNotIn("Create a Demo account", body)
        status, _, _, loc = self.req("GET", "/demo")
        self.assertEqual(status, 303)
        self.assertEqual(loc, "/login")
        status, _, _, loc = self.req(
            "POST", "/demo/create",
            {"invite_code": crew_code, "username": "Viewer",
             "password": "gino demo pw", "confirm_password": "gino demo pw"})
        self.assertEqual(status, 303)
        self.assertEqual(loc, "/login")
        self.assertIsNone(self.app.auth.verify_user(
            "Viewer", "gino demo pw", "viewer|127.0.0.1"))


class FluidLayout(unittest.TestCase):
    def test_main_column_is_fluid_with_ultrawide_cap(self):
        css = (STATIC / "app.css").read_text(encoding="utf-8")
        self.assertNotIn("max-width:1180px", css)
        self.assertIn("max-width:1680px", css)
        self.assertIn("clamp(", css)


if __name__ == "__main__":
    unittest.main()
