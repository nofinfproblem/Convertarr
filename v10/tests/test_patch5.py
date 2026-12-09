"""Patch 5 tests (Convertarr 10.2.0): re-grab output-missing
classification.

Live defect (Dec 7): Sonarr re-grabbed the same Popeye S1957
releases, replacing converted .mp4s with fresh .mkvs; the five
below-gate holds re-surfaced as false positives with close buttons
that could only skip. Patch 5: a placement whose converted output
is confirmed missing renders as "Converted file missing —
re-conversion queued" (informational, no buttons), is excluded
from close-all / Apply Selected Fixes counts, buckets as
"Pending — re-conversion queued" in the Arr Audit, and labels
truthfully in Recently Converted ("Output missing" before the
encoder stamps the re-queue, "Output missing — re-queued" after,
"Re-converted (output was missing)" once a newer placement
stands). A placement newer than an app close surfaces again (the
close settled the OLD placement, not the re-conversion). The
Queue page shows the queue.json snapshot timestamp so the
snapshot mechanism is verifiable at a glance, and Up Next
mirrors a multi-file batch mid-flight.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import http.client
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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


class StubArr5:
    """Minimal Sonarr stub: catalog + queue + write endpoints."""

    def __init__(self, catalog_path: str):
        outer = self
        self.catalog_path = catalog_path
        self.puts = []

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
                    return self._reply([])  # Emby: nobody watching (Patch 6 gate)
                if self.path.startswith("/api/v3/queue"):
                    return self._reply({"records": []})
                if self.path.startswith("/api/v3/series"):
                    return self._reply([{"id": 76, "title": "Popeye",
                                         "path": outer.catalog_path}])
                return self._reply({}, 404)

            def do_PUT(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                outer.puts.append(self.path)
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
class Patch5Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.install = Path(cls.tmp.name) / "EncodeAutomation"
        cls.install.mkdir(parents=True)
        cls.media = cls.install / "media"
        cls.media.mkdir(parents=True)
        cls.stub = StubArr5(str(cls.media))

        ticks = "638000000000000000"

        def placement(name, ep_id, placed_at, output_exists=True,
                      requeued=False, replace="Pending"):
            orig = cls.media / f"{name}.mkv"
            if not orig.exists():
                orig.write_bytes(b"x" * 2048)
            out = cls.media / f"{name}.mp4"
            if output_exists and not out.exists():
                make_mp4(out)
            p = {"OriginalPath": str(orig), "OutputPath": str(out),
                 "OriginalKey": f"{orig}|2048|{ticks}",
                 "OutputKey": f"{out}|{30 * 1048576}|{ticks}",
                 "PlacedAt": placed_at, "ArrKind": "Sonarr",
                 "EpisodeIds": [ep_id], "MovieId": None, "SeriesId": 76,
                 "SourceQualityName": "WEBDL-480p",
                 "UnmonitorStatus": "BelowGate",
                 "ReplaceStatus": replace, "ReclaimedBytes": 0}
            if requeued:
                p["RequeuedAt"] = "2026-12-07T16:00:00"
                p["OutputMissingAt"] = "2026-12-07T16:00:00"
                p["ReplaceStatus"] = "Superseded"
            return p

        # Actionable hold: output present.
        cls.hold = placement("Popeye - S1955E01 - Shuteye Popeye", 201,
                             "2026-12-07T14:03:00")
        # Output missing, encoder has not stamped the re-queue yet.
        cls.missing = placement("Popeye - S1957E01 - Spree Lunch", 501,
                                "2026-12-07T14:10:00", output_exists=False)
        # Output missing, encoder already re-queued.
        cls.requeued = placement("Popeye - S1957E02 - Spooky Swabs", 502,
                                 "2026-12-07T14:11:00", output_exists=False,
                                 requeued=True)
        # Re-converted: old re-queued record + newer placement.
        cls.reconv_old = placement("Popeye - S1957E03 - Greek Mirthology", 503,
                                   "2026-12-07T14:12:00", output_exists=False,
                                   requeued=True)
        cls.reconv_new = placement("Popeye - S1957E03 - Greek Mirthology", 503,
                                   "2026-12-07T16:20:00", output_exists=True)
        # Closed by the user, then re-grabbed and re-converted: the
        # placement is NEWER than the close and must surface.
        cls.closed_replaced = placement("Popeye - S1957E04 - Popeye's Testimonial Dinner",
                                        504, "2026-12-07T16:30:00")
        # Normally closed: close settles it, stays hidden.
        cls.closed_done = placement("Popeye - S1957E05 - Out to Punch", 505,
                                    "2026-12-07T14:14:00")

        cls.queue_a = cls.media / "Queue - S01E01.mkv"
        cls.queue_b = cls.media / "Queue - S01E02.mkv"
        cls.queue_c = cls.media / "Queue - S01E03.mkv"
        for q in (cls.queue_a, cls.queue_b, cls.queue_c):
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
            "Placements": [cls.hold, cls.missing, cls.requeued,
                           cls.reconv_old, cls.reconv_new,
                           cls.closed_replaced, cls.closed_done],
            "RetagDecisions": [], "RetagAlerts": [],
        }
        (cls.install / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        (cls.install / "pending-retag.json").write_text("[]", encoding="utf-8")
        (cls.install / "retag-decisions.json").write_text("[]", encoding="utf-8")
        (cls.install / "encode-automation.log").write_text(
            "[2026-12-07 15:00:00] [INFO] Convertarr version: 10.2.0\n", encoding="utf-8")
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
        # App closes: one before the re-conversion (must not hide
        # it), one after its placement (settles it).
        cls.app.actions.app_state.set("closed_placements", {
            cls.closed_replaced["OriginalPath"]: {
                "closed_at": "2026-12-07T15:00:00", "reclaimed_bytes": 2048},
            cls.closed_done["OriginalPath"]: {
                "closed_at": "2026-12-07T15:00:00", "reclaimed_bytes": 2048},
        })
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

    def settle(self, predicate, timeout=15.0):
        """Background stats land async; poll until the view settles."""
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = predicate()
            if last:
                return last
            time.sleep(0.05)
        return last

    def pairs_by_name(self):
        pairs = self.app.reader.below_gate_pairs()
        return {Path(p["original_path"]).name: p for p in pairs}

    def settled_pairs(self):
        def probe():
            by_name = self.pairs_by_name()
            m = by_name.get("Popeye - S1957E01 - Spree Lunch.mkv")
            r = by_name.get("Popeye - S1957E02 - Spooky Swabs.mkv")
            if m and m.get("output_missing") and r and r.get("output_missing"):
                return by_name
            return None
        result = self.settle(probe)
        self.assertIsNotNone(result, "output-missing stats never landed")
        return result

    def csrf(self):
        status, body, _, _ = self.req("GET", "/attention")
        self.assertEqual(status, 200)
        import re
        m = re.search(r'name="csrf" value="([^"]+)"', body)
        self.assertIsNotNone(m, "csrf token present")
        return m.group(1)

    # -- setup ---------------------------------------------------------------
    def test_01_login(self):
        status, _, set_cookie, _ = self.req("POST", "/setup", {
            "username": "Admin", "password": "correct horse", "confirm": "correct horse"},
            cookie=False)
        self.assertEqual(status, 303)
        type(self).cookie = set_cookie.split(";")[0]

    # -- item 3: derivation ---------------------------------------------------
    def test_02_output_missing_flagged_hold_not(self):
        by_name = self.settled_pairs()
        self.assertTrue(by_name["Popeye - S1957E01 - Spree Lunch.mkv"]["output_missing"])
        self.assertFalse(by_name["Popeye - S1957E01 - Spree Lunch.mkv"]["requeued"])
        self.assertTrue(by_name["Popeye - S1957E02 - Spooky Swabs.mkv"]["output_missing"])
        self.assertTrue(by_name["Popeye - S1957E02 - Spooky Swabs.mkv"]["requeued"])
        self.assertFalse(by_name["Popeye - S1955E01 - Shuteye Popeye.mkv"]["output_missing"])

    def test_03_latest_placement_wins(self):
        by_name = self.settled_pairs()
        reconv = by_name["Popeye - S1957E03 - Greek Mirthology.mkv"]
        self.assertEqual(reconv["placed_at"], "2026-12-07T16:20:00",
                         "the re-conversion supersedes the re-queued record")
        self.assertFalse(reconv["output_missing"], "re-converted pair is actionable again")

    def test_04_close_settles_only_older_placements(self):
        by_name = self.settled_pairs()
        self.assertIn("Popeye - S1957E04 - Popeye's Testimonial Dinner.mkv", by_name,
                      "placement newer than the close surfaces as a live hold")
        self.assertNotIn("Popeye - S1957E05 - Out to Punch.mkv", by_name,
                         "placement older than the close stays settled")

    def test_05_counts_exclude_reconverting(self):
        self.settled_pairs()
        summary = self.app.reader.status_summary({"running": True, "paused": False})
        counts = summary["counts"]
        # Actionable: hold + re-converted + closed-then-replaced = 3.
        self.assertEqual(counts["below_gate"], 3)
        # Patch 6: no re-converting counts segment anywhere.
        self.assertNotIn("reconverting", counts)
        self.assertEqual(counts["needs_attention"], 3,
                         "re-converting pairs never inflate Needs Attention")

    def test_06_attention_row_informational(self):
        # Patch 6 supersedes the Patch 5 informational row:
        # re-converting pairs leave Needs Attention entirely
        # (no rows, no counts segment) and list on Queue instead.
        self.settled_pairs()
        status, att, _, _ = self.req("GET", "/attention")
        self.assertEqual(status, 200)
        self.assertNotIn("Converted file missing — re-conversion queued", att)
        self.assertNotIn("re-converting", att)
        self.assertNotIn("Spree Lunch", att)
        self.assertNotIn("Spooky Swabs", att)
        self.assertIn("close all below-gate (3)", att,
                      "close-all counts only actionable pairs")
        # The missing pairs carry no close form and no fix checkbox.
        self.assertNotIn(f'value="{self.missing["OriginalPath"]}"', att)
        self.assertNotIn(f'value="{self.requeued["OriginalPath"]}"', att)
        # The actionable hold still has its buttons.
        self.assertIn(f'value="{self.hold["OriginalPath"]}"', att)
        # The Queue page lists both re-converting files as queued.
        status, queue, _, _ = self.req("GET", "/queue")
        self.assertEqual(status, 200)
        self.assertIn("Re-converting", queue)
        self.assertIn("Spree Lunch", queue)
        self.assertIn("Spooky Swabs", queue)

    def test_07_close_paths_skip_missing(self):
        self.settled_pairs()
        preview = self.app.actions.below_gate_preview()
        self.assertEqual(preview["count"], 3, "preview excludes re-converting pairs")
        result = self.app.actions.below_gate_close(
            original_path=self.missing["OriginalPath"])
        self.assertTrue(result["ok"])
        self.assertIn("re-conversion queued", result["message"])
        self.assertTrue(Path(self.missing["OriginalPath"]).exists(),
                        "nothing deleted for a re-converting pair")

    def test_08_selected_fixes_not_actionable(self):
        self.settled_pairs()
        csrf = self.csrf()
        status, body, _, _ = self.req("POST", "/attention/apply-selected", {
            "csrf": csrf,
            "selected": [f"belowgate:{self.missing['OriginalPath']}",
                         f"belowgate:{self.hold['OriginalPath']}"],
        })
        self.assertEqual(status, 200)
        self.assertIn("re-conversion queued; nothing to close", body)
        self.assertIn("Skipped", body)
        self.assertIn("Apply 1 fix(es)", body,
                      "only the actionable fix is counted")

    def test_09_audit_bucket(self):
        self.settled_pairs()
        audit = self.app.audit_data()
        by_title = {i["title"]: i for i in audit["items"]}
        self.assertEqual(by_title["Popeye - S1957E01 - Spree Lunch.mkv"]["bucket"],
                         "Pending — re-conversion queued")
        self.assertEqual(by_title["Popeye - S1955E01 - Shuteye Popeye.mkv"]["bucket"],
                         "Expected hold")
        status, page, _, _ = self.req("GET", "/audit")
        self.assertEqual(status, 200)
        self.assertIn("Pending — re-conversion queued", page)

    def test_10_recently_labels(self):
        self.settled_pairs()

        def outcomes():
            rec = self.app.reader.recently_converted(limit=50)
            by_orig = {}
            for r in rec:
                by_orig.setdefault(r["original_path"], []).append(r["outcome"])
            return by_orig

        by_orig = self.settle(lambda: outcomes() if outcomes().get(
            self.missing["OriginalPath"]) == ["Output missing"] else None)
        self.assertIsNotNone(by_orig)
        self.assertEqual(by_orig[self.missing["OriginalPath"]], ["Output missing"],
                         "derivation label before the encoder stamps the re-queue")
        self.assertEqual(by_orig[self.requeued["OriginalPath"]],
                         ["Output missing — re-queued"])
        self.assertEqual(sorted(by_orig[self.reconv_old["OriginalPath"]]),
                         ["Below-gate hold", "Re-converted (output was missing)"],
                         "old record reads re-converted; the new placement is the live hold")
        self.assertEqual(by_orig[self.hold["OriginalPath"]], ["Below-gate hold"])
        self.assertEqual(by_orig[self.closed_done["OriginalPath"]],
                         ["Closed — original deleted"])
        self.assertEqual(by_orig[self.closed_replaced["OriginalPath"]],
                         ["Below-gate hold"],
                         "a placement newer than the close is not labelled closed")

    # -- item 4: snapshot proof -------------------------------------------------
    def test_11_queue_snapshot_timestamp_and_up_next(self):
        # Multi-file batch mid-flight: A encoding, B + C queued.
        updated = datetime.now(timezone.utc)
        snap = {
            "UpdatedAt": updated.isoformat(),
            "BatchStartedAt": "2026-12-07T16:00:00",
            "Entries": [
                {"Path": str(self.queue_a), "Name": self.queue_a.name,
                 "SizeBytes": 6, "Tier": "Priority", "Decided": False,
                 "Status": "Encoding"},
                {"Path": str(self.queue_b), "Name": self.queue_b.name,
                 "SizeBytes": 6, "Tier": "Priority", "Decided": False,
                 "Status": "Queued"},
                {"Path": str(self.queue_c), "Name": self.queue_c.name,
                 "SizeBytes": 6, "Tier": "Standard", "Decided": True,
                 "Status": "Queued"},
            ],
        }
        (self.install / "queue.json").write_text(json.dumps(snap, indent=2), encoding="utf-8")
        self.app.reader.invalidate()
        up = self.app.reader.up_next()
        names = [u["name"] for u in up]
        self.assertEqual(names[:2], [self.queue_b.name, self.queue_c.name],
                         "Up Next mirrors the batch mid-flight, encode order kept")
        self.assertNotIn(self.queue_a.name, names, "the encoding file is not 'next'")
        info = self.app.reader.queue_snapshot_info()
        self.assertIsNotNone(info)
        # Patch 6: the header counts everything listed beneath
        # it (B + C in Up Next; A is encoding, not "next").
        self.assertEqual(info["count"], 2)
        self.assertEqual(info["updated_local"],
                         updated.astimezone().strftime("%H:%M:%S"))
        status, page, _, _ = self.req("GET", "/queue")
        self.assertEqual(status, 200)
        self.assertIn(f"Queue snapshot {info['updated_local']} · 2 file(s)", page)
        self.assertIn(self.queue_b.name, page)

    def test_12_no_snapshot_line(self):
        (self.install / "queue.json").unlink()
        self.app.reader.invalidate()
        self.assertIsNone(self.app.reader.queue_snapshot_info())
        status, page, _, _ = self.req("GET", "/queue")
        self.assertEqual(status, 200)
        self.assertIn("Queue snapshot: none yet", page)

    # -- item 5: versioning -----------------------------------------------------
    def test_13_version_1020(self):
        status, dash, _, _ = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Version 10.12.1", dash)
        self.assertIn("/static/app.css?v=20261209a", dash)
        self.assertIn("/static/app.js?v=20261209a", dash)


if __name__ == "__main__":
    unittest.main()
