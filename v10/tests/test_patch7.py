"""Patch 7 tests (Convertarr 10.5.0, app side).

Covers: true Pause/Resume supervisor state machine (pause writes
the control file, the encoder process keeps running with the same
PID, status reads Paused while running; resume clears the control
and never restarts; stop clears the pause switch); Paused progress
in the state reader (fresh Paused progress -> Paused pill + paused
encoding dict; /api/status payload carries up_next + queue
snapshot); live queue visibility (a snapshot rewritten mid-test is
reflected by the next reader call — the join acceptance at app
level); compliance engines 2-7 on synthetic fixtures with injected
probe/lister (video violations, surround counts + kept-original
finding, subtitle non-SRT, remnant classes with age gates, arr
buckets, A/V sync thresholds); compliance fixes (requeue funnel
file written + deduped, subtitle standardize with real ffmpeg +
refusals, remnant delete re-validation); Apple touch icon +
manifest assets and head links; icon/manifest routes over HTTP.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from convertarr_app import templates  # noqa: E402
from convertarr_app.actions import Actions  # noqa: E402
from convertarr_app.compliance import ComplianceRunner  # noqa: E402
from convertarr_app.config_store import ConfigStore  # noqa: E402
from convertarr_app.state_reader import StateReader  # noqa: E402
from convertarr_app.supervisor import EncoderSupervisor  # noqa: E402

V10 = Path(__file__).resolve().parent.parent
STATIC = V10 / "convertarr_app" / "static"


def png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", path
    w, h = struct.unpack(">II", data[16:24])
    return w, h


class FakeAppState:
    def __init__(self):
        self._data = {}

    def get(self, key, default=None):
        return self._data.get(key, default)

    def set(self, key, value):
        self._data[key] = value


def probe_for(specs: dict):
    """specs: filename -> probe dict (ffprobe-shaped)."""
    def probe(path):
        return specs.get(Path(path).name)
    return probe


def streams(video_codec="h264", audios=(("aac", 2, "eng"),), subs=(),
            vdur=100.0, adur=100.0, astart=0.0):
    out = [{"codec_type": "video", "codec_name": video_codec,
            "duration": str(vdur), "start_time": "0.0",
            "width": 1920, "height": 1080}]
    for codec, ch, lang in audios:
        out.append({"codec_type": "audio", "codec_name": codec,
                    "channels": ch, "duration": str(adur),
                    "start_time": str(astart),
                    "tags": {"language": lang}})
    for codec, lang in subs:
        out.append({"codec_type": "subtitle", "codec_name": codec,
                    "tags": {"language": lang}})
    return {"streams": out, "format": {"duration": str(vdur)}}


class Patch7Base(unittest.TestCase):
    def setUp(self):
        # ignore_cleanup_errors is only a backstop for Windows
        # handle lag; the real teardown contract is below —
        # every spawned supervisor is stopped (tree-killed and
        # waited on) BEFORE the temp tree is removed, because
        # Windows refuses to delete a directory a live process
        # holds (WinError 32). addCleanup(sup.stop) cannot do
        # this job: unittest runs cleanups after tearDown.
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._supervisors = []
        self.install = Path(self.tmp.name) / "EncodeAutomation"
        self.install.mkdir(parents=True)
        self.media = self.install / "media"
        self.media.mkdir(parents=True)
        cfg = {
            "Settings": {
                "WatchFolders": [str(self.media)],
                "StateFile": str(self.install / "state.json"),
                "LogFile": str(self.install / "encode.log"),
                "ModeMigration": "10.5.0",
            },
            "Secrets": {},
        }
        (self.install / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        (self.install / "state.json").write_text(json.dumps(
            {"Processed": [], "Placements": [], "Retries": []}), encoding="utf-8")
        self.config = ConfigStore(self.install)
        self.app_state = FakeAppState()
        self.reader = StateReader(self.config)

    def tearDown(self):
        # Stop spawned encoders first: sup.stop() tree-kills and
        # waits for exit, releasing the install dir so the temp
        # cleanup below can remove it on Windows too.
        for sup in self._supervisors:
            try:
                sup.stop()
            except Exception:
                pass
        self._supervisors = []
        self.tmp.cleanup()

    def make_supervisor(self, **kwargs):
        sup = EncoderSupervisor(self.install, autostart=False, **kwargs)
        self._supervisors.append(sup)
        return sup

    def touch(self, name, size=1000, age_seconds=0):
        p = self.media / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
        if age_seconds:
            t = time.time() - age_seconds
            os.utime(p, (t, t))
        return p

    def placement(self, name, unmonitor="BelowGate", replace="Pending"):
        orig = self.media / f"{name}.mkv"
        out = self.media / f"{name}.mp4"
        return {"OriginalPath": str(orig), "OutputPath": str(out),
                "OriginalKey": f"{orig}|1000|638000000000000000",
                "OutputKey": f"{out}|1000|638000000000000000",
                "PlacedAt": "2026-12-07T14:03:00", "ArrKind": "Sonarr",
                "EpisodeIds": [1], "MovieId": None, "SeriesId": 76,
                "SourceQualityName": "WEBDL-480p",
                "UnmonitorStatus": unmonitor,
                "ReplaceStatus": replace, "ReclaimedBytes": 0}

    def write_state(self, placements):
        (self.install / "state.json").write_text(json.dumps(
            {"Processed": [], "Retries": [], "Placements": placements}), encoding="utf-8")

    def runner(self, specs=None, lister=None):
        return ComplianceRunner(
            self.config, self.app_state, reader=self.reader,
            probe_fn=probe_for(specs or {}),
            lister_fn=lister)


class PauseMachineTest(Patch7Base):
    def test_pause_resume_never_restarts(self):
        sup = self.make_supervisor(
            command_override=[sys.executable, "-c",
                              "import time; time.sleep(30)"])
        self.assertTrue(sup.start()["ok"])
        pid = sup.status()["pid"]
        self.assertTrue(pid)
        self.assertFalse(sup.status()["paused"])

        out = sup.pause()
        self.assertTrue(out["ok"])
        st = sup.status()
        self.assertTrue(st["running"], "pause must not stop the encoder")
        self.assertTrue(st["paused"], "paused must read true while running")
        self.assertEqual(st["pid"], pid)
        control = json.loads(
            (self.install / "encoder-pause.json").read_text(encoding="utf-8"))
        self.assertTrue(control["Paused"])

        out = sup.resume()
        self.assertTrue(out["ok"])
        st = sup.status()
        self.assertTrue(st["running"])
        self.assertFalse(st["paused"])
        self.assertEqual(st["pid"], pid, "resume must not restart")
        control = json.loads(
            (self.install / "encoder-pause.json").read_text(encoding="utf-8"))
        self.assertFalse(control["Paused"])

    def test_stop_clears_pause_and_pause_while_stopped(self):
        sup = self.make_supervisor(
            command_override=[sys.executable, "-c",
                              "import time; time.sleep(30)"])
        sup.pause()  # stopped: records state, inhibits start
        self.assertTrue(sup.status()["paused"])
        self.assertFalse(sup.status()["running"])
        out = sup.resume()  # resume starts a stopped encoder
        self.assertTrue(out["ok"])
        self.assertTrue(sup.status()["running"])
        sup.pause()
        sup.stop()
        self.assertFalse(sup.status()["paused"],
                         "stop clears the pause switch")
        self.assertFalse(sup.status()["running"])


class PausedProgressTest(Patch7Base):
    def write_progress(self, state="Paused", age=0):
        payload = {
            "State": state, "Path": str(self.media / "Show S01E01.mp4"),
            "Percent": 48.2, "EtaSeconds": 600,
            "UpdatedAt": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age)),
        }
        (self.install / "encoding-progress.json").write_text(
            json.dumps(payload), encoding="utf-8")

    def test_paused_progress_reads_paused(self):
        self.touch("Show S01E01.mp4")
        self.write_progress()
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc)
        self.assertTrue(enc["paused"])
        self.assertEqual(enc["progress"], 48.2)
        summary = self.reader.status_summary(
            {"running": True, "paused": True})
        self.assertEqual(summary["pill"], "Paused")
        self.assertIn("up_next", summary)
        self.assertIn("queue_snapshot", summary)

    def test_live_snapshot_join_visibility(self):
        # Snapshot v1: one file queued. Then the encoder joins a
        # second file (snapshot rewritten mid-batch); the next
        # reader call must show it — no restart, no manual refresh
        # at the data layer.
        a = self.touch("A S01E01.mp4")

        def entry(p):
            return {"Path": str(p), "Name": p.name, "SizeBytes": 1000,
                    "Tier": "", "Decided": False, "Status": "Queued"}

        snap = {"UpdatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                           time.gmtime()),
                "BatchStartedAt": "2026-12-07T18:00:00Z",
                "Entries": [entry(a)]}
        (self.install / "queue.json").write_text(json.dumps(snap), encoding="utf-8")
        paths = [e["path"] for e in self.reader.up_next()]
        self.assertEqual(paths, [str(a)])
        # B lands mid-batch; the encoder joins it and rewrites the
        # snapshot. The next read must show it.
        b = self.touch("B S01E01.mp4")
        snap["Entries"].append(entry(b))
        (self.install / "queue.json").write_text(json.dumps(snap), encoding="utf-8")
        paths = [e["path"] for e in self.reader.up_next()]
        self.assertEqual(paths, [str(a), str(b)])


class UpNextCompletenessTest(Patch7Base):
    """the Dec 2026 ruling: Up Next shows up to 10 items.

    Live defect: a 10-file batch listed only 5 entries — Wick Is
    Pain (re-queued) and two standard files were in the batch but
    invisible. The snapshot is the encoder's queue truth; the app
    must list the whole remainder (cap 10) and name any overflow.
    """

    def write_snapshot(self, paths, encoding=None):
        entries = []
        for p in paths:
            entries.append({
                "Path": str(p), "Name": p.name, "SizeBytes": 1000,
                "Tier": "", "Decided": False,
                "Status": "Encoding" if p == encoding else "Queued"})
        snap = {"UpdatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                           time.gmtime()),
                "BatchStartedAt": "2026-12-07T20:28:54Z",
                "Count": len(entries), "Entries": entries}
        (self.install / "queue.json").write_text(json.dumps(snap), encoding="utf-8")

    def test_ten_file_batch_lists_all_remainder(self):
        files = [self.touch(f"Movie {i:02d}.mkv") for i in range(10)]
        self.write_snapshot(files, encoding=files[0])
        rows = self.reader.up_next()
        self.assertEqual([r["path"] for r in rows],
                         [str(p) for p in files[1:]],
                         "every queued remainder entry is listed")
        self.assertEqual(self.reader.up_next_overflow(), 0)
        info = self.reader.queue_snapshot_info()
        self.assertEqual(info["count"], len(rows),
                         "snapshot count equals listed entries")

    def test_requeued_file_not_filtered(self):
        # Wick Is Pain case: the re-queued file still has state
        # traces (a placement whose output is its .mp4, processed
        # history) — the snapshot entry must still list.
        wick = self.touch("Wick Is Pain (2025).mkv")
        other = self.touch("Other (2013).mkv")
        state = {"Processed": [{"Path": str(wick)}],
                 "Retries": [],
                 "Placements": [self.placement("Wick Is Pain (2025)")]}
        (self.install / "state.json").write_text(json.dumps(state), encoding="utf-8")
        self.write_snapshot([other, wick])
        paths = [r["path"] for r in self.reader.up_next()]
        self.assertIn(str(wick), paths,
                      "re-queued snapshot entry must not be filtered")

    def test_overflow_named_beyond_ten(self):
        files = [self.touch(f"Show {i:02d}.mkv") for i in range(13)]
        self.write_snapshot(files)
        rows = self.reader.up_next()
        self.assertEqual(len(rows), 10)
        self.assertEqual(self.reader.up_next_overflow(), 3)
        info = self.reader.queue_snapshot_info()
        self.assertEqual(info["count"], 10)
        self.assertEqual(info["overflow"], 3)
        summary = self.reader.status_summary({"running": True})
        self.assertEqual(summary["up_next_overflow"], 3)
        page = templates.queue_page(rows, self.reader.history(), "csrf",
                                    info, up_overflow=3)
        self.assertIn("+3 more queued", page)
        dash = templates.dashboard_page(summary, {"pending": [],
                                                  "flagged": [],
                                                  "below_gate": [],
                                                  "replace_blocked": [],
                                                  "queue_blocked": [],
                                                  "compliance": []},
                                        rows, [], "csrf", up_overflow=3)
        self.assertIn("+3 more queued", dash)


class VideoEngineTest(Patch7Base):
    def run_video(self, specs):
        r = self.runner(specs)
        result = r._video_work()
        return result

    def test_clean_file_no_findings(self):
        # Patch 8: compliant means Convertarr-made — Good.mp4
        # is a placement output, so it is trusted and clean.
        self.touch("Good.mp4")
        self.write_state([self.placement("Good", unmonitor="Done",
                                         replace="Deleted")])
        self.reader = StateReader(self.config)
        result = self.run_video({"Good.mp4": streams()})
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["noncompliant"], 0)
        self.assertTrue(result["clean"])

    def test_violations_flagged_with_requeue_fix(self):
        self.touch("BadCodec.mp4")
        self.touch("Foreign.mp4")
        self.touch("NoAac.mp4")
        self.touch("Old.avi")
        result = self.run_video({
            "BadCodec.mp4": streams(video_codec="mpeg4"),
            "Foreign.mp4": streams(audios=(("aac", 2, "jpn"),)),
            "NoAac.mp4": streams(audios=(("ac3", 6, "eng"),)),
            "Old.avi": streams(),
        })
        fixes = {Path(f["path"]).name: f["fix"]
                 for f in result["findings"]}
        self.assertEqual(fixes.get("BadCodec.mp4"), "requeue")
        self.assertEqual(fixes.get("Foreign.mp4"), "requeue")
        self.assertEqual(fixes.get("NoAac.mp4"), "requeue")
        self.assertEqual(fixes.get("Old.avi"), "requeue")


class SurroundEngineTest(Patch7Base):
    def test_counts_and_kept_original_finding(self):
        self.touch("WithSurround.mp4")
        self.touch("Plain.mp4")
        self.touch("KeptOrig.mp4")
        self.touch("KeptOrig.mkv")
        self.write_state([self.placement("KeptOrig")])
        r = self.runner({
            "WithSurround.mp4": streams(
                audios=(("aac", 2, "eng"), ("eac3", 6, "eng"))),
            "Plain.mp4": streams(),
            "KeptOrig.mp4": streams(),
        })
        result = r._surround_work()
        self.assertEqual(result["with_surround"], 1)
        self.assertEqual(result["aac_only"], 2)
        flagged = [f["path"] for f in result["findings"]]
        self.assertEqual(flagged, [str(self.media / "KeptOrig.mp4")],
                         "only the kept-original output is fixable")
        self.assertEqual(result["findings"][0]["fix"], "requeue")


class SubtitleEngineTest(Patch7Base):
    def test_non_srt_flagged_srt_clean(self):
        self.touch("Movie.mp4")
        self.touch("Movie.ass")
        self.touch("Movie.en.srt")
        self.touch("Other.vtt")
        r = self.runner()
        result = r._subtitle_work()
        flagged = sorted(Path(f["path"]).name for f in result["findings"])
        self.assertEqual(flagged, ["Movie.ass", "Other.vtt"])
        self.assertTrue(all(f["fix"] == "subtitle-standardize"
                            for f in result["findings"]))


class RemnantEngineTest(Patch7Base):
    def test_classes_and_age_gates(self):
        self.touch("Show.nfo-orig")
        self.touch("Show.encoding.tmp", age_seconds=7200)
        self.touch("Fresh.encoding.tmp", age_seconds=60)
        self.touch("Old.part", age_seconds=90000)
        self.touch("Fresh.part", age_seconds=60)
        self.touch("Zero.mp4", size=0)
        self.touch("Good.mp4")
        r = self.runner()
        result = r._remnant_work()
        flagged = sorted(Path(f["path"]).name for f in result["findings"])
        self.assertEqual(flagged, ["Old.part", "Show.encoding.tmp",
                                   "Show.nfo-orig", "Zero.mp4"])
        for f in result["findings"]:
            self.assertEqual(f["fix"], "remnant-delete")
            self.assertIn("size", f)
            self.assertIn("mtime", f)


class ArrAuditEngineTest(Patch7Base):
    def test_replace_blocked_becomes_panel_finding(self):
        orig = self.touch("Blocked.mkv")
        out = self.touch("Blocked.mp4")
        self.write_state([self.placement("Blocked", unmonitor="Placed", replace="Blocked")])
        r = self.runner()
        result = r._arr_audit_work()
        self.assertEqual(result["status"], "done")
        self.assertIn("buckets", result)
        panel = [f for f in result["findings"] if f["fix"] == "panel"]
        self.assertTrue(panel, "replace-blocked pair needs a panel row")


class AvSyncEngineTest(Patch7Base):
    def test_thresholds(self):
        self.touch("InSync.mp4")
        self.touch("Drift.mp4")
        self.touch("Offset.mp4")
        self.write_state([
            self.placement(n[:-4], unmonitor="Done", replace="Done")
            for n in ("InSync.mp4", "Drift.mp4", "Offset.mp4")])
        r = self.runner({
            "InSync.mp4": streams(vdur=100.0, adur=100.2),
            "Drift.mp4": streams(vdur=100.0, adur=103.0),
            "Offset.mp4": streams(vdur=100.0, adur=100.0, astart=1.2),
        })
        result = r._av_sync_work()
        flagged = sorted(Path(f["path"]).name for f in result["findings"])
        self.assertEqual(flagged, ["Drift.mp4", "Offset.mp4"])
        self.assertTrue(all(f["fix"] == "ignore"
                            for f in result["findings"]),
                        "A/V sync is report-only while the verdict is open")


class ComplianceFixTest(Patch7Base):
    def actions_with(self, findings):
        self.app_state.set("compliance_results", {
            "video-compliance": {"status": "done", "findings": findings}})
        runner = ComplianceRunner(self.config, self.app_state,
                                  reader=self.reader)
        actions = Actions(self.config, self.reader, None, self.app_state)
        actions.compliance = runner
        return actions

    def test_requeue_funnel_written_and_deduped(self):
        target = self.touch("Bad.mp4")
        actions = self.actions_with([{
            "id": "video:bad", "title": "t", "detail": "d",
            "fix": "requeue", "path": str(target)}])
        out = actions.compliance_fix("video:bad")
        self.assertTrue(out["ok"], out)
        funnel = self.install / "requeue-requests.json"
        data = json.loads(funnel.read_text(encoding="utf-8"))
        self.assertEqual([r["Path"] for r in data], [str(target)])
        out = actions.compliance_fix("video:bad")
        self.assertTrue(out["ok"])
        data = json.loads(funnel.read_text(encoding="utf-8"))
        self.assertEqual(len(data), 1, "requeue requests dedupe")

    def test_requeue_refuses_outside_watch_folders(self):
        outside = Path(self.tmp.name) / "outside.mp4"
        outside.write_bytes(b"x")
        actions = self.actions_with([{
            "id": "video:out", "title": "t", "detail": "d",
            "fix": "requeue", "path": str(outside)}])
        out = actions.compliance_fix("video:out")
        self.assertFalse(out["ok"])
        self.assertFalse((self.install / "requeue-requests.json").exists())

    def test_remnant_delete_revalidates(self):
        target = self.touch("Old.part", age_seconds=90000)
        st = target.stat()
        actions = self.actions_with([{
            "id": "remnant:old", "title": "t", "detail": "d",
            "fix": "remnant-delete", "path": str(target),
            "size": st.st_size, "mtime": st.st_mtime}])
        # File changed since the finding: refuse.
        target.write_bytes(b"y" * (st.st_size + 5))
        out = actions.compliance_fix("remnant:old")
        self.assertFalse(out["ok"])
        self.assertTrue(target.exists())
        # Restore the exact finding state: delete proceeds.
        target.write_bytes(b"x" * st.st_size)
        os.utime(target, (st.st_mtime, st.st_mtime))
        out = actions.compliance_fix("remnant:old")
        self.assertTrue(out["ok"], out)
        self.assertFalse(target.exists())

    def test_remnant_refuses_unapproved_class(self):
        target = self.touch("Movie.mp4")
        st = target.stat()
        actions = self.actions_with([{
            "id": "remnant:bad", "title": "t", "detail": "d",
            "fix": "remnant-delete", "path": str(target),
            "size": st.st_size, "mtime": st.st_mtime}])
        out = actions.compliance_fix("remnant:bad")
        self.assertFalse(out["ok"])
        self.assertTrue(target.exists())

    @unittest.skipUnless(
        shutil.which("ffmpeg") is not None,
        "ffmpeg required")
    def test_subtitle_standardize_replaces_original(self):
        target = self.media / "Movie.vtt"
        target.write_text(
            "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nHello world\n", encoding="utf-8")
        actions = self.actions_with([{
            "id": "sub:movie", "title": "t", "detail": "d",
            "fix": "subtitle-standardize", "path": str(target)}])
        out = actions.compliance_fix("sub:movie")
        self.assertTrue(out["ok"], out)
        srt = self.media / "Movie.srt"
        self.assertTrue(srt.exists())
        self.assertIn("-->", srt.read_text(encoding="utf-8"))
        self.assertIn("Hello world", srt.read_text(encoding="utf-8"))
        self.assertFalse(target.exists(), "original replaced, no backup")
        # Second run: target .srt exists -> refuse, nothing deleted.
        target.write_text("junk", encoding="utf-8")
        out = actions.compliance_fix("sub:movie")
        self.assertFalse(out["ok"])
        self.assertTrue(target.exists())


class IconManifestTest(Patch7Base):
    def test_icon_assets_dimensions(self):
        self.assertEqual(png_size(STATIC / "apple-touch-icon.png"), (180, 180))
        self.assertEqual(png_size(STATIC / "icon-192.png"), (192, 192))
        self.assertEqual(png_size(STATIC / "icon-512.png"), (512, 512))
        # Opaque corner (iOS renders transparency black).
        from convertarr_app.icon import render_png
        data = render_png(180)
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")

    def test_manifest(self):
        manifest = json.loads((STATIC / "manifest.webmanifest").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "Convertarr")
        sizes = {i["sizes"] for i in manifest["icons"]}
        self.assertIn("192x192", sizes)
        self.assertIn("512x512", sizes)
        self.assertIn("theme_color", manifest)

    def test_head_links_in_shell_and_login(self):
        status = {"counts": {}, "pill": "Idle", "encoder": {}}
        for html in (templates.shell("T", "", active="dashboard",
                                     status=status, appearance={},
                                     csrf="csrf"),
                     templates.login_page()):
            self.assertIn('rel="apple-touch-icon"', html)
            self.assertIn("/apple-touch-icon.png", html)
            self.assertIn('rel="manifest"', html)
            self.assertIn('name="theme-color"', html)

    def test_version_and_cache_bust(self):
        self.assertEqual(templates.VERSION, "10.12.0")
        html = templates.shell("T", "", active="dashboard",
                               status={"counts": {}, "pill": "Idle",
                                       "encoder": {}},
                               appearance={}, csrf="csrf")
        self.assertIn("/static/app.js?v=20261209a", html)


class IconRouteTest(Patch7Base):
    """Root icon routes over real HTTP (iOS fetches them directly)."""

    def test_icon_and_manifest_routes(self):
        import http.client
        import threading
        from convertarr_app.server import ConvertarrApp, serve
        app = ConvertarrApp(self.install)
        httpd = serve(app, host="127.0.0.1", port=0)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            def get(path):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", path)
                resp = conn.getresponse()
                data = resp.read()
                ctype = resp.getheader("Content-Type") or ""
                conn.close()
                return resp.status, ctype, data
            status, ctype, data = get("/apple-touch-icon.png")
            self.assertEqual(status, 200)
            self.assertIn("image/png", ctype)
            self.assertEqual(struct.unpack(">II", data[16:24]), (180, 180))
            status, ctype, data = get("/manifest.webmanifest")
            self.assertEqual(status, 200)
            self.assertIn("manifest+json", ctype)
            manifest = json.loads(data)
            self.assertEqual(manifest["short_name"], "Convertarr")
            status, ctype, data = get("/static/icon-512.png")
            self.assertEqual(status, 200)
            self.assertEqual(struct.unpack(">II", data[16:24]), (512, 512))
        finally:
            httpd.shutdown()
            app.supervisor.stop()


if __name__ == "__main__":
    unittest.main()
