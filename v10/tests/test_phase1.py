"""Phase 1 sandbox tests: real HTTP server + fixture install dir + stub *arr APIs."""
import http.client
import json
import shutil
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from convertarr_app.config_store import DEFAULTS, SECRET_NAMES, SETTING_NAMES, protect_secret
from convertarr_app.server import ConvertarrApp, serve
from convertarr_app.supervisor import EncoderSupervisor


def make_mp4(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=5",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-shortest",
                    "-c:v", "libx264", "-c:a", "aac", str(path)], check=True)


class StubArr:
    """Minimal Sonarr/Radarr stub recording calls."""

    def __init__(self):
        self.calls = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, obj, code=200, ctype="application/json"):
                body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.calls.append(("GET", self.path, None))
                if self.path.startswith("/Sessions"):
                    return self._reply([])  # Emby: nobody watching (Patch 6 gate)
                if self.path.startswith("/api/v3/system/status"):
                    return self._reply({"version": "5.0.0.3119"})
                if self.path.startswith("/api/v3/series/76"):
                    return self._reply({"id": 76, "title": "Popeye the Sailor",
                                        "images": [{"coverType": "poster", "url": "/MediaCover/76/poster.jpg"}]})
                if self.path.startswith("/api/v3/series"):
                    return self._reply([{"id": 76, "title": "Popeye the Sailor", "path": "M:\\TV_Shows\\Popeye"}])
                if self.path.startswith("/api/v3/movie"):
                    return self._reply([])
                if self.path.startswith("/api/v3/queue"):
                    return self._reply({"records": [{
                        "title": "Pawn Stars S2026E20", "seriesId": 99, "episodeId": 5,
                        "trackedDownloadState": "importBlocked",
                        "statusMessages": [{"messages": ["TheXEM needs manual input"]}],
                        "outputPath": "M:\\Downloads\\pawn.mkv"}]})
                if self.path.startswith("/MediaCover/"):
                    return self._reply(b"\xff\xd8\xff\xe0fakejpeg", ctype="image/jpeg")
                return self._reply({}, 404)

            def do_PUT(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.calls.append(("PUT", self.path, body))
                return self._reply({})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.calls.append(("POST", self.path, body))
                return self._reply({})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()


@unittest.skipUnless(shutil.which("ffmpeg") is not None, "ffmpeg required")
class Phase1Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.install = Path(cls.tmp.name) / "EncodeAutomation"
        cls.install.mkdir(parents=True)
        cls.stub = StubArr()
        cls.media = cls.install / "media"
        # media fixtures
        cls.pending_file = cls.media / "Fat Albert - S01E01 - Lying.avi"
        cls.pending_file.parent.mkdir(parents=True)
        cls.pending_file.write_bytes(b"fake-avi")
        cls.pending2 = cls.media / "Fat Albert - S01E02 - The Runt.avi"
        cls.pending2.write_bytes(b"fake-avi-2")
        cls.orig = cls.media / "Popeye - S1944E01.mkv"
        cls.orig.write_bytes(b"fake-mkv-original")
        cls.converted = cls.media / "Popeye - S1944E01.mp4"
        make_mp4(cls.converted)
        cls.bad_orig = cls.media / "Popeye - S1944E02.mkv"
        cls.bad_orig.write_bytes(b"fake-mkv-2")
        cls.bad_out = cls.media / "Popeye - S1944E02.mp4"  # intentionally missing
        cls.flagged_file = cls.media / "Prehistoric - S01E05.mkv"
        cls.flagged_file.write_bytes(b"dutch")

        settings = {k: DEFAULTS[k] for k in SETTING_NAMES}
        settings.update({
            "WatchFolders": [str(cls.media)],
            "SonarrUrl": f"http://127.0.0.1:{cls.stub.port}",
            "RadarrUrl": f"http://127.0.0.1:{cls.stub.port}",
            "EmbyUrl": f"http://127.0.0.1:{cls.stub.port}",
            "FFprobe": "ffprobe",
        })
        cfg = {"ConfigVersion": 1, "Settings": settings,
               "Secrets": {k: protect_secret("test-key") for k in SECRET_NAMES}}
        (cls.install / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        state = {
            "Processed": [{"Key": "k0", "Path": str(cls.converted), "OutputPath": str(cls.converted),
                           "ProcessedAt": "2026-12-07T09:00:00"}],
            "Retries": [],
            "Flagged": [{"Key": "kf", "Path": str(cls.flagged_file),
                         "Reason": "Dutch audio; no English audio and no English subtitles.",
                         "FlaggedAt": "2026-12-07T09:41:00"}],
            "CompliantSkips": [],
            "Placements": [
                {"OriginalPath": str(cls.orig), "OutputPath": str(cls.converted),
                 "OriginalKey": "ko", "OutputKey": "kx", "PlacedAt": "2026-12-07T10:00:00",
                 "ArrKind": "Sonarr", "EpisodeIds": [101], "MovieId": None, "SeriesId": 76,
                 "SourceQualityName": "Bluray-1080p", "UnmonitorStatus": "BelowGate",
                 "ReplaceStatus": "Pending", "ReclaimedBytes": 0},
                {"OriginalPath": str(cls.bad_orig), "OutputPath": str(cls.bad_out),
                 "OriginalKey": "ko2", "OutputKey": "kx2", "PlacedAt": "2026-12-07T10:05:00",
                 "ArrKind": "Sonarr", "EpisodeIds": [102], "MovieId": None, "SeriesId": 76,
                 "SourceQualityName": "Bluray-1080p", "UnmonitorStatus": "BelowGate",
                 "ReplaceStatus": "Pending", "ReclaimedBytes": 0},
            ],
            "RetagDecisions": [], "RetagAlerts": [],
        }
        (cls.install / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        (cls.install / "pending-retag.json").write_text(json.dumps([
            {"Path": str(cls.pending_file), "Key": "kp1", "AddedAt": "2026-12-07T09:00:00"},
            {"Path": str(cls.pending2), "Key": "kp2", "AddedAt": "2026-12-07T09:00:00"},
        ]), encoding="utf-8")
        (cls.install / "retag-decisions.json").write_text("[]", encoding="utf-8")
        (cls.install / "encode-automation.log").write_text(
            "[2026-12-07 10:00:00] [INFO] Convertarr version: 9.0.11 (2026-12-07)\n"
            f"[2026-12-07 10:01:00] [INFO] Processing: {cls.orig} (897.3 MB)\n"
            f'[2026-12-07 10:01:01] [INFO] HandBrake starting: -i "{cls.orig}" -o "temp.tmp" --format av_mp4\n', encoding="utf-8")
        (cls.install / "handbrake-last-run.log").write_text("Encoding: task 1 of 1, 42.5 %\n", encoding="utf-8")

        supervisor = EncoderSupervisor(cls.install, command_override=[sys.executable, "-c", "import time; time.sleep(60)"])
        # Patch 14: fixtures model a post-reset install;
        # the one-time attention reset already fired.
        _as = cls.install / "v10" / "app_state.json"
        _as.parent.mkdir(parents=True, exist_ok=True)
        _d = json.loads(_as.read_text(encoding="utf-8")) if _as.exists() else {}
        _d["attention_reset_patch14"] = "10.11.0"
        _as.write_text(json.dumps(_d), encoding="utf-8")
        cls.app = ConvertarrApp(cls.install, supervisor=supervisor)
        cls.httpd = serve(cls.app, host="127.0.0.1", port=0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.cookie = None

    @classmethod
    def tearDownClass(cls):
        cls.app.supervisor.stop()
        cls.httpd.shutdown()
        cls.stub.stop()
        cls.tmp.cleanup()

    # -- http helpers -----------------------------------------------------
    def req(self, method, path, form=None, cookie=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if cookie and type(self).cookie:
            headers["Cookie"] = type(self).cookie
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        set_cookie = resp.getheader("Set-Cookie")
        conn.close()
        return resp.status, data, set_cookie, resp.getheader("Location")

    def csrf(self):
        status, body, _, _ = self.req("GET", "/attention")
        import re
        m = re.search(r'name="csrf" value="([0-9a-f]+)"', body)
        return m.group(1) if m else ""

    # -- tests -------------------------------------------------------------
    def test_01_setup_and_login(self):
        status, body, _, loc = self.req("GET", "/", cookie=False)
        self.assertEqual(status, 303)
        self.assertEqual(loc, "/setup")
        status, body, _, _ = self.req("GET", "/setup", cookie=False)
        self.assertIn("Create your admin account", body)
        status, body, set_cookie, loc = self.req("POST", "/setup", {
            "username": "Admin", "password": "correct horse", "confirm": "correct horse"}, cookie=False)
        self.assertEqual(status, 303)
        self.assertIn("convertarr_session=", set_cookie)
        type(self).cookie = set_cookie.split(";")[0]
        # logout + bad login throttling surface
        status, body, _, _ = self.req("POST", "/login", {"username": "Admin", "password": "wrong"}, cookie=False)
        self.assertEqual(status, 401)
        self.assertIn("Sign-in failed", body)
        status, body, set_cookie, loc = self.req("POST", "/login", {
            "username": "Admin", "password": "correct horse", "remember": "1"}, cookie=False)
        self.assertEqual(status, 303)
        self.assertIn("Max-Age=2592000", set_cookie)  # Remember Me = 30 days
        type(self).cookie = set_cookie.split(";")[0]

    def test_02_dashboard_and_status(self):
        self.app.supervisor.start()
        status, body, _, _ = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Now Encoding", body)
        self.assertIn("Popeye - S1944E01.mkv", body)
        self.assertIn("Needs Attention", body)
        status, body, _, _ = self.req("GET", "/api/status")
        data = json.loads(body)
        self.assertEqual(data["pill"], "Encoding")
        self.assertEqual(data["counts"]["pending_retag"], 2)
        # Patch 5/6: the second pair's converted file is
        # intentionally missing, so it is re-converting — Patch 6
        # drops it from Needs Attention counts entirely (the
        # Queue page lists it instead).
        import time as _time
        deadline = _time.time() + 10
        while data["counts"].get("below_gate") != 1 and _time.time() < deadline:
            _time.sleep(0.05)
            status, body, _, _ = self.req("GET", "/api/status")
            data = json.loads(body)
        self.assertEqual(data["counts"]["below_gate"], 1)
        self.assertNotIn("reconverting", data["counts"])
        self.assertEqual(data["counts"]["flagged"], 1)
        self.assertAlmostEqual(data["now_encoding"]["progress"], 42.5)

    def test_03_attention_actions(self):
        csrf = self.csrf()
        # Q leaves pending
        status, _, _, _ = self.req("POST", "/attention/retag",
                                   {"csrf": csrf, "path": str(self.pending_file), "answer": "Q"})
        self.assertEqual(status, 303)
        pending = json.loads((self.install / "pending-retag.json").read_text(encoding="utf-8"))
        self.assertEqual(len(pending), 2)
        # Y writes decision Via Y and removes that pending entry
        self.req("POST", "/attention/retag", {"csrf": csrf, "path": str(self.pending_file), "answer": "Y"})
        decisions = json.loads((self.install / "retag-decisions.json").read_text(encoding="utf-8"))
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["Via"], "Y")
        self.assertEqual(decisions[0]["Path"], str(self.pending_file))
        pending = json.loads((self.install / "pending-retag.json").read_text(encoding="utf-8"))
        self.assertEqual(len(pending), 1)
        # N moves to declined
        self.req("POST", "/attention/retag", {"csrf": csrf, "path": str(self.pending2), "answer": "N"})
        declined = json.loads((self.install / "declined-retag.json").read_text(encoding="utf-8"))
        self.assertEqual(len(declined), 1)
        self.assertEqual(declined[0]["Key"], "kp2")
        pending = json.loads((self.install / "pending-retag.json").read_text(encoding="utf-8"))
        self.assertEqual(len(pending), 0)
        # flagged convert-anyway writes ignore list
        self.req("POST", "/attention/flagged-convert", {"csrf": csrf, "path": str(self.flagged_file)})
        ignore = json.loads((self.install / "ignore-list.json").read_text(encoding="utf-8"))
        self.assertEqual(ignore[0]["Mode"], "convert")
        # queue-blocked row present
        status, body, _, _ = self.req("GET", "/attention")
        self.assertIn("Import blocked", body)

    def test_04_below_gate_close(self):
        csrf = self.csrf()
        # dry run deletes nothing
        self.req("POST", "/attention/belowgate-preview", {"csrf": csrf})
        self.assertTrue(self.orig.exists())
        # execute: valid pair closes, missing-mp4 pair skipped
        self.req("POST", "/attention/belowgate-close-all", {"csrf": csrf})
        self.assertFalse(self.orig.exists())
        self.assertTrue(self.bad_orig.exists())
        puts = [c for c in self.stub.calls if c[0] == "PUT"]
        self.assertTrue(any(c[1] == "/api/v3/episode/monitor" and c[2]["episodeIds"] == [101] for c in puts))
        posts = [c for c in self.stub.calls if c[0] == "POST"]
        self.assertTrue(any(c[2].get("name") == "RescanSeries" for c in posts))
        # state.json untouched by the GUI
        state = json.loads((self.install / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(len(state["Placements"]), 2)

    def test_05_config_round_trip_and_poster(self):
        csrf = self.csrf()
        status, body, _, _ = self.req("GET", "/config?section=Appearance")
        self.assertIn("OpenDyslexic", body)
        self.assertIn("System Default", body)
        self.req("POST", "/config/save", {
            "csrf": csrf, "section": "Conversion Profiles", "s_VideoQuality": "23", "s_KeepSurroundTrack": "1",
            "secret_SonarrApiKey": "new-secret-value"})
        cfg = json.loads((self.install / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["Settings"]["VideoQuality"], 23)
        self.assertTrue(cfg["Settings"]["NotifyRetagImmediate"])  # other sections untouched
        self.assertNotIn("new-secret-value", json.dumps(cfg))  # stored encrypted/stubbed, never plain
        self.assertEqual(self.app.config.secret("SonarrApiKey"), "new-secret-value")
        # poster fetch + cache
        status, body, _, _ = self.req("GET", "/poster/sonarr/76")
        self.assertEqual(status, 200)
        self.assertTrue((self.install / "v10" / "cache" / "posters" / "sonarr-76.jpg").exists())
        # compliance census runs
        self.req("POST", "/compliance/run", {"csrf": csrf, "check": "format-census"})
        for _ in range(50):
            if not self.app.compliance.running:
                break
            time.sleep(0.1)
        result = self.app.compliance.results()["format-census"]
        self.assertGreaterEqual(result["files_seen"], 3)
        # CSRF enforced
        status, _, _, _ = self.req("POST", "/attention/retag", {"path": "x", "answer": "Y"})
        self.assertEqual(status, 403)

    def test_06_login_lockout(self):
        for _ in range(5):
            self.req("POST", "/login", {"username": "Admin", "password": "wrong"}, cookie=False)
        status, body, _, _ = self.req("POST", "/login",
                                      {"username": "Admin", "password": "correct horse"}, cookie=False)
        self.assertEqual(status, 429)


if __name__ == "__main__":
    unittest.main(verbosity=2)
