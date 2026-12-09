"""Patch 4 tests (Convertarr 10.1.0): poster magic-byte validation +
candidate order + cache purge + per-candidate debug log, poster
enrichment on all four Dashboard surfaces (and NOT Queue/History),
Up Next from the encoder's queue.json snapshot + pre-merge decisions,
unified 10.1.0 version strings, per-row "Tag all as English" label,
cache-bust e.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import http.client
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from convertarr_app.config_store import DEFAULTS, SECRET_NAMES, SETTING_NAMES, protect_secret  # noqa: E402
from convertarr_app.server import ConvertarrApp, serve  # noqa: E402
from convertarr_app.supervisor import EncoderSupervisor  # noqa: E402

JPEG76 = b"\xff\xd8\xff\xe0" + b"api-mediacover-76" + b"\x00" * 32
PNG77 = b"\x89PNG\r\n\x1a\n" + b"mediacover-77-png" + b"\x00" * 32
SPA_HTML = b"<!DOCTYPE html><html><head><title>Sonarr</title></head><body>spa</body></html>"


def make_mp4(path: Path):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", "testsrc=duration=2:size=320x240:rate=5",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-c:v", "libx264", "-c:a", "aac", "-ac", "2",
         "-metadata:s:a:0", "language=eng", str(path)],
        check=True)


class StubArr4:
    """Sonarr stub reproducing the Dec 7 live poster defect.

    Series 76: /MediaCover/76/poster.jpg answers SPA HTML with 200;
    /api/v3/mediacover/76/poster-250.jpg serves a real JPEG.
    Series 77: both mediacover API spellings 404, images[] URL serves
    HTML, /MediaCover/77/poster.jpg serves a real PNG.
    Series 78: every candidate serves HTML (no poster anywhere).
    """

    def __init__(self, catalog_path: str):
        outer = self
        self.calls = []
        self.catalog_path = catalog_path

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, obj, code=200, ctype="application/json"):
                data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _has_key(self):
                return self.headers.get("X-Api-Key") == "test-key"

            def do_GET(self):
                outer.calls.append(("GET", self.path))
                if self.path.startswith("/api/v3/queue"):
                    return self._reply({"records": []})
                if self.path.startswith("/api/v3/series?") or self.path == "/api/v3/series":
                    return self._reply([
                        {"id": 76, "title": "Popeye", "path": outer.catalog_path},
                        {"id": 77, "title": "Fat Albert", "path": outer.catalog_path},
                        {"id": 78, "title": "No Art", "path": outer.catalog_path},
                    ])
                m = re.match(r"/api/v3/series/(\d+)$", self.path)
                if m:
                    sid = int(m.group(1))
                    return self._reply({
                        "id": sid, "title": f"Series {sid}",
                        "images": [{"coverType": "poster",
                                    "url": f"/MediaCover/{sid}/poster.jpg",
                                    "remoteUrl": "http://127.0.0.1:1/remote.jpg"}]})
                if self.path == "/api/v3/mediacover/76/poster-250.jpg":
                    if not self._has_key():
                        return self._reply({}, 401)
                    return self._reply(JPEG76, ctype="image/jpeg")
                if self.path == "/MediaCover/77/poster.jpg":
                    if not self._has_key():
                        return self._reply({}, 401)
                    return self._reply(PNG77, ctype="image/png")
                if self.path.startswith("/MediaCover/") or self.path.startswith("/api/v3/mediacover/") \
                        or self.path.startswith("/api/v3/MediaCover/"):
                    # The live defect: SPA HTML with HTTP 200.
                    return self._reply(SPA_HTML, ctype="text/html")
                return self._reply({}, 404)

            def do_PUT(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                return self._reply({})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                return self._reply({})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()


@unittest.skipUnless(shutil.which("ffmpeg") is not None, "ffmpeg required")
class Patch4Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.install = Path(cls.tmp.name) / "EncodeAutomation"
        cls.install.mkdir(parents=True)
        cls.media = cls.install / "media"
        cls.media.mkdir(parents=True)
        cls.stub = StubArr4(str(cls.media))

        def pair(name, ep_id):
            orig = cls.media / f"{name}.mkv"
            orig.write_bytes(b"x" * 2048)
            out = cls.media / f"{name}.mp4"
            make_mp4(out)
            ticks = "638000000000000000"
            return {"OriginalPath": str(orig), "OutputPath": str(out),
                    "OriginalKey": f"{orig}|2048|{ticks}",
                    "OutputKey": f"{out}|{30 * 1048576}|{ticks}",
                    "PlacedAt": "2026-12-07T14:03:00", "ArrKind": "Sonarr",
                    "EpisodeIds": [ep_id], "MovieId": None, "SeriesId": 76,
                    "SourceQualityName": "WEBDL-480p", "UnmonitorStatus": "BelowGate",
                    "ReplaceStatus": "Pending", "ReclaimedBytes": 0}

        cls.bg = pair("Popeye - S1955E01 - Shuteye Popeye", 201)
        cls.pending = cls.media / "Fat Albert - S01E01 - Lying.avi"
        cls.pending.write_bytes(b"fake-avi")
        cls.decided_file = cls.media / "Popeye - S1955E04 - Popeye for President.mkv"
        cls.decided_file.write_bytes(b"decided-mkv")
        cls.e02 = cls.media / "Popeye - S1955E02 - A Job for a Gob.mkv"
        cls.e02.write_bytes(b"e02")
        cls.e03 = cls.media / "Popeye - S1955E03 - Popeye Makes a Movie.mkv"
        cls.e03.write_bytes(b"e03")
        cls.encoding_now = cls.media / "Popeye - S1955E01 - Shuteye Popeye.mkv"

        settings = {k: DEFAULTS[k] for k in SETTING_NAMES}
        settings.update({
            "WatchFolders": [str(cls.media)],
            "SonarrUrl": f"http://127.0.0.1:{cls.stub.port}",
            "RadarrUrl": f"http://127.0.0.1:{cls.stub.port}",
            "FFprobe": "ffprobe",
        })
        cfg = {"ConfigVersion": 1, "Settings": settings,
               "Secrets": {k: protect_secret("test-key") for k in SECRET_NAMES}}
        (cls.install / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        state = {
            "Processed": [
                {"Key": "k1", "Path": str(cls.media / "Popeye - S1955E01 - Shuteye Popeye.mp4"),
                 "OutputPath": str(cls.media / "Popeye - S1955E01 - Shuteye Popeye.mp4"),
                 "ProcessedAt": "2026-12-07T14:05:00"},
            ],
            "Retries": [], "Flagged": [], "CompliantSkips": [],
            "Placements": [cls.bg],
            "RetagDecisions": [], "RetagAlerts": [],
        }
        (cls.install / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        (cls.install / "pending-retag.json").write_text(json.dumps([
            {"Path": str(cls.pending), "Key": "kp1", "AddedAt": "2026-12-07T13:30:00"},
        ]), encoding="utf-8")
        (cls.install / "retag-decisions.json").write_text(json.dumps([
            {"Path": str(cls.decided_file), "DecidedAt": "2026-12-07T15:00:00",
             "Via": "gui"},
        ]), encoding="utf-8")
        (cls.install / "encode-automation.log").write_text(
            "[2026-12-07 15:00:00] [INFO] Convertarr version: 10.2.0\n"
            f"[2026-12-07 15:00:01] [INFO] Processing: {cls.encoding_now} (238.8 MB)\n"
            f'[2026-12-07 15:00:02] [INFO] HandBrake starting: -i "{cls.encoding_now}" -o "temp.tmp" --format av_mp4\n', encoding="utf-8")
        (cls.install / "handbrake-last-run.log").write_text(
            "Encoding: task 1 of 1, 10.00 % (512.34 fps, avg 400.00 fps, ETA 00h 01m 00s)\n", encoding="utf-8")

        supervisor = EncoderSupervisor(
            cls.install, command_override=[sys.executable, "-c", "import time; time.sleep(60)"])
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

    # -- helpers ------------------------------------------------------------
    def req(self, method, path, form=None, cookie=True, raw=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs = {}
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form)
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        if cookie and type(self).cookie:
            hdrs["Cookie"] = type(self).cookie
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        set_cookie = resp.getheader("Set-Cookie")
        location = resp.getheader("Location")
        ctype = resp.getheader("Content-Type")
        conn.close()
        return resp.status, (data if raw else data.decode("utf-8", errors="replace")), set_cookie, location, ctype

    def write_snapshot(self, entries, updated_at=None, live_encode=True):
        if live_encode:
            # Keep the HandBrake log fresh so now-encoding liveness holds.
            (self.install / "handbrake-last-run.log").write_text(
                "Encoding: task 1 of 1, 10.00 % (512.34 fps, avg 400.00 fps, ETA 00h 01m 00s)\n", encoding="utf-8")
        snap = {
            "UpdatedAt": updated_at or datetime.now(timezone.utc).isoformat(),
            "BatchStartedAt": "2026-12-07T15:00:00",
            "Entries": entries,
        }
        (self.install / "queue.json").write_text(json.dumps(snap, indent=2), encoding="utf-8")
        self.app.reader.invalidate()

    # -- setup ---------------------------------------------------------------
    def test_01_login(self):
        status, _, set_cookie, _, _ = self.req("POST", "/setup", {
            "username": "Admin", "password": "correct horse", "confirm": "correct horse"},
            cookie=False)
        self.assertEqual(status, 303)
        type(self).cookie = set_cookie.split(";")[0]

    # -- item 1: poster validation -------------------------------------------
    def test_02_html_candidate_rejected_jpeg_cached(self):
        # /MediaCover serves SPA HTML 200; the API mediacover endpoint
        # serves the real JPEG and must win. HTML is never cached.
        path = self.app.arr.poster_path("Sonarr", 76, wait=5)
        self.assertIsNotNone(path)
        self.assertEqual(path.read_bytes(), JPEG76)

    def test_03_candidate_fallthrough_and_png(self):
        # 77: mediacover API spellings serve HTML, images[] URL serves
        # HTML, /MediaCover/77/poster.jpg serves a PNG -> PNG cached.
        path = self.app.arr.poster_path("Sonarr", 77, wait=5)
        self.assertIsNotNone(path)
        self.assertEqual(path.read_bytes(), PNG77)
        status, data, _, _, ctype = self.req("GET", "/poster/sonarr/77", raw=True)
        self.assertEqual(status, 200)
        self.assertEqual(data, PNG77)
        self.assertIn("image/png", ctype or "")

    def test_04_all_html_means_no_cache(self):
        path = self.app.arr.poster_path("Sonarr", 78, wait=5)
        self.assertIsNone(path)
        cached = self.app.arr.cache_dir / "sonarr-78.jpg"
        self.assertFalse(cached.exists(), "HTML bytes must never be cached")

    def test_05_junk_cache_purged_and_refetched(self):
        cached = self.app.arr.cache_dir / "sonarr-76.jpg"
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(SPA_HTML)  # the live junk state
        path = self.app.arr.poster_path("Sonarr", 76, wait=5)
        self.assertIsNotNone(path)
        self.assertEqual(path.read_bytes(), JPEG76)
        log = (self.app.v10_dir / "poster-debug.log").read_text(encoding="utf-8")
        self.assertIn("cache purge: sonarr-76.jpg is not image data", log)

    def test_06_debug_log_per_candidate(self):
        log = (self.app.v10_dir / "poster-debug.log").read_text(encoding="utf-8")
        self.assertIn("/api/v3/mediacover/76/poster-250.jpg", log)
        self.assertIn("accepted", log)
        self.assertIn("rejected (not image data)", log)  # 77/78 HTML candidates
        self.assertIn("poster unavailable", log)          # 78 all-HTML

    def test_07_poster_surfaces(self):
        # All four Dashboard surfaces render a poster <img>; Queue /
        # History renders none (by design: no posters there).
        self.write_snapshot([
            {"Path": str(self.encoding_now), "Name": self.encoding_now.name,
             "SizeBytes": 2048, "Tier": "Priority", "Decided": False, "Status": "Encoding"},
            {"Path": str(self.e02), "Name": self.e02.name,
             "SizeBytes": 2048, "Tier": "Priority", "Decided": False, "Status": "Queued"},
            {"Path": str(self.e03), "Name": self.e03.name,
             "SizeBytes": 2048, "Tier": "Standard", "Decided": True, "Status": "Queued"},
        ])
        status, dash, _, _, _ = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(dash.count("/poster/sonarr/"), 4,
                                "Now Encoding, attention preview, Up Next, Recently Converted")
        status, att, _, _, _ = self.req("GET", "/attention")
        self.assertEqual(status, 200)
        self.assertIn("/poster/sonarr/", att)
        status, queue, _, _, _ = self.req("GET", "/queue")
        self.assertEqual(status, 200)
        self.assertNotIn("/poster/", queue)

    # -- item 2: Up Next snapshot ---------------------------------------------
    def test_08_up_next_snapshot_order_and_exclusions(self):
        self.write_snapshot([
            {"Path": str(self.encoding_now), "Name": self.encoding_now.name,
             "SizeBytes": 2048, "Tier": "Priority", "Decided": False, "Status": "Encoding"},
            {"Path": str(self.e02), "Name": self.e02.name,
             "SizeBytes": 2048, "Tier": "Priority", "Decided": False, "Status": "Queued"},
            {"Path": str(self.e03), "Name": self.e03.name,
             "SizeBytes": 2048, "Tier": "Standard", "Decided": True, "Status": "Queued"},
        ])
        up = self.app.reader.up_next()
        names = [u["name"] for u in up]
        self.assertEqual(names[:2], [self.e02.name, self.e03.name],
                         "snapshot order preserved, current encode excluded")
        self.assertTrue(up[0]["priority"])
        self.assertTrue(up[1]["decided"])
        self.assertNotIn(self.encoding_now.name, names)
        self.assertNotIn(self.pending.name, names, "undecided pending excluded")

    def test_09_pre_merge_decision_visible(self):
        up = self.app.reader.up_next()
        decided = [u for u in up if u["name"] == self.decided_file.name]
        self.assertEqual(len(decided), 1, "app-recorded decision shows before encoder merge")
        self.assertTrue(decided[0]["decided"])
        status, dash, _, _, _ = self.req("GET", "/")
        self.assertIn("Decision recorded", dash)

    def test_10_stale_snapshot_ignored_decisions_kept(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        # No file encoding: a Batch complete line after the HandBrake
        # start clears now-encoding, so the stale branch applies.
        with (self.install / "encode-automation.log").open("a", encoding="utf-8") as fh:
            fh.write("[2026-12-07 15:30:00] [INFO] Batch complete: 1 file(s) - 1 converted, 1 placed\n")
        self.write_snapshot([
            {"Path": str(self.e02), "Name": self.e02.name,
             "SizeBytes": 2048, "Tier": "Priority", "Decided": False, "Status": "Queued"},
        ], updated_at=old, live_encode=False)
        up = self.app.reader.up_next()
        names = [u["name"] for u in up]
        self.assertNotIn(self.e02.name, names, "stale snapshot entries ignored")
        self.assertIn(self.decided_file.name, names, "pre-merge decisions still show")

    # -- items 4-5 + versioning ------------------------------------------------
    def test_11_version_and_labels(self):
        status, dash, _, _, _ = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Version 10.12.0", dash)
        self.assertNotIn("10.0.0-phase1", dash)
        self.assertIn("/static/app.css?v=20261209a", dash)
        self.assertIn("/static/app.js?v=20261209a", dash)
        status, att, _, _, _ = self.req("GET", "/attention")
        self.assertIn("Tag all as English", att)
        self.assertNotIn("Tag all as English (A)", att)


if __name__ == "__main__":
    unittest.main()
