"""Tweaks-2 tests (the Dec 2026 2026 live-test findings).

Covers: Now Encoding pairing (HandBrake-starting line is the source of
truth; Processing-only = probing; orphan HandBrake shown truthfully;
badge/pill agreement), Dashboard attention count includes pending
language items, bulk Tag-all (A), supervisor process-tree kill,
First-Run Setup (Run All Setup Checks + exact warning, sidebar hides
after setup, Compliance under Config), poster path resolution across
mapped-drive vs UNC spellings (attention row + recently-converted row),
PromptWindowEnabled config plumbing, CSS cache-bust (batch 3: ?v=20261207f).
"""
import http.client
import json
import os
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

WARNING = ("This may take up to a week or longer depending on the size of your "
           "media library, but will not prevent conversions from happening.")


class StubArr:
    """Sonarr stub reporting a UNC series path (the server's view) while the
    encoder/app see M:\\ paths — the live poster failure mode."""

    def __init__(self):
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
                                         "path": r"\\NAS\Media\Family_Shared_TV\Popeye the Sailor (1933)"}])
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


class Tweaks2Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.install = Path(cls.tmp.name) / "EncodeAutomation"
        cls.install.mkdir(parents=True)
        cls.stub = StubArr()

        # Media paths as the encoder sees them (mapped drive M:).
        cls.popeye_dir = r"M:\Family_Shared_TV\Popeye the Sailor (1933)\Season 1957"
        cls.pending_paths = [cls.popeye_dir + rf"\Popeye the Sailor - S1957E0{i} - Ep{i}.mkv"
                             for i in (1, 2, 3)]
        cls.orig = cls.popeye_dir + r"\Popeye the Sailor - S1943E10 - Her Honor, the Mare.mkv"
        cls.converted = cls.popeye_dir + r"\Popeye the Sailor - S1943E10 - Her Honor, the Mare.mp4"
        cls.sixty = r"M:\Family_TV\60 Minutes (1968)\Season 59\60 Minutes - S59E12.mkv"

        settings = {k: DEFAULTS[k] for k in SETTING_NAMES}
        settings.update({
            "WatchFolders": [str(cls.install / "media")],
            "SonarrUrl": f"http://127.0.0.1:{cls.stub.port}",
            "RadarrUrl": f"http://127.0.0.1:{cls.stub.port}",
        })
        # Pre-existing config: PromptWindowEnabled ABSENT (the user's box today).
        settings.pop("PromptWindowEnabled", None)
        cfg = {"ConfigVersion": 1, "Settings": settings,
               "Secrets": {k: protect_secret("test-key") for k in SECRET_NAMES}}
        (cls.install / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        state = {
            "Processed": [], "Retries": [], "Flagged": [], "CompliantSkips": [],
            "Placements": [
                # Recently-converted row WITHOUT state IDs: poster must come
                # from path resolution across the M:\ vs UNC spelling gap.
                {"OriginalPath": cls.orig, "OutputPath": cls.converted,
                 "OriginalKey": "ko", "OutputKey": "kx", "PlacedAt": "2026-12-07T10:16:00",
                 "ArrKind": "", "EpisodeIds": [], "MovieId": None, "SeriesId": None,
                 "SourceQualityName": "Bluray-1080p Remux", "UnmonitorStatus": "BelowGate",
                 "ReplaceStatus": "Pending", "ReclaimedBytes": 0},
            ],
            "RetagDecisions": [], "RetagAlerts": [],
        }
        (cls.install / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        (cls.install / "pending-retag.json").write_text(json.dumps([
            {"Path": p, "Key": f"kp{i}", "AddedAt": "2026-12-07T12:56:00"}
            for i, p in enumerate(cls.pending_paths)]), encoding="utf-8")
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

    def csrf(self, page="/attention"):
        status, body, _, _ = self.req("GET", page)
        m = re.search(r'name="csrf" value="([0-9a-f]+)"', body)
        return m.group(1) if m else ""

    def write_logs(self, enc_lines: str, hb_lines: str, hb_age_seconds: float = 0):
        (self.install / "encode-automation.log").write_text(enc_lines, encoding="utf-8")
        hb = self.install / "handbrake-last-run.log"
        hb.write_text(hb_lines, encoding="utf-8")
        if hb_age_seconds:
            old = time.time() - hb_age_seconds
            os.utime(hb, (old, old))

    def status(self):
        status, body, _, _ = self.req("GET", "/api/status")
        self.assertEqual(status, 200)
        return json.loads(body)

    # -- setup -------------------------------------------------------------
    def test_01_login(self):
        status, body, set_cookie, loc = self.req("POST", "/setup", {
            "username": "Admin", "password": "correct horse", "confirm": "correct horse"}, cookie=False)
        self.assertEqual(status, 303)
        type(self).cookie = set_cookie.split(";")[0]

    # -- item 2: dashboard attention count -----------------------------------
    def test_02_dashboard_counts_language_items(self):
        self.app.supervisor.start()
        # Let the background stat settle (the M:\ below-gate original does
        # not exist in this sandbox, so that pair settles out of the count).
        for _ in range(40):
            if self.status()["counts"]["below_gate"] == 0:
                break
            time.sleep(0.05)
        status, body, _, _ = self.req("GET", "/")
        self.assertEqual(status, 200)
        # 3 pending language items count in the card (the below-gate pair's
        # M:\ original does not exist in this sandbox, so it is settled out).
        self.assertIn('id="attention-count">3 files<', body)
        self.assertIn("Review all 3", body)
        self.assertIn("Popeye the Sailor - S1957E01 - Ep1.mkv", body)
        data = self.status()
        self.assertEqual(data["counts"]["needs_attention"], 3)
        self.assertEqual(data["counts"]["pending_retag"], 3)

    # -- posters: path resolution across spellings ----------------------------
    def test_03_posters_resolve_across_path_spellings(self):
        resolved = self.app.arr.resolve_by_path(self.pending_paths[0])
        self.assertEqual(resolved["kind"], "Sonarr")
        self.assertEqual(resolved["series_id"], 76)
        # Attention row (pending, no state IDs) emits a poster URL.
        status, body, _, _ = self.req("GET", "/attention")
        self.assertIn("/poster/sonarr/76", body)
        # Recently Converted row (placement without IDs) emits one too.
        status, body, _, _ = self.req("GET", "/")
        self.assertIn("/poster/sonarr/76", body)
        # Endpoint serves the real stub poster (not the placeholder).
        status, data, _, _ = self.req("GET", "/poster/sonarr/76", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"stubposterbytes", data)

    # -- item 1: now-encoding pairing ------------------------------------------
    def test_04_processing_without_handbrake_is_idle(self):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self.write_logs(
            f"[{now}] [INFO] Processing: {self.pending_paths[4 - 2]} (225.2 MB)\n"
            f"[{now}] [INFO] Untagged audio - needs your decision: Popeye the Sailor - S1957E03 - Ep3.mkv\n",
            "Encoding: task 1 of 1, 51.9 %\n")
        data = self.status()
        self.assertIsNone(data["now_encoding"])
        self.assertEqual(data["pill"], "Idle")

    def test_05_orphan_handbrake_shown_truthfully(self):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self.write_logs(
            f"[{now}] [INFO] Processing: {self.sixty} (1,142.0 MB)\n"
            f'[{now}] [INFO] HandBrake starting: -i "{self.sixty}" -o "temp.tmp" --format av_mp4\n'
            f"[{now}] [INFO] === Encode automation starting (Mode: Place) ===\n"
            f"[{now}] [INFO] Processing: {self.pending_paths[2]} (225.2 MB)\n"
            f"[{now}] [INFO] Untagged audio - needs your decision: Popeye the Sailor - S1957E03 - Ep3.mkv\n",
            "Encoding: task 1 of 1, 51.9 % (75.89 fps, avg 76.42 fps, ETA 00h16m27s)\n")
        data = self.status()
        enc = data["now_encoding"]
        self.assertIsNotNone(enc)
        self.assertEqual(enc["name"], "60 Minutes - S59E12.mkv")  # HandBrake's file, not Popeye
        self.assertAlmostEqual(enc["progress"], 51.9)
        self.assertEqual(data["pill"], "Encoding")
        # Dashboard badge agrees with the pill (no Idle badge beside an encode).
        status, body, _, _ = self.req("GET", "/")
        self.assertIn('id="now-encoding-badge">Encoding<', body)
        self.assertIn("60 Minutes - S59E12.mkv", body)

    def test_06_placed_after_handbrake_is_idle(self):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self.write_logs(
            f'[{now}] [INFO] HandBrake starting: -i "{self.sixty}" -o "temp.tmp" --format av_mp4\n'
            f"[{now}] [INFO] PLACED: 60 Minutes - S59E12.mkv -> 60 Minutes - S59E12.mp4\n",
            "Encoding: task 1 of 1, 100.0 %\n")
        data = self.status()
        self.assertIsNone(data["now_encoding"])

    def test_07_stale_handbrake_is_idle(self):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self.write_logs(
            f'[{now}] [INFO] HandBrake starting: -i "{self.sixty}" -o "temp.tmp" --format av_mp4\n',
            "Encoding: task 1 of 1, 51.9 %\n", hb_age_seconds=600)
        # HB log stale AND start line is fresh -> still shown (start within 90s).
        data = self.status()
        self.assertIsNotNone(data["now_encoding"])
        old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 600))
        self.write_logs(
            f'[{old}] [INFO] HandBrake starting: -i "{self.sixty}" -o "temp.tmp" --format av_mp4\n',
            "Encoding: task 1 of 1, 51.9 %\n", hb_age_seconds=600)
        data = self.status()
        self.assertIsNone(data["now_encoding"])

    # -- item 3: bulk tag-all ---------------------------------------------------
    def test_08_bulk_tag_all_button_and_action(self):
        status, body, _, _ = self.req("GET", "/attention")
        self.assertIn("Tag all as English (3)", body)
        self.assertIn('action="/attention/retag-all"', body)
        csrf = self.csrf()
        status, _, _, loc = self.req("POST", "/attention/retag-all", {"csrf": csrf})
        self.assertEqual(status, 303)
        decisions = json.loads((self.install / "retag-decisions.json").read_text(encoding="utf-8"))
        self.assertEqual(len(decisions), 3)
        self.assertTrue(all(d["Via"] == "A" for d in decisions))
        self.assertEqual({d["Path"] for d in decisions}, set(self.pending_paths))
        pending = json.loads((self.install / "pending-retag.json").read_text(encoding="utf-8"))
        self.assertEqual(pending, [])
        # Button now disabled at zero.
        status, body, _, _ = self.req("GET", "/attention")
        self.assertNotIn("Tag all as English", body)  # batch 3: bulk buttons hidden at zero
        self.assertNotIn('id="apply-selected-btn"', body)  # batch 3: no bulk buttons at zero

    # -- item 4: supervisor tree kill -------------------------------------------
    def test_09_tree_kill_command(self):
        cmd = EncoderSupervisor._tree_kill_command(4242, platform="win32")
        self.assertEqual(cmd, ["taskkill", "/PID", "4242", "/T", "/F"])
        self.assertIsNone(EncoderSupervisor._tree_kill_command(4242, platform="linux"))

    def test_10_stop_kills_child_process(self):
        # Encoder stand-in that spawns a child; stop() must kill both.
        child_marker = self.install / "child-alive.txt"
        script = (
            "import subprocess, sys, time, pathlib;"
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
            f"pathlib.Path(r'{child_marker}').write_text(str(p.pid));"
            "time.sleep(60)"
        )
        sup = EncoderSupervisor(self.install, command_override=[sys.executable, "-c", script])
        sup.start()
        for _ in range(50):
            if child_marker.exists():
                break
            time.sleep(0.1)
        child_pid = int(child_marker.read_text(encoding="utf-8"))
        sup.stop()
        time.sleep(0.3)
        alive = True
        try:
            os.kill(child_pid, 0)
        except OSError:
            alive = False
        self.assertFalse(alive, "child process survived supervisor stop (orphan)")

    # -- item 5: first-run setup --------------------------------------------------
    def test_11_setup_button_warning_and_sidebar(self):
        status, body, _, _ = self.req("GET", "/setup")
        self.assertEqual(status, 200)
        self.assertIn("Run All Setup Checks", body)
        self.assertIn(WARNING, body)
        self.assertIn('action="/setup/run-checks"', body)
        # Sidebar (batch 3): Compliance is a Config section, not a sidebar
        # entry; First-Run Setup visible pre-run.
        nav = body[body.index('<nav class="nav">'):body.index("</nav>")]
        self.assertNotIn(">Compliance<", nav)
        self.assertLess(nav.index(">Logs<"), nav.index(">Config<"))
        self.assertIn("First-Run Setup", nav)
        # Run the checks.
        csrf = self.csrf("/setup")
        status, _, _, loc = self.req("POST", "/setup/run-checks", {"csrf": csrf})
        self.assertEqual(status, 303)
        for _ in range(300):
            if not self.app.compliance.running:
                break
            time.sleep(0.1)
        self.assertTrue(self.app.app_state.get("setup_completed"))
        results = self.app.compliance.results()
        self.assertIn("files_seen", results["format-census"])
        self.assertEqual(results["video-compliance"]["status"], "done")
        # Sidebar no longer lists First-Run Setup; Compliance links to it.
        status, body, _, _ = self.req("GET", "/")
        nav = body[body.index('<nav class="nav">'):body.index("</nav>")]
        self.assertNotIn("First-Run Setup", nav)
        status, body, _, _ = self.req("GET", "/config?section=Compliance")
        self.assertIn('href="/setup"', body)
        # Setup page still reachable and shows per-check status honestly.
        status, body, _, _ = self.req("GET", "/setup")
        self.assertEqual(status, 200)
        self.assertIn("Setup check results", body)
        self.assertIn("Video compliance:", body)
        self.assertNotIn("not yet available", body)

    # -- PromptWindowEnabled plumbing ----------------------------------------------
    def test_12_prompt_window_setting(self):
        # Absent key on a pre-existing config reads as the encoder default (on).
        self.assertTrue(self.app.config.settings()["PromptWindowEnabled"])
        status, body, _, _ = self.req("GET", "/config?section=Language")
        self.assertIn("Console prompt window", body)
        self.assertIn('name="s_PromptWindowEnabled" value="1" checked', body)
        # the user flips it off: saved to config.json.
        csrf = self.csrf("/config?section=Language")
        form = {"csrf": csrf, "section": "Language"}
        settings = self.app.config.settings()
        for name in ("PendingReTagFile", "DeclinedReTagFile", "RetagDecisionsFile",
                     "ReTagHelperLock", "ReTagHelperScript"):
            form[f"s_{name}"] = str(settings[name])
        status, _, _, loc = self.req("POST", "/config/save", form)
        self.assertEqual(status, 303)
        cfg = json.loads((self.install / "config.json").read_text(encoding="utf-8"))
        self.assertIs(cfg["Settings"]["PromptWindowEnabled"], False)
        self.assertFalse(self.app.config.settings()["PromptWindowEnabled"])

    # -- item 6: cache-bust ----------------------------------------------------------
    def test_13_cache_bust(self):
        status, body, _, _ = self.req("GET", "/")
        self.assertIn("/static/app.css?v=20261209a", body)
        self.assertIn("/static/app.js?v=20261209a", body)
        self.assertNotIn("20261207b", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
