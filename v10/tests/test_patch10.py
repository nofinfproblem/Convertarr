"""Patch 10 tests (Convertarr 10.9.0).

Compliance progress-bar timer (Dec 2026):
mirrors the encoder's pattern — remaining shows "TBD" until a
rate can be estimated from done/total over elapsed time, then
counts down; elapsed counts up (including indeterminate
checks); both reset with each new check. Progress API exposes
started_at / elapsed_seconds / eta_seconds (None until
estimable). Plus the First-Run sidebar reset again for
retest: one-time reset on first 10.9.0 start.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from convertarr_app import templates  # noqa: E402
from convertarr_app.auth import AppState  # noqa: E402
from convertarr_app.compliance import ComplianceRunner  # noqa: E402
from convertarr_app.server import ConvertarrApp  # noqa: E402
from test_patch8 import FakeAppState, Patch8Base  # noqa: E402
from test_patch9 import dash_status  # noqa: E402


def runner_for(base):
    return ComplianceRunner(base.config, FakeAppState(), reader=base.reader)


class TimerSnapshot(Patch8Base):
    def test_idle_timer_fields_none(self):
        snap = runner_for(self).progress_snapshot()
        self.assertIsNone(snap["started_at"])
        self.assertIsNone(snap["elapsed_seconds"])
        self.assertIsNone(snap["eta_seconds"])

    def test_tbd_before_rate_known(self):
        r = runner_for(self)
        r._begin_check("video-compliance")
        snap = r.progress_snapshot()
        self.assertIsNotNone(snap["started_at"])
        self.assertIsNotNone(snap["elapsed_seconds"])
        # Nothing checked yet: no rate, so no countdown.
        self.assertIsNone(snap["eta_seconds"])
        self.assertEqual(templates._compliance_timer_text(snap)
                         .split("remaining ")[1], "TBD")

    def test_countdown_after_rate_known(self):
        r = runner_for(self)
        r._begin_check("video-compliance")
        r._check_started_at = time.time() - 100.0
        r._set_progress("video-compliance", 50, 200, "Film.mkv")
        snap = r.progress_snapshot()
        # 50 done in ~100s -> 150 left at the same rate ~= 300s.
        self.assertAlmostEqual(snap["elapsed_seconds"], 100.0, delta=2.0)
        self.assertAlmostEqual(snap["eta_seconds"], 300.0, delta=10.0)
        text = templates._compliance_timer_text(snap)
        self.assertIn("elapsed 1:40", text)
        self.assertIn("remaining 5:00", text)

    def test_eta_zero_at_completion(self):
        r = runner_for(self)
        r._begin_check("format-census")
        r._check_started_at = time.time() - 60.0
        r._set_progress("format-census", 100, 100)
        self.assertEqual(r.progress_snapshot()["eta_seconds"], 0.0)

    def test_timer_resets_per_check(self):
        r = runner_for(self)
        r._begin_check("format-census")
        r._check_started_at = time.time() - 100.0
        r._set_progress("format-census", 90, 100)
        first = r.progress_snapshot()
        self.assertIsNotNone(first["eta_seconds"])
        r._begin_check("video-compliance")
        second = r.progress_snapshot()
        self.assertGreater(second["started_at"], first["started_at"])
        self.assertLess(second["elapsed_seconds"], 5.0)
        self.assertIsNone(second["eta_seconds"])  # TBD again

    def test_indeterminate_elapsed_counts_up_tbd_remaining(self):
        r = runner_for(self)
        r._begin_check("arr-audit")  # no countable total
        r._check_started_at = time.time() - 75.0
        snap = r.progress_snapshot()
        self.assertTrue(snap["indeterminate"])
        self.assertAlmostEqual(snap["elapsed_seconds"], 75.0, delta=2.0)
        self.assertIsNone(snap["eta_seconds"])
        card = templates.compliance_progress_card_html(snap)
        self.assertIn('id="compliance-eta"', card)
        self.assertIn("elapsed 1:15", card)
        self.assertIn("remaining TBD", card)


class TimerRendering(Patch8Base):
    def test_bar_shows_countdown_when_estimable(self):
        r = runner_for(self)
        r._begin_check("video-compliance")
        r._check_started_at = time.time() - 30.0
        r._set_progress("video-compliance", 25, 100, "Movie.mkv")
        card = templates.compliance_progress_card_html(r.progress_snapshot())
        self.assertIn('id="compliance-eta"', card)
        self.assertIn("elapsed 0:30", card)
        self.assertIn("remaining 1:30", card)
        self.assertIn("25 / 100 checked", card)

    def test_bar_tbd_at_check_start(self):
        r = runner_for(self)
        r._begin_check("subtitle-audit")
        card = templates.compliance_progress_card_html(r.progress_snapshot())
        self.assertIn("remaining TBD", card)

    def test_fmt_span_mirrors_encoder(self):
        self.assertEqual(templates._fmt_span(None), "TBD")
        self.assertEqual(templates._fmt_span(0), "TBD")
        self.assertEqual(templates._fmt_span(65), "1:05")
        self.assertEqual(templates._fmt_span(3661), "1:01:01")

    def test_status_api_carries_timer(self):
        app = ConvertarrApp(self.install)
        app.compliance._begin_check("remnant-sweep")
        app.compliance._check_started_at = time.time() - 20.0
        app.compliance._set_progress("remnant-sweep", 10, 40)
        comp = app.status()["compliance"]
        self.assertIsNotNone(comp["started_at"])
        self.assertAlmostEqual(comp["elapsed_seconds"], 20.0, delta=2.0)
        self.assertAlmostEqual(comp["eta_seconds"], 60.0, delta=5.0)

    def test_app_js_ticker_present(self):
        js = (Path(__file__).resolve().parent.parent
              / "convertarr_app" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("tickCompEta", js)
        self.assertIn("compliance-eta", js)
        self.assertIn("eta_seconds", js)


class FirstRunResetPatch10(Patch8Base):
    def shell_nav(self, app):
        return templates.shell(
            "T", "", active="dashboard", status=app.status(),
            appearance=app.appearance(), csrf="csrf")

    def test_one_time_patch10_reset_fires_once(self):
        state = AppState(self.install / "v10" / "app_state.json")
        state.set("setup_completed", True)
        state.set("setup_reset_patch9", "10.6.0")  # Patch 9 already fired
        app = ConvertarrApp(self.install)
        self.assertFalse(app.app_state.get("setup_completed"))
        self.assertEqual(app.app_state.get("setup_reset_patch10"), "10.7.0")
        self.assertIn("First-Run Setup", self.shell_nav(app))
        # Completing setup again sticks: the reset does not re-fire.
        app.app_state.set("setup_completed", True)
        app2 = ConvertarrApp(self.install)
        self.assertTrue(app2.app_state.get("setup_completed"))
        self.assertNotIn("First-Run Setup", self.shell_nav(app2))

    def test_version(self):
        self.assertEqual(templates.VERSION, "10.12.1")


if __name__ == "__main__":
    unittest.main()
