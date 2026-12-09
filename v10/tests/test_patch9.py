"""Patch 9 tests (Convertarr 10.9.0).

Dashboard compliance progress bar (Dec 2026):
between Now Encoding and Needs Attention, visible while any
compliance check runs, naming the check, resetting per check,
gone when idle. Plus the First-Run Setup sidebar reset: a
Config -> Compliance "Re-run First-Run Setup" action and a
one-time install reset so the user can retest; completion hides
First-Run again.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from convertarr_app import templates  # noqa: E402
from convertarr_app.auth import AppState  # noqa: E402
from convertarr_app.compliance import CHECKS, ComplianceRunner  # noqa: E402
from convertarr_app.server import ConvertarrApp  # noqa: E402
from test_patch8 import FakeAppState, Patch8Base  # noqa: E402


def runner_for(base):
    return ComplianceRunner(base.config, FakeAppState(), reader=base.reader)


def dash_status(compliance):
    return {
        "counts": {"needs_attention": 0},
        "now_encoding": None,
        "encoder": {"running": True, "paused": False},
        "compliance": compliance,
    }


ATTENTION = {"pending": [], "flagged": [], "below_gate": [],
             "replace_blocked": [], "queue_blocked": [], "compliance": []}


class ProgressSnapshot(Patch8Base):
    def test_idle_snapshot(self):
        snap = runner_for(self).progress_snapshot()
        self.assertIsNone(snap["running"])
        self.assertIsNone(snap["percent"])
        self.assertFalse(snap["indeterminate"])
        self.assertEqual(snap["title"], "")

    def test_running_check_named_with_percent(self):
        r = runner_for(self)
        r._begin_check("video-compliance")
        r._set_progress("video-compliance", 25, 100, "Movie.mkv")
        snap = r.progress_snapshot()
        self.assertEqual(snap["running"], "video-compliance")
        self.assertEqual(snap["title"], "Video compliance")
        self.assertEqual(snap["n"], 2)
        self.assertEqual(snap["percent"], 25.0)
        self.assertFalse(snap["indeterminate"])
        self.assertEqual(snap["current"], "Movie.mkv")
        # Patch 7 nested shape rides along for older consumers.
        self.assertEqual(snap["progress"]["done"], 25)

    def test_progress_resets_between_checks(self):
        r = runner_for(self)
        r._begin_check("format-census")
        r._set_progress("format-census", 900, 1000)
        first = r.progress_snapshot()
        self.assertEqual(first["percent"], 90.0)
        r._begin_check("video-compliance")
        second = r.progress_snapshot()
        self.assertEqual(second["running"], "video-compliance")
        self.assertEqual(second["done"], 0)
        self.assertEqual(second["total"], 0)
        self.assertIsNone(second["percent"])  # reset, not 90 carried over
        self.assertGreater(second["sequence"], first["sequence"])

    def test_indeterminate_check_still_named(self):
        r = runner_for(self)
        r._begin_check("arr-audit")  # no countable total
        snap = r.progress_snapshot()
        self.assertEqual(snap["title"], "Arr audit")
        self.assertTrue(snap["indeterminate"])
        self.assertIsNone(snap["percent"])

    def test_run_all_resets_and_sequences_every_check(self):
        r = runner_for(self)
        seen = []

        def recorder(check_id):
            def work():
                seen.append(r.progress_snapshot())
                r._set_progress(check_id, 5, 10)
                return {"status": "done", "findings": [], "summary": "ok"}
            return work

        for check in CHECKS:
            method = {
                "format-census": "_census_work",
                "video-compliance": "_video_work",
                "surround-audit": "_surround_work",
                "subtitle-audit": "_subtitle_work",
                "remnant-sweep": "_remnant_work",
                "arr-audit": "_arr_audit_work",
                "av-sync": "_av_sync_work",
                "foreign-review": "_foreign_review_work",
            }[check["id"]]
            setattr(r, method, recorder(check["id"]))
        result = r.run_all()
        self.assertTrue(result["ok"])
        r._thread.join(timeout=10)
        self.assertEqual(len(seen), len(CHECKS))
        self.assertEqual([s["running"] for s in seen],
                         [c["id"] for c in CHECKS])
        self.assertTrue(all(s["run_all"] for s in seen))
        # Each check starts reset: done 0 despite the previous
        # check ending at 5/10.
        self.assertTrue(all(s["done"] == 0 for s in seen))
        seqs = [s["sequence"] for s in seen]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(set(seqs)), len(seqs))
        self.assertIsNone(r.progress_snapshot()["running"])


class DashboardBar(Patch8Base):
    def test_bar_between_now_encoding_and_needs_attention(self):
        r = runner_for(self)
        r._begin_check("video-compliance")
        r._set_progress("video-compliance", 40, 200, "Film.mkv")
        page = templates.dashboard_page(
            dash_status(r.progress_snapshot()), ATTENTION, [], [], "csrf")
        self.assertIn('id="compliance-progress-card"', page)
        self.assertIn("Video compliance", page)
        self.assertIn("20%", page)
        self.assertIn("40 / 200 checked", page)
        self.assertLess(page.index("Now Encoding"),
                        page.index("compliance-progress-card"))
        self.assertLess(page.index("compliance-progress-card"),
                        page.index("Needs Attention"))

    def test_bar_absent_when_idle(self):
        page = templates.dashboard_page(
            dash_status(runner_for(self).progress_snapshot()),
            ATTENTION, [], [], "csrf")
        self.assertIn('id="compliance-progress-card"', page)
        self.assertIn('style="display:none"', page)
        self.assertNotIn("Compliance check running", page)

    def test_bar_indeterminate_named(self):
        r = runner_for(self)
        r._begin_check("arr-audit")
        card = templates.compliance_progress_card_html(r.progress_snapshot())
        self.assertIn("Arr audit", card)
        self.assertIn("progress indeterminate", card)
        self.assertIn("does not report a file total", card)

    def test_bar_run_all_names_position(self):
        r = runner_for(self)
        r._run_all = True
        r._begin_check("foreign-review")
        r._set_progress("foreign-review", 10, 50)
        card = templates.compliance_progress_card_html(r.progress_snapshot())
        self.assertIn("Compliance check 8 of 8 running", card)
        self.assertIn("Files Convertarr didn&#x27;t make", card)

    def test_status_api_carries_snapshot(self):
        app = ConvertarrApp(self.install)
        app.compliance._begin_check("subtitle-audit")
        app.compliance._set_progress("subtitle-audit", 3, 12)
        comp = app.status()["compliance"]
        self.assertEqual(comp["running"], "subtitle-audit")
        self.assertEqual(comp["title"], "Subtitle audit")
        self.assertEqual(comp["percent"], 25.0)
        self.assertIn("sequence", comp)


class FirstRunReset(Patch8Base):
    def shell_nav(self, app):
        return templates.shell(
            "T", "", active="dashboard", status=app.status(),
            appearance=app.appearance(), csrf="csrf")

    def test_one_time_install_reset_fires_once(self):
        state = AppState(self.install / "v10" / "app_state.json")
        state.set("setup_completed", True)
        app = ConvertarrApp(self.install)
        self.assertFalse(app.app_state.get("setup_completed"))
        self.assertEqual(app.app_state.get("setup_reset_patch9"), "10.6.0")
        # Completing setup again sticks: the reset does not re-fire.
        app.app_state.set("setup_completed", True)
        app2 = ConvertarrApp(self.install)
        self.assertTrue(app2.app_state.get("setup_completed"))

    def test_reset_action_restores_sidebar_entry(self):
        app = ConvertarrApp(self.install)
        app.app_state.set("setup_completed", True)
        self.assertNotIn("First-Run Setup", self.shell_nav(app))
        result = app.reset_setup()
        self.assertTrue(result["ok"])
        self.assertFalse(app.app_state.get("setup_completed"))
        self.assertIn("First-Run Setup", self.shell_nav(app))

    def test_completion_hides_again(self):
        app = ConvertarrApp(self.install)
        app.reset_setup()
        self.assertIn("First-Run Setup", self.shell_nav(app))
        app.app_state.set("setup_completed", True)  # Run All completion
        self.assertNotIn("First-Run Setup", self.shell_nav(app))

    def test_compliance_section_has_reset_button(self):
        html = templates.compliance_section_html({}, None, "csrf")
        self.assertIn("/compliance/reset-setup", html)
        self.assertIn("Re-run First-Run Setup", html)
        readonly = templates.compliance_section_html({}, None, "csrf",
                                                     readonly=True)
        self.assertNotIn("/compliance/reset-setup", readonly)

    def test_reset_route_registered(self):
        src = (Path(__file__).resolve().parent.parent
               / "convertarr_app" / "server.py").read_text(encoding="utf-8")
        self.assertIn('path == "/compliance/reset-setup"', src)

    def test_version(self):
        self.assertEqual(templates.VERSION, "10.12.0")


if __name__ == "__main__":
    unittest.main()
