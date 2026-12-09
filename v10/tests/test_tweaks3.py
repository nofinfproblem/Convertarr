"""Tweak batch 3 tests: mode redefinition GUI, close refresh/already-closed,
Apply Selected Fixes, dashboard preview sizes, Compliance-in-Config +
findings, bulk bar rules, Up Next queue mirror, Now-Encoding ETA, poster
fetch robustness, Ombi webhook, the user's help wording, cache-bust d.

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


class StubArr:
    """Sonarr stub. Poster routes require X-Api-Key; series 76's images[]
    local URL 404s so the MediaCover API fallback must serve; series 77's
    images[] URL has no leading slash."""

    def __init__(self):
        outer = self
        self.calls = []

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
                if self.path.startswith("/Sessions"):
                    return self._reply([])  # Emby: nobody watching (Patch 6 gate)
                if self.path.startswith("/api/v3/queue"):
                    return self._reply({"records": []})
                if self.path.startswith("/api/v3/episode?"):
                    return self._reply([{"id": 101, "episodeFileId": 501,
                                         "seriesId": 76}])
                if self.path.startswith("/api/v3/episodefile/"):
                    return self._reply({"id": 501, "path": "M:\\media\\x.mp4",
                                        "relativePath": "x.mp4", "seriesId": 76,
                                        "seasonNumber": 1})
                if self.path == "/api/v3/series/76":
                    return self._reply({
                        "id": 76, "title": "Popeye",
                        "images": [{"coverType": "poster",
                                    "url": "/MediaCover/76/poster.jpg",
                                    "remoteUrl": "http://127.0.0.1:1/remote.jpg"}]})
                if self.path == "/api/v3/series/77":
                    return self._reply({
                        "id": 77, "title": "Fat Albert",
                        "images": [{"coverType": "poster",
                                    "url": "MediaCover/77/poster.jpg",
                                    "remoteUrl": "http://127.0.0.1:1/remote.jpg"}]})
                if self.path == "/MediaCover/76/poster.jpg":
                    return self._reply({}, 404)  # broken local cover path
                if self.path == "/api/v3/MediaCover/76/poster-250.jpg":
                    if not self._has_key():
                        return self._reply({}, 401)
                    return self._reply(b"\xff\xd8\xff\xe0mediacover76", ctype="image/jpeg")
                if self.path == "/MediaCover/77/poster.jpg":
                    if not self._has_key():
                        return self._reply({}, 401)
                    return self._reply(b"\xff\xd8\xff\xe0relative77", ctype="image/jpeg")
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
class Tweaks3Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.install = Path(cls.tmp.name) / "EncodeAutomation"
        cls.install.mkdir(parents=True)
        cls.stub = StubArr()
        cls.media = cls.install / "media"
        cls.media.mkdir(parents=True)

        def pair(name, ep_id, recorded_mb, status="BelowGate"):
            orig = cls.media / f"{name}.mkv"
            orig.write_bytes(b"x" * 2048)
            out = cls.media / f"{name}.mp4"
            make_mp4(out)
            # Pad to the recorded size: a real placement's
            # OutputKey carries the placed file's true byte size,
            # and the close identity gate checks it.
            recorded = int(recorded_mb * 1048576)
            with out.open("ab") as fh:
                fh.write(b"\0" * max(0, recorded - out.stat().st_size))
            ticks = "638000000000000000"
            return {"OriginalPath": str(orig), "OutputPath": str(out),
                    "OriginalKey": f"{orig}|2048|{ticks}",
                    "OutputKey": f"{out}|{int(recorded_mb * 1048576)}|{ticks}",
                    "PlacedAt": "2026-12-07T14:03:00", "ArrKind": "Sonarr",
                    "EpisodeIds": [ep_id], "MovieId": None, "SeriesId": 76,
                    "SourceQualityName": "WEBDL-480p", "UnmonitorStatus": status,
                    "ReplaceStatus": "Pending", "ReclaimedBytes": 0}

        # Three below-gate pairs with DISTINCT recorded sizes (E03-E05 repro).
        cls.bg1 = pair("Popeye - S1957E03 - Patriotic Popeye", 103, 36.6)
        cls.bg2 = pair("Popeye - S1957E04 - Spree Lunch", 104, 29.6)
        cls.bg3 = pair("Popeye - S1957E05 - Spooky Swabs", 105, 29.6)
        cls.manual = pair("Popeye - S1957E06 - Manual One", 106, 31.2,
                          status="ManualCleanup")
        cls.pending1 = cls.media / "Fat Albert - S01E01 - Lying.avi"
        cls.pending1.write_bytes(b"fake-avi")
        cls.pending2 = cls.media / "Fat Albert - S01E02 - The Runt.avi"
        cls.pending2.write_bytes(b"fake-avi-2")
        cls.flagged = cls.media / "Prehistoric - S01E05.mkv"
        cls.flagged.write_bytes(b"dutch")
        cls.queued = cls.media / "Popeye - S1957E07 - Next One.mkv"
        cls.queued.write_bytes(b"queued-mkv")
        cls.encoding_now = cls.media / "60 Minutes - S59E12.mkv"
        cls.encoding_now.write_bytes(b"encoding")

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
            "Processed": [
                {"Key": "k0", "Path": str(cls.encoding_now),
                 "OutputPath": str(cls.encoding_now), "ProcessedAt": "2026-12-07T13:00:00"},
            ],
            "Retries": [],
            "Flagged": [{"Key": "kf", "Path": str(cls.flagged),
                         "Reason": "Dutch audio; no English audio and no English subtitles.",
                         "FlaggedAt": "2026-12-07T13:41:00"}],
            "CompliantSkips": [],
            "Placements": [cls.bg1, cls.bg2, cls.bg3, cls.manual],
            "RetagDecisions": [], "RetagAlerts": [],
        }
        (cls.install / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        (cls.install / "pending-retag.json").write_text(json.dumps([
            {"Path": str(cls.pending1), "Key": "kp1", "AddedAt": "2026-12-07T13:30:00"},
            {"Path": str(cls.pending2), "Key": "kp2", "AddedAt": "2026-12-07T13:30:00"},
        ]), encoding="utf-8")
        (cls.install / "retag-decisions.json").write_text("[]", encoding="utf-8")
        (cls.install / "encode-automation.log").write_text(
            "[2026-12-07 13:27:48] [INFO] Convertarr version: 9.0.13 (2026-12-07)\n"
            f"[2026-12-07 13:27:48] [INFO] Processing: {cls.encoding_now} (1142.0 MB)\n"
            f'[2026-12-07 13:27:49] [INFO] HandBrake starting: -i "{cls.encoding_now}" -o "temp.tmp" --format av_mp4\n', encoding="utf-8")
        (cls.install / "handbrake-last-run.log").write_text(
            "Encoding: task 1 of 1, 42.50 % (512.34 fps, avg 400.00 fps, ETA 00h 03m 12s)\n", encoding="utf-8")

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
    def req(self, method, path, form=None, cookie=True, raw=False, json_body=None,
            headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs = dict(headers or {})
        body = None
        if form is not None:
            if isinstance(form, list):
                body = urllib.parse.urlencode(form)
            else:
                body = urllib.parse.urlencode(form)
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        if json_body is not None:
            body = json.dumps(json_body)
            hdrs["Content-Type"] = "application/json"
        if cookie and type(self).cookie:
            hdrs["Cookie"] = type(self).cookie
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        set_cookie = resp.getheader("Set-Cookie")
        location = resp.getheader("Location")
        conn.close()
        return resp.status, (data if raw else data.decode("utf-8", errors="replace")), set_cookie, location

    def csrf(self, page="/attention"):
        _, body, _, _ = self.req("GET", page)
        m = re.search(r'name="csrf" value="([0-9a-f]+)"', body)
        return m.group(1) if m else ""

    def attention(self):
        status, body, _, _ = self.req("GET", "/api/attention")
        self.assertEqual(status, 200)
        return json.loads(body)

    # -- setup ---------------------------------------------------------------
    def test_01_login(self):
        status, _, set_cookie, _ = self.req("POST", "/setup", {
            "username": "Admin", "password": "correct horse", "confirm": "correct horse"},
            cookie=False)
        self.assertEqual(status, 303)
        type(self).cookie = set_cookie.split(";")[0]

    # -- item 7: dashboard preview sizes --------------------------------------
    def test_02_dashboard_preview_own_sizes(self):
        # Each below-gate row carries its OWN recorded converted size
        # (live defect: 40.6 MB repeated across E03-E05).
        att = self.attention()
        by_name = {Path(r["original_path"]).name: r for r in att["below_gate"]}
        self.assertEqual(by_name["Popeye - S1957E03 - Patriotic Popeye.mkv"]["output_mb"], 36.6)
        self.assertEqual(by_name["Popeye - S1957E04 - Spree Lunch.mkv"]["output_mb"], 29.6)
        self.assertEqual(by_name["Popeye - S1957E05 - Spooky Swabs.mkv"]["output_mb"], 29.6)
        status, body, _, _ = self.req("GET", "/attention")
        self.assertIn("36.6 MB", body)
        self.assertIn("29.6 MB", body)
        self.assertNotIn("40.6", body)

    # -- item 5/9: attention shape, bulk bar, manual cleanup row ---------------
    def test_03_attention_rows_and_bulk_bar(self):
        att = self.attention()
        below = {r["original_path"] for r in att["below_gate"]}
        self.assertEqual(len(below), 4)  # 3 below-gate + 1 manual-cleanup
        manual_row = [r for r in att["below_gate"]
                      if "Manual One" in r["original_path"]][0]
        self.assertTrue(manual_row["manual_cleanup"])
        status, body, _, _ = self.req("GET", "/attention")
        self.assertIn("Placed — cleanup manual", body)
        self.assertIn("Tag all as English (2)", body)
        bulkbar = body[body.index('<div class="bulkbar">'):body.index("</div>", body.index('<div class="bulkbar">'))]
        self.assertNotIn("(A)", bulkbar)  # bulk label drops the (A); per-row A button keeps its key name
        self.assertIn("Apply Selected Fixes", body)
        self.assertNotIn("Repair Selected", body)

    # -- item 6: Apply Selected Fixes ------------------------------------------
    def test_04_apply_selected_preview_and_execute(self):
        csrf = self.csrf()
        selected = [f"belowgate:{self.bg1['OriginalPath']}",
                    f"retag:{self.pending2}"]
        form = [("csrf", csrf)] + [("selected", s) for s in selected]
        status, body, _, _ = self.req("POST", "/attention/apply-selected", form)
        self.assertEqual(status, 200)
        self.assertIn("Accept best-available", body)
        self.assertIn("Tag as English (Y)", body)
        self.assertIn("Patriotic Popeye", body)
        self.assertIn("The Runt", body)
        # Nothing executed yet.
        self.assertTrue(Path(self.bg1["OriginalPath"]).exists())
        # Execute.
        csrf = self.csrf()
        form = [("csrf", csrf)] + [("selected", s) for s in selected]
        status, _, _, loc = self.req("POST", "/attention/apply-selected-execute", form)
        self.assertEqual(status, 303)
        status, body, _, _ = self.req("GET", loc)
        self.assertIn("Applied 2 fix(es) to 2 selected row(s)", body)
        # Below-gate selected: original DELETED (not merely unmonitored).
        self.assertFalse(Path(self.bg1["OriginalPath"]).exists())
        # Retag selected: decision recorded, row cleared.
        decisions = json.loads((self.install / "retag-decisions.json").read_text(encoding="utf-8"))
        self.assertIn(str(self.pending2), [d["Path"] for d in decisions])
        att = self.attention()
        self.assertNotIn(self.bg1["OriginalPath"],
                         [r["original_path"] for r in att["below_gate"]])
        self.assertNotIn(str(self.pending2), [r["Path"] for r in att["pending"]])

    # -- item 5: close refresh + already closed + relabel + app log -------------
    def test_05_close_all_refresh_and_already_closed(self):
        csrf = self.csrf()
        status, _, _, loc = self.req("POST", "/attention/belowgate-close-all", {"csrf": csrf})
        self.assertEqual(status, 303)
        # Immediate re-render (no navigation trickery): rows already gone.
        att = self.attention()
        self.assertEqual(att["below_gate"], [])
        status, body, _, _ = self.req("GET", loc)
        self.assertIn("Closed:", body)
        # Re-running close-all reports already-closed, not skipped/failed.
        csrf = self.csrf()
        status, _, _, loc = self.req("POST", "/attention/belowgate-close-all", {"csrf": csrf})
        status, body, _, _ = self.req("GET", loc)
        self.assertIn("Already closed", body)
        # Recently Converted relabels closed holds.
        status, body, _, _ = self.req("GET", "/")
        self.assertIn("Closed — original deleted", body)
        # App actions are visible in Logs.
        status, body, _, _ = self.req("GET", "/logs")
        self.assertIn("[APP]", body)
        self.assertIn("Below-gate close summary", body)

    # -- item 10: Up Next mirrors the real queue --------------------------------
    def test_06_up_next_mirrors_queue(self):
        up = self.app.reader.up_next(limit=25)
        paths = [r["path"] for r in up]
        self.assertIn(str(self.pending2), paths)        # decided, unconverted
        self.assertNotIn(str(self.pending1), paths)     # pending, no decision
        self.assertNotIn(str(self.encoding_now), paths)  # currently encoding
        self.assertIn(str(self.queued), paths)          # plain queued file
        decided = [r for r in up if r["path"] == str(self.pending2)][0]
        self.assertTrue(decided["decided"])
        status, body, _, _ = self.req("GET", "/")
        self.assertIn("Decision recorded · queued", body)

    # -- item 11: ETA -------------------------------------------------------------
    def test_07_eta_countdown_and_tbd(self):
        status, body, _, _ = self.req("GET", "/api/status")
        data = json.loads(body)
        self.assertEqual(data["now_encoding"]["eta_seconds"], 192)
        status, body, _, _ = self.req("GET", "/")
        self.assertIn('id="eta-countdown" data-eta-seconds="192"', body)
        self.assertIn(">3:12</span>", body)
        # No ETA in the log yet -> TBD.
        (self.install / "handbrake-last-run.log").write_text("Encoding: task 1 of 1, 1.00 %\n", encoding="utf-8")
        status, body, _, _ = self.req("GET", "/api/status")
        data = json.loads(body)
        self.assertIsNone(data["now_encoding"]["eta_seconds"])
        status, body, _, _ = self.req("GET", "/")
        self.assertIn(">TBD</span>", body)
        # Restore for later tests.
        (self.install / "handbrake-last-run.log").write_text(
            "Encoding: task 1 of 1, 42.50 % (512.34 fps, avg 400.00 fps, ETA 00h 03m 12s)\n", encoding="utf-8")

    # -- item 12: posters -----------------------------------------------------------
    def test_08_poster_mediacover_fallback_and_header(self):
        # Series 76: images[] URL 404s -> /api/v3/MediaCover fallback with key.
        status, data, _, _ = self.req("GET", "/poster/sonarr/76", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"mediacover76", data)
        # Series 77: relative images[] URL (no leading slash) joined + key sent.
        status, data, _, _ = self.req("GET", "/poster/sonarr/77", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"relative77", data)
        # Unknown id: placeholder + debug log line; failure cache capped at 120s.
        status, data, _, _ = self.req("GET", "/poster/sonarr/4242", raw=True)
        self.assertEqual(status, 200)
        debug = (self.install / "v10" / "poster-debug.log").read_text(encoding="utf-8")
        self.assertIn("[POSTER]", debug)
        from convertarr_app import arr_client
        self.assertLessEqual(arr_client.POSTER_RETRY_SECONDS, 120.0)

    # -- item 8: Compliance in Config + findings -------------------------------------
    def test_09_compliance_section_and_findings(self):
        status, _, _, loc = self.req("GET", "/compliance")
        self.assertEqual(status, 303)
        self.assertEqual(loc, "/config?section=Compliance")
        status, body, _, _ = self.req("GET", "/")
        nav = body[body.index('<nav class="nav">'):body.index("</nav>")]
        self.assertNotIn(">Compliance<", nav)
        status, body, _, _ = self.req("GET", "/config?section=Compliance")
        self.assertIn("Format census", body)
        self.assertIn('cfg-nav', body)
        # Run the census: .mkv/.avi files in the watch folder -> findings.
        csrf = self.csrf("/config?section=Compliance")
        status, _, _, loc = self.req("POST", "/compliance/run",
                                     {"csrf": csrf, "check": "format-census"})
        self.assertEqual(status, 303)
        for _ in range(100):
            if not self.app.compliance.running:
                break
            import time as _t; _t.sleep(0.1)
        att = self.attention()
        self.assertTrue(att["compliance"], "census findings must reach Needs Attention")
        status, body, _, _ = self.req("GET", "/api/status")
        counts = json.loads(body)["counts"]
        self.assertEqual(counts["compliance"], len(att["compliance"]))
        self.assertGreaterEqual(counts["needs_attention"], counts["compliance"])
        status, body, _, _ = self.req("GET", "/attention")
        self.assertIn(f"compliance {len(att['compliance'])}", body)
        self.assertIn("Open Compliance", body)
        # Ignore one finding: row clears.
        finding_id = att["compliance"][0]["id"]
        csrf = self.csrf()
        status, _, _, loc = self.req("POST", "/attention/compliance-ignore",
                                     {"csrf": csrf, "finding": finding_id})
        self.assertEqual(status, 303)
        att = self.attention()
        self.assertNotIn(finding_id, [f["id"] for f in att["compliance"]])

    # -- item 1 GUI + 13: wording -------------------------------------------------------
    def test_10_mode_help_and_dyslexic_text(self):
        status, body, _, _ = self.req("GET", "/config?section=General")
        self.assertIn("Full automation. If Quality Gate and language tags are met, "
                      "then original is deleted, and monitor flag is turned off.", body)
        self.assertIn("New file is placed next to the original. Clean up would be manual.", body)
        self.assertIn("Places the new file in a folder you select for later action "
                      "you decide. Full manual mode.", body)
        status, body, _, _ = self.req("GET", "/config?section=Appearance")
        self.assertIn("A Font to help Dyslexic people read a little better.", body)
        # Place saves; blank OutputFolder rejected in Replace too.
        csrf = self.csrf("/config?section=General")
        status, _, _, loc = self.req("POST", "/config/save", {
            "csrf": csrf, "section": "General", "s_Mode": "Place",
            "s_OutputFolder": str(self.install / "converted-out")})
        status, body, _, _ = self.req("GET", loc)
        self.assertIn("Config saved", body)
        cfg = json.loads((self.install / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["Settings"]["Mode"], "Place")
        csrf = self.csrf("/config?section=General")
        status, _, _, loc = self.req("POST", "/config/save", {
            "csrf": csrf, "section": "General", "s_Mode": "Replace",
            "s_OutputFolder": "  "})
        status, body, _, _ = self.req("GET", loc)
        self.assertIn("be blank — Convert only writes there", body)
        cfg = json.loads((self.install / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["Settings"]["Mode"], "Place")

    # -- item 14: Ombi ---------------------------------------------------------------------
    def test_11_ombi_webhook(self):
        # Disabled: refuses.
        status, _, _, _ = self.req("POST", "/webhook/ombi", cookie=False,
                                   json_body={"notificationType": "Test"})
        self.assertEqual(status, 403)
        # Enable from Config.
        csrf = self.csrf("/config?section=Connections")
        status, _, _, loc = self.req("POST", "/config/ombi", {"csrf": csrf, "op": "enable"})
        self.assertEqual(status, 303)
        status, body, _, _ = self.req("GET", "/config?section=Connections")
        self.assertIn("Ombi (requests)", body)
        self.assertIn("/webhook/ombi", body)
        token = self.app.ombi.token
        self.assertTrue(token)
        self.assertIn(token, body)
        # Wrong token rejected.
        status, _, _, _ = self.req("POST", "/webhook/ombi", cookie=False,
                                   json_body={"notificationType": "Test"},
                                   headers={"X-Application-Token": "wrong"})
        self.assertEqual(status, 401)
        # Send-test with header token -> 200.
        status, body, _, _ = self.req("POST", "/webhook/ombi", cookie=False,
                                      json_body={"notificationType": "Test"},
                                      headers={"X-Application-Token": token})
        self.assertEqual(status, 200)
        # Request event via JSON token field.
        status, body, _, _ = self.req("POST", "/webhook/ombi", cookie=False, json_body={
            "applicationToken": token, "notificationType": "Request",
            "subject": "Fat Albert", "mediaType": "tv", "tvdbId": 12345,
            "requestId": 77})
        self.assertEqual(status, 200)
        events = self.app.ombi.events()
        self.assertTrue(any(e["title"] == "Fat Albert" for e in events))
        # Badge on the matching Up Next row.
        up = self.app._enrich_list(self.app.reader.up_next(limit=25))
        fat = [r for r in up if "Fat Albert" in r["path"]]
        self.assertTrue(fat and fat[0].get("requested"))
        status, body, _, _ = self.req("GET", "/")
        self.assertIn("Requested", body)
        # Regenerate invalidates the old token.
        csrf = self.csrf("/config?section=Connections")
        self.req("POST", "/config/ombi", {"csrf": csrf, "op": "regenerate"})
        status, _, _, _ = self.req("POST", "/webhook/ombi", cookie=False,
                                   json_body={"notificationType": "Test"},
                                   headers={"X-Application-Token": token})
        self.assertEqual(status, 401)

    # -- item 9/15: zero-state bulk bar + cache-bust -----------------------------------------
    def test_12_bulk_bar_hidden_at_zero_and_cache_bust(self):
        # Clear everything left: retag pending1 (Y), flagged convert-anyway,
        # compliance findings ignore-all via selected fixes is overkill; use
        # direct actions until total hits zero.
        csrf = self.csrf()
        self.req("POST", "/attention/retag",
                 {"csrf": csrf, "path": str(self.pending1), "answer": "Y"})
        csrf = self.csrf()
        self.req("POST", "/attention/flagged-convert",
                 {"csrf": csrf, "path": str(self.flagged)})
        for _ in range(10):
            att = self.attention()
            if not att["compliance"]:
                break
            csrf = self.csrf()
            self.req("POST", "/attention/compliance-ignore",
                     {"csrf": csrf, "finding": att["compliance"][0]["id"]})
        att = self.attention()
        total = sum(len(att[k]) for k in ("pending", "flagged", "below_gate",
                                          "replace_blocked", "queue_blocked", "compliance"))
        self.assertEqual(total, 0, att)
        status, body, _, _ = self.req("GET", "/attention")
        self.assertIn("0 item(s) total", body)
        self.assertNotIn("Tag all as English", body)
        self.assertNotIn('id="apply-selected-btn"', body)
        self.assertNotIn("Close all below-gate", body)
        # Cache-bust d everywhere.
        status, body, _, _ = self.req("GET", "/")
        self.assertIn("/static/app.css?v=20261209a", body)
        self.assertIn("/static/app.js?v=20261209a", body)


    # -- item 16: cleanup -----------------------------------------------------
    def test_13_stale_temp_sweep(self):
        import os
        import time as _time
        from convertarr_app.server import sweep_stale_encode_temps
        temp_dir = self.install / "temp"
        temp_dir.mkdir(exist_ok=True)
        stale = temp_dir / "Old Show - S01E01.encoding.tmp"
        stale.write_bytes(b"dead encode residue")
        old = _time.time() - 3600
        os.utime(stale, (old, old))
        fresh = temp_dir / "New Show - S01E02.encoding.tmp"
        fresh.write_bytes(b"in progress")
        keep = temp_dir / "60 Minutes - S59E12.encoding.tmp"
        keep.write_bytes(b"currently encoding")
        os.utime(keep, (old, old))  # old mtime, but it is the live encode
        other = temp_dir / "notes.txt"
        other.write_bytes(b"not a temp")
        os.utime(other, (old, old))
        cutoff = _time.time() - 60
        removed = sweep_stale_encode_temps(
            temp_dir, cutoff, {"60 Minutes - S59E12.encoding.tmp"})
        self.assertEqual(removed, ["Old Show - S01E01.encoding.tmp"])
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())   # in-progress: fresh mtime
        self.assertTrue(keep.exists())    # in-progress: now-encoding's temp
        self.assertTrue(other.exists())   # only *.encoding.tmp is eligible
        # App-start sweep: a fresh app instance cleans stale residue and
        # logs it; config/state are untouched.
        stale2 = temp_dir / "Another Dead One.encoding.tmp"
        stale2.write_bytes(b"residue")
        os.utime(stale2, (old, old))
        from convertarr_app.server import ConvertarrApp as _App
        from convertarr_app.supervisor import EncoderSupervisor as _Sup
        sup = _Sup(self.install, command_override=[sys.executable, "-c", "import time; time.sleep(5)"])
        app2 = _App(self.install, supervisor=sup)
        try:
            self.assertFalse(stale2.exists())
            self.assertTrue(keep.exists())
            self.assertTrue((self.install / "config.json").exists())
            self.assertTrue((self.install / "state.json").exists())
            log = (self.install / "v10" / "app-actions.log").read_text(encoding="utf-8")
            self.assertIn("Startup cleanup", log)
        finally:
            sup.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
