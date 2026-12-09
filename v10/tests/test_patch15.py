"""Patch 15 tests (Convertarr 10.12.0).

directed items, Dec 8 2026:
1. Code-error encode failures email immediately on first
   occurrence (the Dec 8 'Stalled' crash burned retries
   silently); ordinary file failures keep the final-attempt
   email. Encoder-side behavior is proven in the PS harness
   (test-v10120.ps1); here we pin the statics + call sites.
2. Join-time trust check: a Convertarr output landing
   mid-batch never rejoins the queue (Dec 8: movies AND One
   Piece episodes rejoined, skipped only at Processing).
   PS harness proves movie + show, gate-pass + below-gate.
3. "Building file" at 100% (Dec 2026): one
   stable card label through decode check / finalize — no
   TBD/decoding flips. Root cause of the flip included the
   1s ETA ticker overwriting the phase label with TBD.
4. Mobile hamburger sidebar (Dec 2026): on a
   phone there was no way to open the sidebar — no
   hamburger existed, and a 900px display:none rule killed
   the 860px slide-in. Now: hamburger + off-canvas overlay
   + scrim; desktop unchanged.
5. Video quality on Needs Attention rows (Dec 2026): the probed label the encoder recorded ("720p -
   1280x720 - h264") renders on the row; absent data
   renders nothing.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from convertarr_app import templates  # noqa: E402
from test_patch8 import Patch8Base  # noqa: E402
from test_patch9 import dash_status  # noqa: E402
from test_patch13 import keep_encode_live, write_progress13  # noqa: E402

V10 = Path(__file__).resolve().parent.parent
FILES = V10.parent

ATTENTION = {"pending": [], "flagged": [], "below_gate": [],
             "replace_blocked": [], "queue_blocked": [],
             "compliance": []}


def dash_with(enc):
    status = dash_status(None)
    status["now_encoding"] = enc
    return templates.dashboard_page(status, ATTENTION, [], [], "csrf")


class BuildingFile(Patch8Base):
    def test_decoding_state_reads_building_file(self):
        self.write_progress(state="Decoding", percent=100.0, age=2)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc)
        self.assertEqual(enc.get("phase"), "Building file")
        self.assertTrue(enc.get("building"))
        self.assertIsNone(enc.get("eta_seconds"))

    def test_placing_state_reads_building_file(self):
        self.write_progress(state="Placing", percent=100.0, age=2)
        enc = self.reader.now_encoding()
        self.assertEqual(enc.get("phase"), "Building file")
        self.assertTrue(enc.get("building"))

    def test_encoding_at_100_reads_building_file(self):
        # HandBrake done, transport wrote 100%, the Decoding
        # write has not landed yet: still "Building file",
        # never 100% + TBD.
        keep_encode_live(self)
        write_progress13(self, percent=100.0, progress_age=1, eta=0)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc)
        self.assertEqual(enc.get("phase"), "Building file")
        self.assertTrue(enc.get("building"))
        self.assertIsNone(enc.get("eta_seconds"))
        self.assertIsNone(enc.get("stale_seconds"))

    def test_below_100_is_not_building(self):
        keep_encode_live(self)
        write_progress13(self, percent=99.9, progress_age=1, eta=12)
        enc = self.reader.now_encoding()
        self.assertFalse(enc.get("building"))
        self.assertEqual(enc.get("phase"), "")

    def test_dashboard_holds_building_file_label(self):
        html = dash_with({
            "name": "Movie (2026).mkv", "path": "M:\\Movies\\Movie (2026).mkv",
            "progress": 100.0, "eta_seconds": None, "paused": False,
            "phase": "Building file", "building": True,
            "size_mb": 1000.0, "started_at": "2026-12-09 01:00:00",
            "stale_seconds": None, "reporting_delayed": False,
            "percent_stalled": False})
        self.assertIn("Building file", html)
        self.assertIn('data-label="Building file"', html)
        self.assertNotIn("Decoding", html)
        self.assertNotIn(">TBD<", html)

    def test_js_ticker_holds_label_and_building_note(self):
        js = (V10 / "convertarr_app/static/app.js").read_text(encoding="utf-8")
        self.assertIn('el.getAttribute("data-label")', js)
        self.assertIn('encPhase === "Building file"', js)
        self.assertNotIn('encPhase === "Decoding"', js)
        self.assertNotIn('encPhase === "Placing"', js)


class MobileSidebar(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = (V10 / "convertarr_app/static/app.css").read_text(encoding="utf-8")
        cls.js = (V10 / "convertarr_app/static/app.js").read_text(encoding="utf-8")
        cls.shell = templates.shell(
            "Dashboard", "<p>body</p>", active="dashboard",
            status={"counts": {}, "pill": "Idle",
                    "encoder": {"running": True, "paused": False}},
            appearance={}, csrf="csrf")

    def test_hamburger_button_rendered(self):
        self.assertIn('id="sidebar-toggle"', self.shell)
        self.assertIn('aria-controls="app-sidebar"', self.shell)
        self.assertIn('aria-expanded="false"', self.shell)
        self.assertIn('id="app-sidebar"', self.shell)
        self.assertIn('id="sidebar-scrim"', self.shell)

    def test_sidebar_not_display_none_on_mobile(self):
        # The Patch 15 root cause: a 900px display:none rule
        # killed the slide-in. It must never come back.
        self.assertNotIn("aside.sidebar{display:none}", self.css)
        self.assertIn("aside.sidebar.open{transform:none}", self.css)
        self.assertIn(".sidebar-scrim.open", self.css)
        self.assertIn(".hamb{display:inline-flex}", self.css)

    def test_desktop_sidebar_unchanged(self):
        # Base (desktop) sidebar rule stays fixed/visible;
        # the off-canvas transform lives only in the
        # max-width media block.
        base = self.css.split("@media (max-width:860px)")[0]
        self.assertIn("aside.sidebar{position:fixed", base)
        self.assertNotIn("translateX(-105%)", base)

    def test_toggle_wiring(self):
        self.assertIn('getElementById("sidebar-toggle")', self.js)
        self.assertIn('classList.toggle("open"', self.js)
        self.assertIn('"Escape"', self.js)
        self.assertIn("aria-expanded", self.js)


class AttentionQuality(unittest.TestCase):
    def rows(self, data):
        merged = {**ATTENTION, **data}
        return templates.attention_rows(merged, "csrf")

    def test_pending_row_shows_probed_quality(self):
        html = self.rows({"pending": [{
            "Path": "M:\\TV_Shows\\NCIS - New York (2026)\\Season 01\\"
                    "NCIS - New York - S01E08 - Statuario.mkv",
            "Quality": "720p - 1280x720 - h264"}]})
        self.assertIn("Video: 720p - 1280x720 - h264", html)

    def test_pending_row_without_quality_shows_nothing(self):
        html = self.rows({"pending": [{
            "Path": "M:\\TV_Shows\\Show\\S01E01.mkv"}]})
        self.assertNotIn("Video:", html)

    def test_flagged_row_shows_quality(self):
        html = self.rows({"flagged": [{
            "Path": "M:\\Movies\\Film (2026).mkv",
            "Reason": "No English audio track found.",
            "Quality": "1080p - 1920x1080 - hevc"}]})
        self.assertIn("Video: 1080p - 1920x1080 - hevc", html)

    def test_below_gate_row_shows_quality(self):
        html = self.rows({"below_gate": [{
            "original_path": "M:\\Movies\\Film (2026).mkv",
            "source_quality": "WEBDL-720p",
            "quality": "720p - 1280x720 - h264",
            "original_mb": 1400.0, "output_mb": 400.0,
            "manual_cleanup": False, "output_missing": False}]})
        self.assertIn("Video: 720p - 1280x720 - h264", html)
        self.assertIn("WEBDL-720p", html)

    def test_replace_blocked_shows_quality_and_source(self):
        html = self.rows({"replace_blocked": [{
            "original_path": "M:\\Movies\\Film (2026).mkv",
            "status": "Blocked", "error": "locked",
            "source_quality": "Bluray-1080p",
            "quality": "1080p - 1920x1080 - h264"}]})
        self.assertIn("Video: 1080p - 1920x1080 - h264", html)
        self.assertIn("source quality Bluray-1080p", html)

    def test_quality_helper_absent_is_empty(self):
        self.assertEqual(templates._quality_html(""), "")
        self.assertEqual(templates._quality_html(None, ""), "")
        self.assertIn("source quality X", templates._quality_html("", "X"))


class BelowGateQualityFromState(Patch8Base):
    def test_source_resolution_flows_to_row_data(self):
        original = self.media / "Film (2026).mkv"
        original.write_bytes(b"x" * 2048)
        output = self.media / "Film (2026).mp4"
        output.write_bytes(b"y" * 1024)
        state = {"Processed": [], "Retries": [], "Placements": [{
            "OriginalPath": str(original),
            "OutputPath": str(output),
            "OriginalKey": f"{original}|2048|1",
            "OutputKey": f"{output}|1024|1",
            "PlacedAt": "2026-12-09T01:00:00",
            "UnmonitorStatus": "BelowGate",
            "SourceQualityName": "WEBDL-720p",
            "SourceResolution": "720p - 1280x720 - h264",
        }]}
        (self.install / "state.json").write_text(json.dumps(state), encoding="utf-8")
        pairs = self.reader.below_gate_pairs()
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["quality"], "720p - 1280x720 - h264")
        self.assertEqual(pairs[0]["source_quality"], "WEBDL-720p")


class Patch15Statics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = (FILES / "Encode-Automation-v10.12.0.ps1").read_text(
            encoding="utf-8-sig")
        cls.prev = (FILES / "Encode-Automation-v10.11.0.ps1").read_text(
            encoding="utf-8-sig")

    def test_version_stamps(self):
        self.assertIn('$ScriptVersion = "10.12.0"', self.master)
        self.assertIn('"10.11.0", "10.12.0"))', self.master)
        self.assertEqual(templates.VERSION, "10.12.1")
        version_txt = (V10 / "version.txt").read_text(encoding="utf-8")
        self.assertIn("10.12.1.0", version_txt)

    def test_code_error_machinery(self):
        for needle in ("function Send-CodeErrorEmail",
                       "function Get-CodeErrorSignature",
                       "CodeErrorEmailedSignatures",
                       "CODE ERROR",
                       "[switch]$CodeError"):
            self.assertIn(needle, self.master)
        # Code-error call sites: catch-all, transport/start
        # branch, unknown Mode.
        self.assertIn('-Reason ("Unexpected error: $_") -TempPath $null -CodeError',
                      self.master)
        self.assertIn("Progress transport failed", self.master)
        self.assertIn("Unknown Mode", self.master)
        # Ordinary file failures must NOT page early.
        exit_line = [ln for ln in self.master.splitlines()
                     if "HandBrakeCLI exited with code" in ln]
        self.assertEqual(len(exit_line), 1)
        self.assertNotIn("-CodeError", exit_line[0])
        verify_line = [ln for ln in self.master.splitlines()
                       if "Verification failed:" in ln]
        self.assertEqual(len(verify_line), 1)
        self.assertNotIn("-CodeError", verify_line[0])

    def test_join_time_trust(self):
        self.assertIn("function Test-TrustedOutputExcluded", self.master)
        # Fast path (Test-JoinCandidateEligible), full walk
        # (Get-EligibleFiles), and the drain re-check.
        self.assertIn("Test-TrustedOutputExcluded -State $Context.State",
                      self.master)
        self.assertIn("Test-TrustedOutputExcluded -State $State -File $file",
                      self.master)
        self.assertIn("Drain-time trust re-check (10.12.0)", self.master)
        # Processing-time safety net stays.
        self.assertIn("SKIPPED (trusted Convertarr output)", self.master)

    def test_quality_capture(self):
        for needle in ("function Get-VideoQualityLabel",
                       "VideoWidth", "VideoHeight",
                       "SourceResolution",
                       "-Quality $qualityLabel",
                       "Quality   = $Quality"):
            self.assertIn(needle, self.master)

    def test_standing_rules_intact(self):
        # Patch 14 machinery must survive untouched.
        for needle in ("function New-EncodeResult",
                       "function ConvertTo-EncodeResult",
                       "[runspacefactory]::CreateRunspace()",
                       "watchdog errors never fail an encode",
                       "function Invoke-AttentionResetPatch14",
                       "AttentionResetPatch14"):
            self.assertIn(needle, self.master)

    def test_patches_reproduce_master(self):
        # The shipped payload is the CURRENT chain (10.12.0 ->
        # 10.12.1); the 10.11.0 -> 10.12.0 chain this file was
        # written for is proven by the historical masters above.
        data = json.loads(
            (V10 / "updater_app/patches.json").read_text(encoding="utf-8"))
        self.assertEqual(data["from_version"], "10.12.0")
        self.assertEqual(data["to_version"], "10.12.1")
        text = self.master
        for patch in data["patches"]:
            self.assertEqual(text.count(patch["old"]), 1, patch["name"])
            text = text.replace(patch["old"], patch["new"])
        current = (FILES / "Encode-Automation-v10.12.1.ps1").read_text(
            encoding="utf-8-sig")
        self.assertEqual(text, current)

    def test_updater_targets(self):
        updater = (V10 / "updater_app/updater.py").read_text(encoding="utf-8")
        self.assertIn('TO_VERSION = "10.12.1"', updater)
        self.assertIn('FROM_VERSION = "10.12.0"', updater)
        self.assertIn(".bak-v10120", updater)
        fallback = (FILES / "Update-to-v10.12.1.ps1").read_text(
            encoding="utf-8-sig")
        self.assertIn('$ScriptVersion = "10.12.1"', fallback)
        self.assertIn(".bak-v10120", fallback)
        self.assertIn("Already 10.12.1", fallback)

    def test_cache_bust_rolled(self):
        html = templates.shell(
            "Dashboard", "", active="dashboard",
            status={"counts": {}, "pill": "Idle",
                    "encoder": {"running": True, "paused": False}},
            appearance={}, csrf="csrf")
        self.assertIn("/static/app.css?v=20261209a", html)
        self.assertIn("/static/app.js?v=20261209a", html)
        self.assertIn("Version 10.12.1", html)


if __name__ == "__main__":
    unittest.main()
