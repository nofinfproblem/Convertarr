"""Patch 6 tests (Convertarr 10.3.0, app side).

Covers: version/cache-bust; Config Restart/Shutdown with a
confirm step that prices the mid-encode cost (mock progress,
mock supervisor/hooks, action log); re-converting pairs gone
from Needs Attention (rows, counts, Dashboard card) and listed
on the Queue page with queued/converting states (done drops);
zero-count bulk buttons hidden; the queue snapshot header
counting everything listed beneath it (decision-recorded
included, encoder Count ignored); Now Encoding driven by
encoding-progress.json (fresh → Encoding, stale → Idle, log
fallback only when the file is missing entirely); Up Next
excluding the encoding file; and the GUI close Emby gate
(exact-path skip, episode-match skip, no session → proceeds,
Emby error → fail-closed skip).

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from convertarr_app import templates  # noqa: E402
from convertarr_app.arr_client import emby_match_reason  # noqa: E402
from convertarr_app.config_store import DEFAULTS, SECRET_NAMES, SETTING_NAMES, protect_secret  # noqa: E402
from convertarr_app.server import ConvertarrApp, serve  # noqa: E402
from convertarr_app.supervisor import EncoderSupervisor  # noqa: E402


def make_mp4(path: Path):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", "testsrc=duration=2:size=320x240:rate=5",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-c:v", "libx264", "-c:a", "aac", "-ac", "2",
         "-metadata:s:a:0", "language=eng", str(path)],
        check=True)


class StubArr6:
    """Sonarr stub + Emby /Sessions stub (mutable sessions)."""

    def __init__(self, catalog_path: str):
        outer = self
        self.catalog_path = catalog_path
        self.sessions = []        # raw NowPlayingItem dicts
        self.emby_error = False

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, obj, code=200):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.startswith("/Sessions"):
                    if outer.emby_error:
                        return self._reply({"error": "emby down"}, 500)
                    return self._reply(
                        [{"NowPlayingItem": item} for item in outer.sessions])
                if self.path.startswith("/api/v3/queue"):
                    return self._reply({"records": []})
                if self.path.startswith("/api/v3/series"):
                    return self._reply([{"id": 76, "title": "Popeye",
                                         "path": outer.catalog_path}])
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
class Patch6Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.install = Path(cls.tmp.name) / "EncodeAutomation"
        cls.install.mkdir(parents=True)
        cls.media = cls.install / "media"
        cls.media.mkdir(parents=True)
        cls.stub = StubArr6(str(cls.media))

        ticks = "638000000000000000"

        def placement(name, ep_id, placed_at, output_exists=True,
                      requeued=False):
            orig = cls.media / f"{name}.mkv"
            if not orig.exists():
                orig.write_bytes(b"x" * 2048)
            out = cls.media / f"{name}.mp4"
            if output_exists and not out.exists():
                make_mp4(out)
            out_size = out.stat().st_size if out.exists() else 30 * 1048576
            p = {"OriginalPath": str(orig), "OutputPath": str(out),
                 "OriginalKey": f"{orig}|2048|{ticks}",
                 "OutputKey": f"{out}|{out_size}|{ticks}",
                 "PlacedAt": placed_at, "ArrKind": "Sonarr",
                 "EpisodeIds": [ep_id], "MovieId": None, "SeriesId": 76,
                 "SourceQualityName": "WEBDL-480p",
                 "UnmonitorStatus": "BelowGate",
                 "ReplaceStatus": "Pending", "ReclaimedBytes": 0}
            if requeued:
                p["RequeuedAt"] = "2026-12-07T16:00:00"
                p["OutputMissingAt"] = "2026-12-07T16:00:00"
                p["ReplaceStatus"] = "Superseded"
            return p

        cls.hold = placement("Popeye - S1955E01 - Shuteye Popeye", 201,
                             "2026-12-07T14:03:00")
        cls.missing_q = placement("Popeye - S1957E01 - Spree Lunch", 501,
                                  "2026-12-07T14:10:00", output_exists=False)
        cls.missing_c = placement("Popeye - S1957E02 - Spooky Swabs", 502,
                                  "2026-12-07T14:11:00", output_exists=False,
                                  requeued=True)
        cls.reconv_old = placement("Popeye - S1957E03 - Greek Mirthology", 503,
                                   "2026-12-07T14:12:00", output_exists=False,
                                   requeued=True)
        cls.reconv_new = placement("Popeye - S1957E03 - Greek Mirthology", 503,
                                   "2026-12-07T16:20:00")
        cls.emby_exact = placement("Popeye - S1957E04 - Testimonial Dinner", 504,
                                   "2026-12-07T14:13:00")
        cls.emby_ep = placement("Popeye - S1957E05 - Out to Punch", 505,
                                "2026-12-07T14:14:00")
        cls.emby_clear = placement("Popeye - S1957E06 - Clear Skies", 506,
                                   "2026-12-07T14:15:00")
        cls.emby_err = placement("Popeye - S1957E07 - Error Reel", 507,
                                 "2026-12-07T14:16:00")

        cls.queue_a = cls.media / "Queue - S01E01.mkv"
        cls.queue_b = cls.media / "Queue - S01E02.mkv"
        cls.queue_c = cls.media / "Queue - S01E03.mkv"
        cls.decided_a = cls.media / "Decided - S01E01.mkv"
        cls.decided_b = cls.media / "Decided - S01E02.mkv"
        for q in (cls.queue_a, cls.queue_b, cls.queue_c,
                  cls.decided_a, cls.decided_b):
            q.write_bytes(b"queued")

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
            "Processed": [], "Retries": [], "Flagged": [],
            "CompliantSkips": [],
            "Placements": [cls.hold, cls.missing_q, cls.missing_c,
                           cls.reconv_old, cls.reconv_new,
                           cls.emby_exact, cls.emby_ep,
                           cls.emby_clear, cls.emby_err],
            "RetagDecisions": [], "RetagAlerts": [],
        }
        (cls.install / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        (cls.install / "pending-retag.json").write_text("[]", encoding="utf-8")
        (cls.install / "retag-decisions.json").write_text("[]", encoding="utf-8")
        (cls.install / "encode-automation.log").write_text(
            "[2026-12-07 15:00:00] [INFO] Convertarr version: 10.3.0\n", encoding="utf-8")
        (cls.install / "handbrake-last-run.log").write_text("", encoding="utf-8")

        supervisor = EncoderSupervisor(
            cls.install, command_override=[sys.executable, "-c", "import time; time.sleep(60)"])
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

    # -- helpers ------------------------------------------------------------
    def req(self, method, path, form=None, cookie=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs = {}
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form, doseq=True)
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        if cookie and type(self).cookie:
            hdrs["Cookie"] = type(self).cookie
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        set_cookie = resp.getheader("Set-Cookie")
        location = resp.getheader("Location")
        conn.close()
        return resp.status, data.decode("utf-8", errors="replace"), set_cookie, location

    def csrf(self, page="/attention"):
        status, body, _, _ = self.req("GET", page)
        self.assertEqual(status, 200)
        m = re.search(r'name="csrf" value="([^"]+)"', body)
        self.assertIsNotNone(m, "csrf token present")
        return m.group(1)

    def settle(self, predicate, timeout=15.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = predicate()
            if last:
                return last
            time.sleep(0.05)
        return last

    def settled_pairs(self):
        def probe():
            by_name = {Path(p["original_path"]).name: p
                       for p in self.app.reader.below_gate_pairs()}
            m = by_name.get("Popeye - S1957E01 - Spree Lunch.mkv")
            r = by_name.get("Popeye - S1957E02 - Spooky Swabs.mkv")
            if m and m.get("output_missing") and r and r.get("output_missing"):
                return by_name
            return None
        result = self.settle(probe)
        self.assertIsNotNone(result, "output-missing stats never landed")
        return result

    def write_progress(self, path, percent=42.5, eta=300, age_seconds=0,
                       started_age_seconds=600, raw_path=None):
        now = datetime.now(timezone.utc)
        payload = {
            "State": "Encoding",
            "Path": raw_path if raw_path is not None else str(path),
            "Name": Path(str(path)).name,
            "Percent": percent,
            "Fps": 120.0,
            "EtaSeconds": eta,
            "StartedAt": (now - timedelta(seconds=started_age_seconds)).isoformat(),
            "UpdatedAt": (now - timedelta(seconds=age_seconds)).isoformat(),
        }
        target = self.install / "encoding-progress.json"
        target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        if age_seconds:
            old = time.time() - age_seconds
            os.utime(target, (old, old))
        self.app.reader.invalidate()
        return target

    def clear_progress(self):
        target = self.install / "encoding-progress.json"
        if target.exists():
            target.unlink()
        self.app.reader.invalidate()

    def set_sessions(self, items):
        self.stub.sessions = items
        self.app.arr._ttl_cache.pop("emby_sessions", None)

    def action_log(self):
        path = self.install / "v10" / "app-actions.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    # -- setup ---------------------------------------------------------------
    def test_01_login(self):
        status, _, set_cookie, _ = self.req("POST", "/setup", {
            "username": "Admin", "password": "correct horse", "confirm": "correct horse"},
            cookie=False)
        self.assertEqual(status, 303)
        type(self).cookie = set_cookie.split(";")[0]

    # -- item 1: version ------------------------------------------------------
    def test_02_version_and_cache_bust(self):
        status, dash, _, _ = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Version 10.12.1", dash)
        self.assertIn("/static/app.css?v=20261209a", dash)
        self.assertIn("/static/app.js?v=20261209a", dash)
        status, login, _, _ = self.req("GET", "/login", cookie=False)
        self.assertIn("/static/app.css?v=20261209a", login)
        version_txt = (Path(__file__).resolve().parent.parent
                       / "version.txt").read_text(encoding="utf-8")
        self.assertIn("10.12.1.0", version_txt)
        self.assertEqual(templates.VERSION, "10.12.1")

    # -- item 3: Needs Attention exclusion ------------------------------------
    def test_03_attention_excludes_reconverting(self):
        self.settled_pairs()
        # Actionable: hold + re-converted + 4 Emby holds = 6.
        status, body, _, _ = self.req("GET", "/api/status")
        counts = json.loads(body)["counts"]
        self.assertEqual(counts["below_gate"], 6)
        self.assertEqual(counts["needs_attention"], 6,
                         "card count is actionable only")
        self.assertNotIn("reconverting", counts)
        status, body, _, _ = self.req("GET", "/api/attention")
        below_paths = [p["original_path"] for p in json.loads(body)["below_gate"]]
        self.assertNotIn(self.missing_q["OriginalPath"], below_paths)
        self.assertNotIn(self.missing_c["OriginalPath"], below_paths)
        self.assertIn(self.hold["OriginalPath"], below_paths)
        status, att, _, _ = self.req("GET", "/attention")
        self.assertEqual(status, 200)
        self.assertNotIn("Spree Lunch", att)
        self.assertNotIn("Spooky Swabs", att)
        self.assertNotIn("re-converting", att)
        self.assertIn("close all below-gate (6)", att)
        status, dash, _, _ = self.req("GET", "/")
        self.assertIn('id="attention-count">6 files<', dash)
        card = dash[dash.index('id="attention-card"'):dash.index("Up Next")]
        self.assertNotIn("Spree Lunch", card, "dashboard preview excludes re-converting")
        self.assertNotIn("Spooky Swabs", card)

    # -- item 3: Queue re-conversion states -----------------------------------
    def test_04_queue_reconversion_states(self):
        self.settled_pairs()
        self.clear_progress()

        def queued_pair():
            reconv = {r["name"]: r for r in self.app.reader.reconverting()}
            if ("Popeye - S1957E01 - Spree Lunch.mkv" in reconv
                    and "Popeye - S1957E02 - Spooky Swabs.mkv" in reconv):
                return reconv
            return None

        reconv = self.settle(queued_pair)
        self.assertIsNotNone(reconv, "re-converting stats never landed")
        self.assertEqual(reconv["Popeye - S1957E01 - Spree Lunch.mkv"]["state"],
                         "queued")
        self.assertEqual(reconv["Popeye - S1957E02 - Spooky Swabs.mkv"]["state"],
                         "queued")
        self.assertNotIn("Popeye - S1957E03 - Greek Mirthology.mkv", reconv,
                         "re-converted (done) drops off the list")
        status, queue, _, _ = self.req("GET", "/queue")
        self.assertIn("Re-converting", queue)
        self.assertIn("Spree Lunch", queue)
        self.assertIn("Queued", queue)
        # Progress file names Spooky Swabs: it flips to converting.
        self.write_progress(self.missing_c["OriginalPath"], percent=40.0)
        reconv = self.settle(queued_pair)
        self.assertIsNotNone(reconv, "re-converting stats never landed")
        self.assertEqual(reconv["Popeye - S1957E02 - Spooky Swabs.mkv"]["state"],
                         "converting")
        self.assertEqual(reconv["Popeye - S1957E01 - Spree Lunch.mkv"]["state"],
                         "queued")
        status, queue, _, _ = self.req("GET", "/queue")
        self.assertIn("Converting", queue)
        self.assertIn("40.0%", queue)
        self.clear_progress()

    # -- item 4: zero-count bulk buttons ---------------------------------------
    def test_05_zero_count_bulk_buttons_hidden(self):
        empty = {"pending": [], "flagged": [], "below_gate": [],
                 "replace_blocked": [], "queue_blocked": [], "compliance": []}
        page = templates.attention_page(empty, "csrf-x")
        self.assertNotIn('class="bulkbar"', page, "no bulk bar at all-zero")
        self.assertNotIn("close all below-gate", page)
        self.assertNotIn("Tag all as English (", page)
        self.assertNotIn("Preview closes", page)
        self.assertNotIn('id="apply-selected-btn"', page)
        self.assertIn("0 item(s) total", page)
        # Only language items: Tag all shows, below-gate buttons hide.
        pending_only = {**empty, "pending": [{"Path": "/m/Show - S01E01.mkv", "Key": "k"}]}
        page = templates.attention_page(pending_only, "csrf-x")
        self.assertIn("Tag all as English (1)", page)
        self.assertNotIn("close all below-gate", page)
        self.assertNotIn("Preview closes", page)
        self.assertIn('id="apply-selected-btn"', page)
        # Only an import-blocked row (no checkbox): no bulk bar.
        blocked_only = {**empty, "queue_blocked": [
            {"title": "Stuck download", "message": "cannot import"}]}
        page = templates.attention_page(blocked_only, "csrf-x")
        self.assertNotIn('class="bulkbar"', page)
        # One actionable below-gate pair: close-all + preview show.
        pair = {"original_path": "/m/Show - S01E02.mkv",
                "output_path": "/m/Show - S01E02.mp4",
                "output_missing": False, "manual_cleanup": False,
                "source_quality": "WEBDL-480p",
                "original_mb": 10.0, "output_mb": 9.0}
        page = templates.attention_page({**empty, "below_gate": [pair]}, "csrf-x")
        self.assertIn("close all below-gate (1)", page)
        self.assertIn("Preview closes (dry run)", page)
        self.assertNotIn("Tag all as English (", page)

    # -- item 5: snapshot header count ------------------------------------------
    def test_06_snapshot_header_counts_listed(self):
        updated = datetime.now(timezone.utc)
        snap = {
            "UpdatedAt": updated.isoformat(),
            "BatchStartedAt": "2026-12-07T16:00:00",
            "Count": 99,  # encoder-carried count must be ignored
            "Entries": [
                {"Path": str(self.queue_b), "Name": self.queue_b.name,
                 "SizeBytes": 6, "Tier": "Priority", "Decided": False,
                 "Status": "Queued"},
            ],
        }
        (self.install / "queue.json").write_text(json.dumps(snap, indent=2), encoding="utf-8")
        decisions = [{"Path": str(self.decided_a), "DecidedAt": "2026-12-07T16:01:00",
                      "Via": "Y"},
                     {"Path": str(self.decided_b), "DecidedAt": "2026-12-07T16:02:00",
                      "Via": "A"}]
        (self.install / "retag-decisions.json").write_text(json.dumps(decisions, indent=2), encoding="utf-8")
        self.app.reader.invalidate()
        up = self.app.reader.up_next()
        names = [u["name"] for u in up]
        self.assertEqual(sorted(names),
                         sorted([self.queue_b.name, self.decided_a.name,
                                 self.decided_b.name]),
                         "decision-recorded entries list beneath the header")
        info = self.app.reader.queue_snapshot_info()
        self.assertEqual(info["count"], len(up),
                         "header count = listed entries, not the snapshot Count")
        status, page, _, _ = self.req("GET", "/queue")
        self.assertEqual(status, 200)
        self.assertIn(f"· {len(up)} file(s)", page)
        self.assertIn(self.decided_a.name, page)
        (self.install / "queue.json").unlink()
        (self.install / "retag-decisions.json").write_text("[]", encoding="utf-8")
        self.app.reader.invalidate()

    # -- item 6: Now Encoding liveness ------------------------------------------
    def test_07_now_encoding_progress_liveness(self):
        # Fresh progress file → Encoding with live percent.
        self.write_progress(self.queue_a, percent=42.5, eta=300)
        status, body, _, _ = self.req("GET", "/api/status")
        data = json.loads(body)
        self.assertEqual(data["pill"], "Encoding")
        self.assertEqual(data["now_encoding"]["name"], self.queue_a.name)
        self.assertAlmostEqual(data["now_encoding"]["progress"], 42.5)
        status, dash, _, _ = self.req("GET", "/")
        self.assertIn("42.5%", dash)
        # Stale progress file (present but old) → Idle, and the
        # log fallback must not resurrect a finished encode.
        now_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        (self.install / "encode-automation.log").write_text(
            f"[{now_local}] [INFO] HandBrake starting: -i \"{self.queue_b}\" -o \"x.tmp\"\n", encoding="utf-8")
        (self.install / "handbrake-last-run.log").write_text(
            "Encoding: task 1 of 1, 10.0 % (100.00 fps, avg 90.00 fps, ETA 00h01m00s)\n", encoding="utf-8")
        self.write_progress(self.queue_a, percent=42.5, age_seconds=600)
        status, body, _, _ = self.req("GET", "/api/status")
        data = json.loads(body)
        self.assertIsNone(data["now_encoding"],
                          "stale progress file reads Idle, no log resurrection")
        self.assertNotEqual(data["pill"], "Encoding")
        # Progress file missing entirely → log fallback applies.
        self.clear_progress()
        status, body, _, _ = self.req("GET", "/api/status")
        data = json.loads(body)
        self.assertIsNotNone(data["now_encoding"], "log fallback before encoder update")
        self.assertEqual(data["now_encoding"]["name"], self.queue_b.name)
        # Restore quiet logs.
        (self.install / "encode-automation.log").write_text(
            "[2026-12-07 15:00:00] [INFO] Convertarr version: 10.3.0\n", encoding="utf-8")
        (self.install / "handbrake-last-run.log").write_text("", encoding="utf-8")
        self.app.reader.invalidate()

    # -- item 7: Up Next excludes the encoding file ------------------------------
    def test_08_up_next_excludes_encoding_file(self):
        updated = datetime.now(timezone.utc)
        snap = {
            "UpdatedAt": updated.isoformat(),
            "BatchStartedAt": "2026-12-07T16:00:00",
            "Entries": [
                {"Path": str(q), "Name": q.name, "SizeBytes": 6,
                 "Tier": "Priority", "Decided": False, "Status": "Queued"}
                for q in (self.queue_a, self.queue_b, self.queue_c)],
        }
        (self.install / "queue.json").write_text(json.dumps(snap, indent=2), encoding="utf-8")
        # Progress names queue_a with Windows-style separators:
        # normalized matching must still exclude it.
        self.write_progress(self.queue_a, percent=10.0,
                            raw_path=str(self.queue_a).replace("/", "\\"))
        up = self.app.reader.up_next()
        self.assertEqual([u["name"] for u in up],
                         [self.queue_b.name, self.queue_c.name],
                         "encoding file excluded from Up Next")
        self.clear_progress()
        (self.install / "queue.json").unlink()
        self.app.reader.invalidate()

    # -- item 2: Restart/Shutdown section + confirm cost -------------------------
    def test_09_power_section_and_confirm_cost(self):
        self.clear_progress()
        status, page, _, _ = self.req("GET", "/config?section=Restart%2FShutdown")
        self.assertEqual(status, 200)
        self.assertIn("Restart/Shutdown", page)
        self.assertIn("Restart encoder", page)
        self.assertIn("Restart Convertarr", page)
        self.assertIn("Shut down Convertarr", page)
        self.assertIn("Nothing is encoding", page)
        csrf = self.csrf("/config?section=Restart%2FShutdown")
        # Idle confirm: says nothing is encoding.
        status, confirm, _, _ = self.req("POST", "/config/power/confirm",
                                         {"csrf": csrf, "action": "restart-encoder"})
        self.assertEqual(status, 200)
        self.assertIn("Nothing is encoding", confirm)
        # Encoding confirm: file, percent, estimated minutes lost.
        self.write_progress(self.queue_a, percent=50.0, eta=600)
        status, confirm, _, _ = self.req("POST", "/config/power/confirm",
                                         {"csrf": csrf, "action": "shutdown-convertarr"})
        self.assertEqual(status, 200)
        self.assertIn(self.queue_a.name, confirm)
        self.assertIn("50.0%", confirm)
        self.assertIn("10.0 minute(s)", confirm,
                      "600s ETA at 50% ⇒ ~10 minutes of work discarded")
        # Execute without the confirm field does nothing.
        status, _, _, loc = self.req("POST", "/config/power/execute",
                                     {"csrf": csrf, "action": "restart-encoder"})
        self.assertEqual(status, 303)
        status, page, _, _ = self.req("GET", loc)
        self.assertIn("not confirmed", page)
        self.clear_progress()

    def test_10_power_restart_encoder_executes_and_logs(self):
        calls = []
        self.app.supervisor.restart = lambda *a, **k: (
            calls.append("restart"), {"ok": True, "message": "Encoder started hidden."})[1]
        try:
            csrf = self.csrf("/config?section=Restart%2FShutdown")
            status, _, _, loc = self.req("POST", "/config/power/execute", {
                "csrf": csrf, "action": "restart-encoder", "confirm": "yes"})
            self.assertEqual(status, 303)
            self.assertEqual(calls, ["restart"])
            status, page, _, _ = self.req("GET", loc)
            self.assertIn("Encoder restarted", page)
            log = self.action_log()
            self.assertIn("Restart encoder requested", log)
            self.assertIn("Restart encoder: Encoder started hidden.", log)
        finally:
            del self.app.supervisor.restart

    def test_11_power_restart_and_shutdown_convertarr(self):
        stops = []
        relaunches = []
        exits = []
        self.app.supervisor.stop = lambda *a, **k: (
            stops.append("stop"), {"ok": True, "message": "Encoder stopped."})[1]
        self.app.power_relaunch_hook = lambda cmd, cwd: relaunches.append((cmd, cwd))
        self.app.power_exit_hook = lambda: exits.append(1)
        try:
            csrf = self.csrf("/config?section=Restart%2FShutdown")
            status, page, _, _ = self.req("POST", "/config/power/execute", {
                "csrf": csrf, "action": "restart-convertarr", "confirm": "yes"})
            self.assertEqual(status, 200)
            self.assertIn("restarting", page)
            self.assertEqual(stops, ["stop"], "encoder tree stopped cleanly")
            self.assertEqual(len(relaunches), 1, "app relaunch scheduled")
            self.assertIn("convertarr_app", " ".join(relaunches[0][0]))
            self.assertEqual(exits, [1], "app exit invoked after relaunch")
            status, page, _, _ = self.req("POST", "/config/power/execute", {
                "csrf": csrf, "action": "shutdown-convertarr", "confirm": "yes"})
            self.assertEqual(status, 200)
            self.assertIn("shut down", page)
            self.assertEqual(stops, ["stop", "stop"])
            self.assertEqual(len(relaunches), 1, "shutdown does not relaunch")
            self.assertEqual(exits, [1, 1])
            log = self.action_log()
            self.assertIn("Restart Convertarr requested", log)
            self.assertIn("Shut down Convertarr requested", log)
        finally:
            del self.app.supervisor.stop
            self.app.power_relaunch_hook = None
            self.app.power_exit_hook = None

    # -- item 9: GUI close Emby gate ----------------------------------------------
    def test_12_emby_exact_path_skip(self):
        self.set_sessions([{
            "Path": self.emby_exact["OriginalPath"],
            "Name": "Testimonial Dinner", "Type": "Episode",
            "SeriesName": "Popeye", "ParentIndexNumber": 1957,
            "IndexNumber": 4, "ProductionYear": 1957}])
        fixes = self.app.actions.selected_fixes(
            [f"belowgate:{self.emby_exact['OriginalPath']}"])
        self.assertFalse(fixes[0]["actionable"],
                         "confirm page surfaces the Emby skip")
        self.assertIn("being watched in Emby", fixes[0]["effect"])
        result = self.app.actions.below_gate_close(self.emby_exact["OriginalPath"])
        self.assertIn("being watched in Emby", result["message"])
        self.assertTrue(Path(self.emby_exact["OriginalPath"]).exists(),
                        "original kept while being watched")
        self.assertIn("Close skipped (being watched in Emby", self.action_log())

    def test_13_emby_episode_match_skip(self):
        self.set_sessions([{
            "Path": "/emby/other/Popeye - S1957E05 - Different Cut.mkv",
            "Name": "Out to Punch", "Type": "Episode",
            "SeriesName": "Popeye", "ParentIndexNumber": 1957,
            "IndexNumber": 5, "ProductionYear": 1957}])
        result = self.app.actions.below_gate_close(self.emby_ep["OriginalPath"])
        self.assertIn("being watched in Emby (same episode)", result["message"])
        self.assertTrue(Path(self.emby_ep["OriginalPath"]).exists())

    def test_14_emby_clear_proceeds(self):
        self.set_sessions([])
        result = self.app.actions.below_gate_close(self.emby_clear["OriginalPath"])
        self.assertIn("Closed:", result["message"])
        self.assertFalse(Path(self.emby_clear["OriginalPath"]).exists(),
                         "no session → close proceeds")

    def test_15_emby_error_fails_closed(self):
        self.stub.emby_error = True
        self.app.arr._ttl_cache.pop("emby_sessions", None)
        try:
            result = self.app.actions.below_gate_close(self.emby_err["OriginalPath"])
            self.assertIn("Emby check failed — original kept", result["message"])
            self.assertTrue(Path(self.emby_err["OriginalPath"]).exists(),
                            "fail closed: original kept when Emby errors")
            preview = self.app.actions.below_gate_preview()
            self.assertEqual(preview["count"], 0,
                             "dry-run preview surfaces the failed check")
            self.assertTrue(preview["emby_skipped"])
            self.assertIn("Emby check failed",
                          preview["emby_skipped"][0]["emby_reason"])
        finally:
            self.stub.emby_error = False
            self.app.arr._ttl_cache.pop("emby_sessions", None)

    def test_16_emby_match_levels(self):
        movie_pair = {"original_path": "/m/The Matrix (1999).mkv",
                      "output_path": "/m/The Matrix (1999).mp4",
                      "arr_kind": "Radarr", "movie_id": 5}
        same_movie = [{"path": "/emby/The Matrix 1999.mkv", "name": "The Matrix",
                       "type": "Movie", "year": 1999, "series_name": "",
                       "season": None, "episode": None}]
        self.assertEqual(emby_match_reason(movie_pair, same_movie),
                         "being watched in Emby (same movie)")
        wrong_year = [{**same_movie[0], "year": 2003,
                       "path": "/emby/The Matrix Reloaded 2003.mkv",
                       "name": "The Matrix Reloaded"}]
        self.assertIsNone(emby_match_reason(movie_pair, wrong_year))
        # Multi-episode range: S01E01-E02 pair, session on E02.
        multi_pair = {"original_path": "/tv/Show/Season 1/Show - S01E01-E02.mkv",
                      "output_path": "/tv/Show/Season 1/Show - S01E01-E02.mp4",
                      "arr_kind": "Sonarr", "movie_id": None}
        multi_sess = [{"path": "/emby/Show - S01E02.mkv", "name": "Ep2",
                       "type": "Episode", "series_name": "Show",
                       "season": 1, "episode": 2, "year": None}]
        self.assertEqual(emby_match_reason(multi_pair, multi_sess),
                         "being watched in Emby (same episode)")
        # Daily show by air date.
        daily_pair = {"original_path": "/tv/60 Minutes/60 Minutes - 2026.12.06.mkv",
                      "output_path": "/tv/60 Minutes/60 Minutes - 2026.12.06.mp4",
                      "arr_kind": "Sonarr", "movie_id": None}
        daily_sess = [{"path": "/emby/60 Minutes - 2026.12.06 - Segment.mkv",
                       "name": "Segment", "type": "Episode",
                       "series_name": "60 Minutes", "season": None,
                       "episode": None, "year": None}]
        self.assertEqual(emby_match_reason(daily_pair, daily_sess),
                         "being watched in Emby (same episode)")
        # Same stem/folder, other version (.mp4 vs .mkv).
        version_sess = [{"path": "/other/Season 1/Show - S01E01-E02.mp4",
                         "name": "Ep", "type": "Episode", "series_name": "Show",
                         "season": 1, "episode": 1, "year": None}]
        self.assertEqual(emby_match_reason(multi_pair, version_sess),
                         "being watched in Emby (same title, other version)")


if __name__ == "__main__":
    unittest.main()
