"""Patch 11 tests (Convertarr 10.9.0).

Proven defect (Dec 8): compliance check 2 probing (ffprobe per
file, ~37-50/min, visible console flashes) starved the encoder
scan — 32 min with no Found lines while compliance ran; after a
reboot without compliance the scan found imports in ~4 min.

Patch 11: hidden probe spawns (CREATE_NO_WINDOW everywhere the
app launches console tools), parallel probing with findings in
file order, trusted Convertarr-made files skipped by the probe
pass, probing yields while the encoder has pending work (bar
reports the pause; ETA excludes paused time), per-check
"looking for" explanations under the bar and on the cards, the
Needs Attention header counted from the same data the rows
render (Dec 8: "172 files" over an "All clear" body), the
First-Run sidebar reset again, and encoder scan heartbeat lines
(PS harness).

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from convertarr_app import compliance as compliance_mod  # noqa: E402
from convertarr_app import templates  # noqa: E402
from convertarr_app.auth import AppState  # noqa: E402
from convertarr_app.compliance import CHECKS, ComplianceRunner  # noqa: E402
from convertarr_app.server import ConvertarrApp  # noqa: E402
from test_patch8 import FakeAppState, Patch8Base  # noqa: E402
from test_patch9 import dash_status  # noqa: E402

V10 = Path(__file__).resolve().parent.parent


def good_probe():
    return {"streams": [
        {"codec_type": "video", "codec_name": "h264"},
        {"codec_type": "audio", "codec_name": "aac", "channels": 2,
         "tags": {"language": "eng"}},
    ], "format": {"duration": "3600"}}


def bad_probe():
    return {"streams": [
        {"codec_type": "video", "codec_name": "mpeg4"},
        {"codec_type": "audio", "codec_name": "mp3", "channels": 2,
         "tags": {"language": "fra"}},
    ], "format": {"duration": "3600"}}


class HiddenProbes(Patch8Base):
    def test_ffprobe_spawn_is_hidden(self):
        captured = {}

        class FakeProc:
            returncode = 0
            stdout = b'{"streams": [], "format": {}}'

        def fake_run(cmd, **kwargs):
            captured.update(kwargs)
            return FakeProc()

        original = compliance_mod.subprocess.run
        compliance_mod.subprocess.run = fake_run
        try:
            compliance_mod.probe_with_ffprobe("ffprobe", Path("x.mkv"))
        finally:
            compliance_mod.subprocess.run = original
        kwargs = compliance_mod.hidden_subprocess_kwargs()
        if sys.platform == "win32":
            self.assertEqual(captured.get("creationflags"),
                             compliance_mod.subprocess.CREATE_NO_WINDOW)
            self.assertIs(captured.get("stdin"),
                          compliance_mod.subprocess.DEVNULL)
        else:
            # POSIX: no console exists; the kwargs helper is empty
            # and the spawn must not carry a bogus creationflags.
            self.assertEqual(kwargs, {})
            self.assertNotIn("creationflags", captured)

    def test_every_app_console_spawn_is_hidden(self):
        # Static guard: no app-side subprocess.run of a console
        # tool may omit the hidden-window flags (the Dec 8
        # flashing windows came from exactly this omission).
        for name in ("compliance.py", "actions.py", "config_store.py"):
            src = (V10 / "convertarr_app" / name).read_text(encoding="utf-8")
            self.assertIn("CREATE_NO_WINDOW", src, name)
        actions = (V10 / "convertarr_app" / "actions.py").read_text(encoding="utf-8")
        self.assertEqual(actions.count("CREATE_NO_WINDOW"), 2)


class ParallelProbing(Patch8Base):
    def make_files(self, names):
        paths = []
        for n in names:
            p = self.media / n
            p.write_bytes(b"x" * 64)
            paths.append(p)
        return paths

    def test_findings_keep_file_order_under_parallelism(self):
        names = [f"Film {i:02d}.mkv" for i in range(12)]
        paths = self.make_files(names)

        def probe(path):
            # Later files finish first; order must still hold.
            time.sleep(0.02 * (12 - int(path.stem.split()[1])))
            return bad_probe()

        r = ComplianceRunner(self.config, FakeAppState(), reader=self.reader,
                             probe_fn=probe, lister_fn=lambda: paths,
                             probe_workers=6)
        result = r._video_work()
        titles = [f["title"] for f in result["findings"]]
        self.assertEqual(titles, [f"Video not compliant: {n}" for n in names])
        self.assertEqual(result["probed"], 12)
        self.assertEqual(result["noncompliant"], 12)

    def test_probes_actually_overlap(self):
        paths = self.make_files([f"Film {i}.mkv" for i in range(8)])
        lock = threading.Lock()
        state = {"now": 0, "peak": 0}

        def probe(path):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["now"], state["peak"])
            time.sleep(0.15)
            with lock:
                state["now"] -= 1
            return good_probe()

        r = ComplianceRunner(self.config, FakeAppState(), reader=self.reader,
                             probe_fn=probe, lister_fn=lambda: paths,
                             probe_workers=4)
        started = time.time()
        r._probe_many(paths, "video-compliance")
        elapsed = time.time() - started
        self.assertGreaterEqual(state["peak"], 3)
        self.assertLess(elapsed, 0.9)  # serial would take ~1.2s

    def test_trusted_mp4_skipped_without_probe(self):
        trusted = self.media / "Ours.mp4"
        trusted.write_bytes(b"x" * 64)
        foreign = self.media / "Theirs.mp4"
        foreign.write_bytes(b"x" * 64)
        probed_names = []

        def probe(path):
            probed_names.append(path.name)
            return bad_probe()

        state = {"Processed": [], "Retries": [], "Placements": [{
            "OriginalPath": str(self.media / "Ours.mkv"),
            "OutputPath": str(trusted),
            "OutputKey": f"{trusted}|64|1",
            "UnmonitorStatus": "Done",
            "PlacedAt": "2026-12-08T10:00:00",
        }]}
        (self.install / "state.json").write_text(json.dumps(state), encoding="utf-8")
        from convertarr_app.state_reader import StateReader
        reader = StateReader(self.config)
        r = ComplianceRunner(self.config, FakeAppState(), reader=reader,
                             probe_fn=probe,
                             lister_fn=lambda: [trusted, foreign])
        result = r._video_work()
        self.assertEqual(probed_names, ["Theirs.mp4"])
        self.assertEqual(result["trusted_skipped"], 1)
        self.assertIn("verified at placement", result["summary"])


class EncoderPriorityYield(Patch8Base):
    def test_probing_pauses_while_encoder_busy_then_resumes(self):
        paths = []
        for i in range(4):
            p = self.media / f"Film {i}.mkv"
            p.write_bytes(b"x" * 64)
            paths.append(p)
        busy = {"value": True}
        r = ComplianceRunner(self.config, FakeAppState(), reader=self.reader,
                             probe_fn=lambda p: good_probe(),
                             lister_fn=lambda: paths,
                             encoder_busy_fn=lambda: busy["value"],
                             probe_workers=2)
        r._begin_check("video-compliance")
        done = []
        worker = threading.Thread(
            target=lambda: done.append(r._probe_many(paths, "video-compliance")))
        worker.start()
        # While busy: nothing probed, snapshot reports the pause.
        deadline = time.time() + 5
        paused_seen = False
        while time.time() < deadline:
            if r.progress_snapshot()["paused"]:
                paused_seen = True
                break
            time.sleep(0.05)
        self.assertTrue(paused_seen, "bar never reported the encoder-priority pause")
        self.assertEqual(done, [])
        busy["value"] = False
        worker.join(timeout=10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(done[0]), 4)
        self.assertFalse(r.progress_snapshot()["paused"])
        self.assertGreater(r._paused_total, 0)

    def test_eta_excludes_paused_time(self):
        r = ComplianceRunner(self.config, FakeAppState(), reader=self.reader)
        r._begin_check("video-compliance")
        r._check_started_at = time.time() - 200.0
        r._paused_total = 100.0  # half the wall time was paused
        r._set_progress("video-compliance", 50, 200)
        snap = r.progress_snapshot()
        self.assertAlmostEqual(snap["elapsed_seconds"], 200.0, delta=2.0)
        # Rate from active time (100s for 50) -> 150 left ~= 300s,
        # not the 600s the raw wall clock would claim.
        self.assertAlmostEqual(snap["eta_seconds"], 300.0, delta=15.0)

    def test_busy_fn_failure_never_blocks_probing(self):
        def boom():
            raise RuntimeError("reader down")

        r = ComplianceRunner(self.config, FakeAppState(), reader=self.reader,
                             encoder_busy_fn=boom)
        self.assertFalse(r._encoder_busy())


class CheckExplanations(Patch8Base):
    def test_every_check_has_plain_language_looking_for(self):
        for check in CHECKS:
            self.assertTrue(check.get("looking_for"), check["id"])

    def test_snapshot_carries_why(self):
        r = ComplianceRunner(self.config, FakeAppState(), reader=self.reader)
        r._begin_check("video-compliance")
        snap = r.progress_snapshot()
        self.assertIn("conversion profile", snap["why"])

    def test_bar_renders_why_and_paused(self):
        r = ComplianceRunner(self.config, FakeAppState(), reader=self.reader)
        r._begin_check("surround-audit")
        r._paused = True
        r._set_progress("surround-audit", 10, 100)
        card = templates.compliance_progress_card_html(r.progress_snapshot())
        self.assertIn('id="compliance-progress-why"', card)
        self.assertIn("Looking for:", card)
        self.assertIn("5.1", card)
        self.assertIn('id="compliance-progress-paused"', card)
        self.assertIn("encoder has priority", card)

    def test_compliance_cards_render_looking_for(self):
        html = templates.compliance_section_html({}, None, "csrf")
        self.assertEqual(html.count("Looking for:"), len(CHECKS))

    def test_app_js_updates_why_and_paused(self):
        js = (V10 / "convertarr_app" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("compliance-progress-why", js)
        self.assertIn("compliance-progress-paused", js)
        self.assertIn("comp.why", js)
        self.assertIn("comp.paused", js)


class NeedsAttentionCounts(Patch8Base):
    def test_dashboard_header_counted_from_rendered_rows(self):
        # The Dec 8 defect: status counts said 172 while the rows
        # rendered "All clear". The header now counts the rows.
        status = dash_status(None)
        status["counts"]["needs_attention"] = 172
        empty = {"pending": [], "flagged": [], "below_gate": [],
                 "replace_blocked": [], "queue_blocked": [], "compliance": []}
        html = templates.dashboard_page(status, empty, [], [], "csrf")
        self.assertIn('id="attention-count">0 files', html)
        self.assertIn("All clear", html)
        self.assertIn("card allclear", html)

    def test_dashboard_header_counts_compliance_rows(self):
        status = dash_status(None)
        status["counts"]["needs_attention"] = 0
        attn = {"pending": [], "flagged": [], "below_gate": [],
                "replace_blocked": [], "queue_blocked": [],
                "compliance": [
                    {"id": "video-compliance:1", "title": "Video not compliant: A.mkv",
                     "detail": "x", "fix": "requeue", "path": "A.mkv"},
                    {"id": "video-compliance:2", "title": "Video not compliant: B.mkv",
                     "detail": "x", "fix": "requeue", "path": "B.mkv"},
                ]}
        html = templates.dashboard_page(status, attn, [], [], "csrf")
        self.assertIn('id="attention-count">2 files', html)
        self.assertNotIn("All clear", html)
        self.assertIn("card alert", html)

    def test_status_counts_exclude_ignored_below_gate(self):
        original = self.media / "Held.mkv"
        output = self.media / "Held.mp4"
        original.write_bytes(b"x" * 100)
        output.write_bytes(b"y" * 90)
        state = {"Processed": [], "Retries": [], "Placements": [{
            "OriginalPath": str(original),
            "OutputPath": str(output),
            "OriginalKey": f"{original}|100|1",
            "OutputKey": f"{output}|90|1",
            "UnmonitorStatus": "BelowGate",
            "PlacedAt": "2026-12-08T10:00:00",
        }]}
        (self.install / "state.json").write_text(json.dumps(state), encoding="utf-8")
        # Patch 14: fixtures model a post-reset install;
        # the one-time attention reset already fired.
        _as = self.install / "v10" / "app_state.json"
        _as.parent.mkdir(parents=True, exist_ok=True)
        _d = json.loads(_as.read_text(encoding="utf-8")) if _as.exists() else {}
        _d["attention_reset_patch14"] = "10.11.0"
        _as.write_text(json.dumps(_d), encoding="utf-8")
        app = ConvertarrApp(self.install)
        self.assertEqual(app.status()["counts"]["needs_attention"], 1)
        app.app_state.set("belowgate_ignored", {str(original): True})
        counts = app.status()["counts"]
        self.assertEqual(counts["below_gate"], 0)
        self.assertEqual(counts["needs_attention"], 0)
        self.assertEqual(app.attention_data()["below_gate"], [])


class UpNextPoster(Patch8Base):
    """Dec 8 live defect: an One Piece episode in Up Next showed
    initials. Two gaps: folder "One Piece (1999)" never matched
    Sonarr's "One Piece" catalog folder, and the poll signature
    ignored poster identity so a late resolution never
    re-rendered the row."""

    def make_arr(self, series):
        from convertarr_app.arr_client import ArrClient
        arr = ArrClient(self.config, self.install / "posters")
        arr._series_cache = series
        arr._movie_cache = []
        arr._catalog_fetched_at = {"Sonarr": time.monotonic(),
                                   "Radarr": time.monotonic()}
        arr.configured = lambda kind: kind == "Sonarr"
        return arr

    def test_year_suffixed_folder_resolves(self):
        arr = self.make_arr([{
            "id": 4242, "title": "One Piece",
            "path": "\\\\NAS\\Media\\Kids_TV\\One Piece",
        }])
        resolved = arr.resolve_by_path(
            "M:\\Kids_TV\\One Piece (1999)\\Season 23\\"
            "One Piece - S23E01 - Episode.mkv")
        self.assertEqual(resolved["kind"], "Sonarr")
        self.assertEqual(resolved["series_id"], 4242)

    def test_title_fallback_resolves(self):
        arr = self.make_arr([{
            "id": 77, "title": "One Piece",
            "path": "D:\\Elsewhere\\Totally Different Root",
        }])
        resolved = arr.resolve_by_path(
            "M:\\Kids_TV\\One Piece (1999)\\Season 01\\ep.mkv")
        self.assertEqual(resolved["series_id"], 77)

    def test_up_next_row_renders_poster_with_identity(self):
        status = dash_status(None)
        up = [{"path": "M:\\Kids_TV\\One Piece (1999)\\Season 23\\ep.mkv",
               "name": "One Piece - S23E01.mkv", "size_mb": 900,
               "arr_kind": "Sonarr", "series_id": 4242}]
        html = templates.dashboard_page(status, {"pending": [], "flagged": [],
            "below_gate": [], "replace_blocked": [], "queue_blocked": [],
            "compliance": []}, up, [], "csrf")
        self.assertIn("/poster/sonarr/4242", html)

    def test_missing_artwork_falls_back_to_initials(self):
        status = dash_status(None)
        up = [{"path": "M:\\Kids_TV\\Unknown Show\\ep.mkv",
               "name": "Unknown Show - S01E01.mkv", "size_mb": 900}]
        html = templates.dashboard_page(status, {"pending": [], "flagged": [],
            "below_gate": [], "replace_blocked": [], "queue_blocked": [],
            "compliance": []}, up, [], "csrf")
        self.assertNotIn("/poster/", html)
        self.assertIn('<div class="thumb">US</div>', html)

    def test_poll_signature_carries_poster_identity(self):
        js = (V10 / "convertarr_app" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("u.arr_kind", js)
        self.assertIn("u.series_id || u.movie_id", js)
        self.assertIn("img.onerror", js)

    def test_enrich_poster_resolves_up_next_entry(self):
        app = ConvertarrApp(self.install)
        app.arr = self.make_arr([{
            "id": 4242, "title": "One Piece",
            "path": "\\\\NAS\\Media\\Kids_TV\\One Piece",
        }])
        entry = {"path": "M:\\Kids_TV\\One Piece (1999)\\Season 23\\ep.mkv",
                 "name": "ep.mkv"}
        enriched = app._enrich_list([entry])[0]
        self.assertEqual(enriched["arr_kind"], "Sonarr")
        self.assertEqual(enriched["series_id"], 4242)


class FirstRunResetPatch11(Patch8Base):
    def shell_nav(self, app):
        return templates.shell(
            "T", "", active="dashboard", status=app.status(),
            appearance=app.appearance(), csrf="csrf")

    def test_one_time_patch11_reset_fires_once(self):
        state = AppState(self.install / "v10" / "app_state.json")
        state.set("setup_completed", True)
        state.set("setup_reset_patch9", "10.6.0")
        state.set("setup_reset_patch10", "10.7.0")
        app = ConvertarrApp(self.install)
        self.assertFalse(app.app_state.get("setup_completed"))
        self.assertEqual(app.app_state.get("setup_reset_patch11"), "10.8.0")
        self.assertIn("First-Run Setup", self.shell_nav(app))
        app.app_state.set("setup_completed", True)
        app2 = ConvertarrApp(self.install)
        self.assertTrue(app2.app_state.get("setup_completed"))
        self.assertNotIn("First-Run Setup", self.shell_nav(app2))

    def test_version(self):
        self.assertEqual(templates.VERSION, "10.12.0")


if __name__ == "__main__":
    unittest.main()
