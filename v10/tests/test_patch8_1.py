"""Patch 8.1 tests (Convertarr 10.9.0).

Encode-always scope fix (Dec 2026): going
forward only. Past compliant skips are grandfathered - normal
operation leaves them skipped; they are found under a
compliance check, where the user's per-file re-queue click encodes
them. Nothing queues without his click.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from convertarr_app import templates  # noqa: E402
from convertarr_app.compliance import ComplianceRunner  # noqa: E402
from convertarr_app.state_reader import StateReader  # noqa: E402
from test_patch8 import FakeAppState, Patch8Base  # noqa: E402


def streams():
    return {
        "streams": [
            {"codec_type": "video", "codec_name": "h264",
             "tags": {"language": "eng"}},
            {"codec_type": "audio", "codec_name": "aac", "channels": 2,
             "tags": {"language": "eng"}},
        ],
        "format": {"duration": "1500.0"},
    }


class GrandfatheredCompliance(Patch8Base):
    """A grandfathered past skip (Processed self-record, no
    placement) is foreign to compliance: listed as a finding
    with a re-queue fix, and listing it queues nothing."""

    def write_state(self, placements, processed):
        (self.install / "state.json").write_text(json.dumps(
            {"Processed": processed, "Placements": placements,
             "Retries": []}), encoding="utf-8")
        self.reader = StateReader(self.config)

    def grandfathered(self):
        f = self.media / "Grandfathered Movie (2019).mp4"
        f.write_bytes(b"x" * 1200)
        key = f"{f}|1200|638000000000000000"
        self.write_state(
            placements=[],
            processed=[{"Key": key, "Path": str(f),
                        "OutputPath": str(f),
                        "ProcessedAt": "2026-12-01T00:00:00"}])
        return f

    def test_grandfathered_file_is_not_trusted(self):
        f = self.grandfathered()
        trusted = self.reader.trusted_output_paths()
        self.assertNotIn(str(f).replace("\\", "/").lower(), trusted)

    def test_grandfathered_file_is_a_compliance_finding(self):
        f = self.grandfathered()
        runner = ComplianceRunner(self.config, FakeAppState(),
                                  reader=self.reader)
        problems = runner.video_findings_for(f, streams())
        self.assertTrue(any("not Convertarr-made" in p for p in problems))
        self.assertTrue(any("compliance check" in p for p in problems))

    def test_finding_lists_without_queueing(self):
        f = self.grandfathered()
        runner = ComplianceRunner(self.config, FakeAppState(),
                                  reader=self.reader)
        runner._probe = lambda path: streams()
        result = runner._video_work()
        mine = [x for x in result["findings"]
                if x.get("path") == str(f)]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["fix"], "requeue")
        # Listing queues nothing: no requeue-requests file, and
        # the grandfathered Processed record still stands.
        self.assertFalse(
            (self.install / "requeue-requests.json").exists())
        state = json.loads((self.install / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(len(state["Processed"]), 1)

    def test_census_counts_grandfathered_as_foreign(self):
        self.grandfathered()
        runner = ComplianceRunner(self.config, FakeAppState(),
                                  reader=self.reader)
        result = runner._census_work()
        self.assertEqual(result["trusted_mp4"], 0)
        self.assertEqual(result["foreign_mp4_candidates"], 1)
        self.assertIn("grandfathered", result["summary"])


class Version1051(unittest.TestCase):
    def test_version_strings(self):
        self.assertEqual(templates.VERSION, "10.12.1")


class FirstRunForeignReview(Patch8Base):
    """Opt-in First-Run step (Dec 2026):
    present in First-Run Setup, included in Run All Setup
    Checks, review-only until the user's explicit queue click."""

    def write_state(self, placements, processed):
        (self.install / "state.json").write_text(json.dumps(
            {"Processed": processed, "Placements": placements,
             "Retries": []}), encoding="utf-8")
        self.reader = StateReader(self.config)

    def seed(self):
        ours = self.media / "Ours.mp4"
        ours.write_bytes(b"x" * 1000)
        foreign = self.media / "Foreign.mp4"
        foreign.write_bytes(b"x" * 1200)
        self.write_state(
            placements=[{"OriginalPath": str(self.media / "Ours.mkv"),
                         "OutputPath": str(ours),
                         "OriginalKey": "x|2000|1", "OutputKey": "y|1000|1",
                         "PlacedAt": "2026-12-08T00:00:00",
                         "UnmonitorStatus": "Done"}],
            processed=[{"Key": "k-gf", "Path": str(foreign),
                        "OutputPath": str(foreign),
                        "ProcessedAt": "2026-12-01T00:00:00"}])
        return ours, foreign

    def test_foreign_review_check_registered(self):
        from convertarr_app.compliance import CHECKS
        ids = [c["id"] for c in CHECKS]
        self.assertIn("foreign-review", ids)
        check = next(c for c in CHECKS if c["id"] == "foreign-review")
        self.assertEqual(check["title"], "Files Convertarr didn't make")

    def test_foreign_review_lists_without_queueing(self):
        self.seed()
        runner = ComplianceRunner(self.config, FakeAppState(),
                                  reader=self.reader)
        result = runner._foreign_review_work()
        self.assertEqual(result["foreign_count"], 1)
        self.assertEqual(result["convertarr_made"], 1)
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(result["findings"][0]["fix"], "requeue")
        self.assertFalse(
            (self.install / "requeue-requests.json").exists())

    def test_run_all_includes_foreign_review(self):
        self.seed()
        runner = ComplianceRunner(self.config, FakeAppState(),
                                  reader=self.reader)
        runner._probe = lambda path: streams()
        r = runner.run_all()
        self.assertTrue(r["ok"])
        runner._thread.join(timeout=30)
        results = runner.results()
        self.assertEqual(
            results["foreign-review"]["status"], "done")
        self.assertEqual(
            results["foreign-review"]["foreign_count"], 1)
        self.assertFalse(
            (self.install / "requeue-requests.json").exists())

    def test_setup_page_has_optin_step(self):
        self.seed()
        runner = ComplianceRunner(self.config, FakeAppState(),
                                  reader=self.reader)
        runner._store_result("foreign-review",
                             runner._foreign_review_work())
        findings = [f for f in runner.findings()
                    if f["id"].startswith("foreign-review:")]
        status = {"encoder": {"running": False},
                  "counts": {"placements": 1, "processed": 2},
                  "setup_completed": False}
        html = templates.setup_page(
            status, {}, self.config.settings(), "csrf",
            runner.results(), users=[],
            foreign_findings=findings)
        self.assertIn("Review files Convertarr didn't make", html)
        self.assertIn("nothing queues without your explicit click",
                      html.lower())
        self.assertIn("Foreign.mp4", html)
        self.assertIn("Queue re-encode", html)
        self.assertIn("Queue all 1 listed", html)
        self.assertIn("/setup/foreign-review", html)
        self.assertIn("/setup/foreign-queue", html)


if __name__ == "__main__":
    unittest.main()
