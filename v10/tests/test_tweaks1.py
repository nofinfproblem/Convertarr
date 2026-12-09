"""Tweaks-1 tests (the user's first notes, Dec 7 2026).

Covers: Compliance Run All + per-card Run buttons, poster thumbnails
(rendered URLs + endpoint serving stub posters + placeholder fallback),
Mode dropdown + Convert-only Output Folder validation, plain-language
labels/help, Config nav active highlight.
"""
import http.client
import json
import re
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


class StubArr:
    """Sonarr/Radarr stub whose series path covers the fixture media dir."""

    def __init__(self, media_dir: Path):
        self.media_dir = str(media_dir)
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
                if self.path.startswith("/api/v3/system/status"):
                    return self._reply({"version": "5.0.0.3119"})
                if self.path.startswith("/api/v3/series/76"):
                    return self._reply({"id": 76, "title": "Popeye the Sailor",
                                        "images": [{"coverType": "poster",
                                                    "url": "/MediaCover/76/poster.jpg"}]})
                if self.path.startswith("/api/v3/series"):
                    return self._reply([{"id": 76, "title": "Popeye the Sailor",
                                         "path": outer.media_dir}])
                if self.path.startswith("/api/v3/movie"):
                    return self._reply([])
                if self.path.startswith("/api/v3/queue"):
                    return self._reply({"records": []})
                if self.path.startswith("/MediaCover/"):
                    return self._reply(b"\xff\xd8\xff\xe0stubposterbytes", ctype="image/jpeg")
                return self._reply({}, 404)

            def do_PUT(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                return self._reply({})

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                return self._reply({})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()


class Tweaks1Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.install = Path(cls.tmp.name) / "EncodeAutomation"
        cls.install.mkdir(parents=True)
        cls.media = cls.install / "media"
        cls.media.mkdir(parents=True)
        cls.stub = StubArr(cls.media)

        # Fixtures: a below-gate placement (state IDs), an unprocessed
        # queue file (no state IDs — must resolve by path), a pending file.
        cls.orig = cls.media / "Popeye - S1944E01.mkv"
        cls.orig.write_bytes(b"fake-mkv")
        cls.converted = cls.media / "Popeye - S1944E01.mp4"
        cls.converted.write_bytes(b"fake-mp4")
        cls.queued = cls.media / "Popeye - S1944E09.mkv"
        cls.queued.write_bytes(b"queued-mkv")
        cls.pending_file = cls.media / "Popeye - S1944E10.avi"
        cls.pending_file.write_bytes(b"pending-avi")

        settings = {k: DEFAULTS[k] for k in SETTING_NAMES}
        settings.update({
            "WatchFolders": [str(cls.media)],
            "SonarrUrl": f"http://127.0.0.1:{cls.stub.port}",
            "RadarrUrl": f"http://127.0.0.1:{cls.stub.port}",
        })
        cfg = {"ConfigVersion": 1, "Settings": settings,
               "Secrets": {k: protect_secret("test-key") for k in SECRET_NAMES}}
        (cls.install / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        state = {
            "Processed": [], "Retries": [], "Flagged": [], "CompliantSkips": [],
            "Placements": [
                {"OriginalPath": str(cls.orig), "OutputPath": str(cls.converted),
                 "OriginalKey": "ko", "OutputKey": "kx", "PlacedAt": "2026-12-07T10:00:00",
                 "ArrKind": "Sonarr", "EpisodeIds": [101], "MovieId": None, "SeriesId": 76,
                 "SourceQualityName": "Bluray-1080p", "UnmonitorStatus": "BelowGate",
                 "ReplaceStatus": "Pending", "ReclaimedBytes": 0},
            ],
            "RetagDecisions": [], "RetagAlerts": [],
        }
        (cls.install / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        (cls.install / "pending-retag.json").write_text(json.dumps([
            {"Path": str(cls.pending_file), "Key": "kp1", "AddedAt": "2026-12-07T09:00:00"},
        ]), encoding="utf-8")
        (cls.install / "retag-decisions.json").write_text("[]", encoding="utf-8")
        (cls.install / "encode-automation.log").write_text("[2026-12-07 10:00:00] [INFO] boot\n", encoding="utf-8")
        (cls.install / "handbrake-last-run.log").write_text("", encoding="utf-8")

        supervisor = EncoderSupervisor(cls.install, command_override=[sys.executable, "-c", "import time; time.sleep(60)"])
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

    def req(self, method, path, form=None, cookie=True, raw=False):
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
        data = resp.read()
        set_cookie = resp.getheader("Set-Cookie")
        location = resp.getheader("Location")
        conn.close()
        return resp.status, (data if raw else data.decode("utf-8", errors="replace")), set_cookie, location

    def csrf(self, page="/config?section=Compliance"):
        status, body, _, _ = self.req("GET", page)
        m = re.search(r'name="csrf" value="([0-9a-f]+)"', body)
        return m.group(1) if m else ""

    def follow(self, location):
        return self.req("GET", location)

    # -- setup -------------------------------------------------------------
    def test_01_login(self):
        status, body, set_cookie, loc = self.req("POST", "/setup", {
            "username": "Admin", "password": "correct horse", "confirm": "correct horse"}, cookie=False)
        self.assertEqual(status, 303)
        type(self).cookie = set_cookie.split(";")[0]

    # -- item 1: compliance buttons -----------------------------------------
    def test_02_compliance_run_buttons(self):
        # Batch 3: Compliance is a section inside Config; /compliance redirects there.
        status, _, _, loc = self.req("GET", "/compliance")
        self.assertEqual(status, 303)
        self.assertEqual(loc, "/config?section=Compliance")
        status, body, _, _ = self.req("GET", "/config?section=Compliance")
        self.assertEqual(status, 200)
        # Run All button present with the long-time warning confirm.
        self.assertIn('name="check" value="run-all"', body)
        self.assertIn("Run All", body)
        self.assertIn("up to a week or longer", body)
        # Every check card has its own Run button.
        for check_id in ("format-census", "video-compliance", "surround-audit",
                         "subtitle-audit", "remnant-sweep", "arr-audit", "av-sync"):
            self.assertIn(f'name="check" value="{check_id}"', body, check_id)
        # Census is runnable today — its card must not claim Phase 2.
        self.assertIn("Ready", body)

    def test_03_run_single_check(self):
        # Patch 7: engines 2-7 are real — a single run produces a
        # stored result with a summary, not a placeholder.
        csrf = self.csrf()
        status, _, _, loc = self.req("POST", "/compliance/run",
                                     {"csrf": csrf, "check": "video-compliance"})
        self.assertEqual(status, 303)
        for _ in range(100):
            if not self.app.compliance.running:
                break
            time.sleep(0.1)
        result = self.app.compliance.results()["video-compliance"]
        self.assertEqual(result["status"], "done")
        self.assertIn("summary", result)

    def test_04_run_all(self):
        csrf = self.csrf()
        status, _, _, loc = self.req("POST", "/compliance/run",
                                     {"csrf": csrf, "check": "run-all"})
        self.assertEqual(status, 303)
        for _ in range(300):
            if not self.app.compliance.running:
                break
            time.sleep(0.1)
        results = self.app.compliance.results()
        self.assertIn("files_seen", results["format-census"])  # census really ran
        for check_id in ("video-compliance", "surround-audit", "subtitle-audit",
                         "remnant-sweep", "arr-audit", "av-sync"):
            self.assertEqual(results[check_id]["status"], "done", check_id)
            self.assertIn("summary", results[check_id], check_id)
        status, body, _, _ = self.req("GET", "/config?section=Compliance")
        self.assertNotIn("Not yet available", body)
        self.assertIn("Files seen", body)

    # -- item 2: thumbnails ---------------------------------------------------
    def test_05_poster_urls_rendered(self):
        status, body, _, _ = self.req("GET", "/")
        self.assertEqual(status, 200)
        # Recently Converted / below-gate rows carry state IDs -> poster URL.
        self.assertIn("/poster/sonarr/76", body)
        # Up Next row has no state IDs; path resolution must supply the URL.
        self.assertIn("Popeye - S1944E09.mkv", body)
        status, body, _, _ = self.req("GET", "/attention")
        self.assertIn("/poster/sonarr/76", body)  # pending row resolved by path

    def test_06_poster_endpoint_serves_and_caches(self):
        status, data, _, _ = self.req("GET", "/poster/sonarr/76", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"stubposterbytes", data)
        cached = self.install / "v10" / "cache" / "posters" / "sonarr-76.jpg"
        self.assertTrue(cached.exists())
        # Unknown id: placeholder JPEG, never a 404 into the initials fallback.
        status, data, _, _ = self.req("GET", "/poster/sonarr/9999", raw=True)
        self.assertEqual(status, 200)
        self.assertTrue(data.startswith(b"\xff\xd8"), "placeholder must be JPEG bytes")

    # -- item 3: Mode dropdown ------------------------------------------------
    def test_07_mode_dropdown_render(self):
        status, body, _, _ = self.req("GET", "/config?section=General")
        self.assertEqual(status, 200)
        self.assertIn('<select name="s_Mode" id="mode-select">', body)
        self.assertIn('<option value="Replace"', body)
        # Batch 3 (v9.0.13 semantics): fresh default Mode is Replace.
        self.assertIn('<option value="Replace" selected', body)
        self.assertIn('<option value="Place"', body)
        self.assertIn('<option value="Converted"', body)
        self.assertIn('>Convert only</option>', body)
        self.assertIn('id="mode-output-folder"', body)
        self.assertIn('name="s_OutputFolder"', body)

    def test_08_convert_only_requires_output_folder(self):
        csrf = self.csrf("/config?section=General")
        status, _, _, loc = self.req("POST", "/config/save", {
            "csrf": csrf, "section": "General",
            "s_Mode": "Converted", "s_OutputFolder": "  "})
        self.assertEqual(status, 303)
        status, body, _, _ = self.follow(loc)
        self.assertIn("Convert only needs an Output Folder", body)
        cfg = json.loads((self.install / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["Settings"]["Mode"], "Replace")  # nothing saved (batch-3 default)

    def test_09_convert_only_saves(self):
        csrf = self.csrf("/config?section=General")
        out_dir = str(self.install / "converted-out")  # need not exist
        status, _, _, loc = self.req("POST", "/config/save", {
            "csrf": csrf, "section": "General",
            "s_Mode": "Converted", "s_OutputFolder": out_dir})
        self.assertEqual(status, 303)
        status, body, _, _ = self.follow(loc)
        self.assertIn("Config saved", body)
        cfg = json.loads((self.install / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["Settings"]["Mode"], "Converted")
        self.assertEqual(cfg["Settings"]["OutputFolder"], out_dir)
        # Dropdown now renders Convert only selected + output field visible.
        status, body, _, _ = self.req("GET", "/config?section=General")
        self.assertIn('<option value="Converted" selected>Convert only</option>', body)
        self.assertIn('id="mode-output-folder"><label>', body)
        # Back to Place for the remaining tests.
        csrf = self.csrf("/config?section=General")
        self.req("POST", "/config/save", {
            "csrf": csrf, "section": "General",
            "s_Mode": "Place", "s_OutputFolder": out_dir})
        cfg = json.loads((self.install / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["Settings"]["Mode"], "Place")

    def test_10_invalid_mode_rejected(self):
        csrf = self.csrf("/config?section=General")
        status, _, _, loc = self.req("POST", "/config/save", {
            "csrf": csrf, "section": "General", "s_Mode": "Bogus"})
        status, body, _, _ = self.follow(loc)
        self.assertIn("Mode not saved", body)
        cfg = json.loads((self.install / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["Settings"]["Mode"], "Place")

    # -- item 4: labels + help --------------------------------------------------
    def test_11_plain_language_labels(self):
        status, body, _, _ = self.req("GET", "/config?section=Conversion%20Profiles")
        self.assertEqual(status, 200)
        self.assertIn("<label>Decode check</label>", body)
        self.assertIn("verify the new file decodes cleanly", body)
        self.assertNotIn("<label>EnableDecodeCheck</label>", body)
        self.assertIn('name="s_EnableDecodeCheck"', body)  # key unchanged
        # No raw PascalCase labels remain in this section.
        for raw in ("KeepSurroundTrack", "DurationToleranceSeconds", "VideoQuality"):
            self.assertNotIn(f"<label>{raw}</label>", body)
        self.assertIn("Keep surround track", body)

    # -- item 5: config nav highlight ------------------------------------------
    def test_12_config_nav_active(self):
        status, body, _, _ = self.req("GET", "/config?section=Queue")
        self.assertEqual(status, 200)
        self.assertIn('<a href="/config?section=Queue" class="active">Queue</a>', body)
        # Section names with spaces/& are URL-quoted so the link works.
        self.assertIn("/config?section=Quality%20Gate%20%26%20Replace", body)
        css = (Path(__file__).resolve().parent.parent
               / "convertarr_app" / "static" / "app.css").read_text(encoding="utf-8")
        self.assertIn(".cfg-nav a.active{background:var(--violet-dim);color:#fff}", css)
        self.assertIn(".nav a.active{background:var(--violet-dim);color:#fff}", css)


if __name__ == "__main__":
    unittest.main(verbosity=2)
