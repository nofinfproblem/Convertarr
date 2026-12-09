"""Patch 7 overnight-replacement audit tests (Dec 7 22:54 ruling).

the user's common case: the first download may not meet all criteria,
but a later Sonarr/Radarr re-download will. A file sitting in
Needs Attention (language prompt, flagged, below-gate hold) that
is replaced on disk overnight must resolve itself with zero user
action: the row clears on live refresh, no stale decision lands
on the new file, and a below-gate close can never delete the new
download.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from convertarr_app.actions import Actions  # noqa: E402
from convertarr_app.config_store import ConfigStore  # noqa: E402
from convertarr_app.state_reader import StateReader  # noqa: E402


class FakeAppState:
    def __init__(self):
        self._data = {}

    def get(self, key, default=None):
        return self._data.get(key, default)

    def set(self, key, value):
        self._data[key] = value


class FakeArr:
    def emby_check(self, pair):
        return ("clear", "")

    def configured(self, _name):
        return False


class OvernightBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.install = Path(self.tmp.name) / "EncodeAutomation"
        self.install.mkdir(parents=True)
        self.media = self.install / "media"
        self.media.mkdir(parents=True)
        cfg = {
            "Settings": {
                "WatchFolders": [str(self.media)],
                "StateFile": str(self.install / "state.json"),
                "LogFile": str(self.install / "encode.log"),
                "ModeMigration": "10.4.0",
            },
            "Secrets": {},
        }
        (self.install / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        (self.install / "state.json").write_text(json.dumps(
            {"Processed": [], "Placements": [], "Retries": [], "Flagged": []}), encoding="utf-8")
        self.config = ConfigStore(self.install)
        self.app_state = FakeAppState()
        self.reader = StateReader(self.config)
        self.actions = Actions(self.config, self.reader, FakeArr(), self.app_state)

    def tearDown(self):
        self.tmp.cleanup()

    def touch(self, name, size=1000):
        p = self.media / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
        return p

    def key_for(self, path: Path, size: int) -> str:
        return f"{path}|{size}|638000000000000000"

    def write_pending(self, entries):
        (self.install / "pending-retag.json").write_text(json.dumps(entries), encoding="utf-8")

    def write_state(self, **kw):
        state = {"Processed": [], "Retries": [], "Placements": [], "Flagged": []}
        state.update(kw)
        (self.install / "state.json").write_text(json.dumps(state), encoding="utf-8")

    def wait_disk_state(self, path, key, want, timeout=5.0):
        deadline = time.time() + timeout
        state = None
        while time.time() < deadline:
            state = self.reader.entry_disk_state(str(path), key)
            if state == want:
                return state
            time.sleep(0.05)
        return state

    def placement(self, name, orig_size=1000, out_size=500):
        orig = self.media / f"{name}.mkv"
        out = self.media / f"{name}.mp4"
        return {"OriginalPath": str(orig), "OutputPath": str(out),
                "OriginalKey": self.key_for(orig, orig_size),
                "OutputKey": self.key_for(out, out_size),
                "PlacedAt": "2026-12-07T14:03:00", "ArrKind": "Sonarr",
                "EpisodeIds": [1], "MovieId": None, "SeriesId": 76,
                "SourceQualityName": "WEBDL-480p",
                "UnmonitorStatus": "BelowGate",
                "ReplaceStatus": "Pending", "ReclaimedBytes": 0}


class PendingReplacementTest(OvernightBase):
    def test_row_clears_when_file_replaced(self):
        f = self.touch("Show - S01E01.mkv", 1000)
        key = self.key_for(f, 1000)
        self.write_pending([{"Path": str(f), "Key": key,
                             "AddedAt": "2026-12-07T20:00:00"}])
        self.assertEqual(self.wait_disk_state(f, key, "live"), "live")
        self.assertEqual(len(self.reader.pending_retag()), 1)
        # Overnight: Sonarr replaces it with a proper release.
        f.write_bytes(b"y" * 2000)
        self.reader.invalidate()
        self.assertEqual(self.wait_disk_state(f, key, "replaced"), "replaced")
        self.assertEqual(self.reader.pending_retag(), [],
                         "replaced pending row must clear on live refresh")

    def test_row_clears_when_file_gone(self):
        f = self.touch("Show - S01E02.mkv", 1000)
        key = self.key_for(f, 1000)
        self.write_pending([{"Path": str(f), "Key": key,
                             "AddedAt": "2026-12-07T20:00:00"}])
        f.unlink()
        self.reader.invalidate()
        self.assertEqual(self.wait_disk_state(f, key, "gone"), "gone")
        self.assertEqual(self.reader.pending_retag(), [])

    def test_same_size_reimport_stays_pending(self):
        # Same release re-imported (identical size): still the
        # file the user has not judged — the row stays.
        f = self.touch("Show - S01E03.mkv", 1000)
        key = self.key_for(f, 1000)
        self.write_pending([{"Path": str(f), "Key": key,
                             "AddedAt": "2026-12-07T20:00:00"}])
        f.write_bytes(b"z" * 1000)
        self.reader.invalidate()
        self.assertEqual(self.wait_disk_state(f, key, "live"), "live")
        self.assertEqual(len(self.reader.pending_retag()), 1)

    def test_click_on_replaced_row_is_safe_noop(self):
        f = self.touch("Show - S01E04.mkv", 1000)
        key = self.key_for(f, 1000)
        self.write_pending([{"Path": str(f), "Key": key,
                             "AddedAt": "2026-12-07T20:00:00"}])
        f.write_bytes(b"y" * 2000)  # replaced before the click lands
        self.reader.invalidate()
        self.wait_disk_state(f, key, "replaced")
        out = self.actions.retag_decide(str(f), "Y")
        self.assertTrue(out["ok"])
        self.assertIn("replaced", out["message"].lower())
        decisions_file = self.install / "retag-decisions.json"
        decisions = (json.loads(decisions_file.read_text(encoding="utf-8"))
                     if decisions_file.exists() else [])
        self.assertEqual(decisions, [],
                         "no decision may be recorded for the new file")

    def test_live_click_records_judged_size(self):
        f = self.touch("Show - S01E05.mkv", 1000)
        key = self.key_for(f, 1000)
        self.write_pending([{"Path": str(f), "Key": key,
                             "AddedAt": "2026-12-07T20:00:00"}])
        self.wait_disk_state(f, key, "live")
        out = self.actions.retag_decide(str(f), "Y")
        self.assertTrue(out["ok"])
        decisions = json.loads(
            (self.install / "retag-decisions.json").read_text(encoding="utf-8"))
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["SizeBytes"], 1000,
                         "decision must carry the byte size the user judged")

    def test_bulk_a_skips_replaced_entries(self):
        live = self.touch("Show - S01E06.mkv", 1000)
        stale = self.touch("Show - S01E07.mkv", 1000)
        self.write_pending([
            {"Path": str(live), "Key": self.key_for(live, 1000),
             "AddedAt": "2026-12-07T20:00:00"},
            {"Path": str(stale), "Key": self.key_for(stale, 1000),
             "AddedAt": "2026-12-07T20:00:00"},
        ])
        stale.write_bytes(b"y" * 3000)
        self.reader.invalidate()
        self.wait_disk_state(stale, self.key_for(stale, 1000), "replaced")
        out = self.actions.retag_decide_all()
        self.assertTrue(out["ok"])
        decisions = json.loads(
            (self.install / "retag-decisions.json").read_text(encoding="utf-8"))
        self.assertEqual([d["Path"] for d in decisions], [str(live)],
                         "bulk A must not stamp the replaced file")


class FlaggedReplacementTest(OvernightBase):
    def test_flagged_row_clears_and_convert_anyway_noops(self):
        f = self.touch("Movie (2020).mkv", 1000)
        key = self.key_for(f, 1000)
        self.write_state(Flagged=[{"Path": str(f), "Key": key,
                                   "Reason": "no English audio",
                                   "FlaggedAt": "2026-12-07T20:00:00"}])
        self.assertEqual(len(self.reader.flagged()), 1)
        f.write_bytes(b"y" * 2500)  # English release lands overnight
        self.reader.invalidate()
        self.wait_disk_state(f, key, "replaced")
        self.assertEqual(self.reader.flagged(), [],
                         "replaced flagged row must clear on live refresh")
        out = self.actions.flagged_convert_anyway(str(f))
        self.assertTrue(out["ok"])
        ignore_file = self.install / "ignore-list.json"
        entries = (json.loads(ignore_file.read_text(encoding="utf-8"))
                   if ignore_file.exists() else [])
        self.assertEqual(entries, [],
                         "no path-wide Convert Anyway for a replaced flag")


class BelowGateUpgradeTest(OvernightBase):
    def test_upgraded_original_leaves_actionable_set(self):
        orig = self.touch("Ep - S01E01.mkv", 1000)
        self.touch("Ep - S01E01.mp4", 500)
        self.write_state(Placements=[self.placement("Ep - S01E01")])
        pairs = self.reader.below_gate_pairs()
        self.assertEqual(len(pairs), 1)
        self.assertFalse(pairs[0]["original_replaced"])
        # Overnight upgrade: better release replaces the original.
        orig.write_bytes(b"y" * 4000)
        self.reader.invalidate()
        self.wait_disk_state(orig, self.key_for(orig, 1000), "replaced")
        pairs = self.reader.below_gate_pairs()
        self.assertTrue(pairs[0]["original_replaced"])
        rec = self.reader.reconverting()
        self.assertEqual(len(rec), 1,
                         "upgraded hold reads as re-converting, not a hold")
        self.assertIn("replaced", rec[0]["reason"])

    def test_close_never_deletes_the_upgrade(self):
        orig = self.touch("Ep - S01E02.mkv", 1000)
        self.touch("Ep - S01E02.mp4", 500)
        self.write_state(Placements=[self.placement("Ep - S01E02")])
        orig.write_bytes(b"y" * 4000)  # the overnight upgrade
        self.reader.invalidate()
        self.wait_disk_state(orig, self.key_for(orig, 1000), "replaced")
        out = self.actions.below_gate_close(str(orig))
        self.assertTrue(out["ok"])
        self.assertTrue(orig.exists(),
                        "the new download must survive a stale close click")
        self.assertEqual(orig.stat().st_size, 4000)

    def test_close_identity_gate_direct(self):
        # Even if a stale pair reaches _close_one (rendered
        # before the swap), the identity gate refuses the delete.
        orig = self.touch("Ep - S01E03.mkv", 1000)
        self.touch("Ep - S01E03.mp4", 500)
        self.write_state(Placements=[self.placement("Ep - S01E03")])
        pair = self.reader.below_gate_pairs()[0]
        orig.write_bytes(b"y" * 4000)
        result = self.actions._close_one(pair)
        self.assertFalse(result["deleted"])
        self.assertTrue(result.get("original_replaced"))
        self.assertTrue(orig.exists())

    def test_close_still_works_for_the_recorded_file(self):
        orig = self.touch("Ep - S01E04.mkv", 1000)
        self.touch("Ep - S01E04.mp4", 500)
        self.write_state(Placements=[self.placement("Ep - S01E04")])
        pair = self.reader.below_gate_pairs()[0]
        self.assertFalse(pair["original_replaced"])
        result = self.actions._close_one(pair, dry_run=True)
        # The identity gate passed (no replaced-skip); the fake
        # .mp4 then fails ffprobe, which is the next gate.
        self.assertNotIn("replaced by a newer download", result["note"])
        self.assertFalse(result.get("original_replaced"))


if __name__ == "__main__":
    unittest.main()
