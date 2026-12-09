"""Patch 14 tests (Convertarr 10.11.0).

Live defects, Dec 8:
1. BREAK 14:47:07 MST: Faces of Death V attempt 1/3
   failed with "The property 'Stalled' cannot be found on
   this object" after HandBrake finished cleanly (~385
   fps). Root cause: the success return never carried the
   Stalled key Patch 12's caller reads, and StrictMode
   turns the missing key into a throw. The PS harness
   (test-v10110.ps1) proves the normalized result shape;
   here we pin the statics.
2. Progress still arrived in 60-90s steps: event actions
   run on the main runspace, so scan walks starve them.
   Patch 14 moves the transport into a dedicated runspace
   (PS harness proves writes continue during a main-thread
   walk) and holds the ETA counting down between samples
   instead of flipping to TBD.
3. Invite redesign (Dec 2026): fresh start (all
   pre-14 codes wiped, existing demo accounts intact),
   code required, codes auto-generated from the name
   label only, and one lifecycle list (pending ->
   redeemed + username -> disabled -> deleted) with
   revoke / disable / delete controls.
4. Updater clears its own .update-staging at startup
   (WinError 183 root cause).

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import os
import re
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from convertarr_app import templates  # noqa: E402
from convertarr_app.auth import AppState, Auth, _hash_password  # noqa: E402
from convertarr_app.state_reader import hold_eta  # noqa: E402
from test_patch8 import Patch8Base  # noqa: E402
from test_patch9 import dash_status  # noqa: E402
from test_patch13 import keep_encode_live, write_progress13  # noqa: E402

V10 = Path(__file__).resolve().parent.parent
FILES = V10.parent
CODE_RE = re.compile(r"^[A-HJ-KM-NP-Z2-9]{4}(-[A-HJ-KM-NP-Z2-9]{4}){3}$")


class InviteFreshStart(Patch8Base):
    def setUp(self):
        super().setUp()
        self.state = AppState(self.install / "app-state.json")
        self.auth = Auth(self.state)
        self.auth.create_admin("Admin", "admin-pass-123")

    def test_fresh_start_wipes_old_codes_keeps_accounts(self):
        # Pre-14 world: a Patch 12 code list + legacy hash,
        # and a demo account already created from one.
        salt = "abcd" * 8
        self.state.set("demo_invite", {
            "enabled": True, "salt": salt,
            "code_hash": _hash_password("legacy-code", salt)})
        self.state.set("demo_invites", [{
            "id": "old1", "label": "Guest", "salt": salt,
            "code_hash": _hash_password("frank-code-1", salt),
            "created_at": "2026-12-08T00:00:00Z", "status": "unused",
            "redeemed_by": "", "redeemed_at": ""}])
        ok, _ = self.auth.create_user("Guest", "guest demo pw",
                                      invite_label="Guest")
        self.assertTrue(ok)
        # First read under 10.11.0: codes gone, account intact.
        self.assertEqual(self.auth.list_invite_codes(), [])
        self.assertIsNone(
            self.auth.verify_invite_code("legacy-code", "invite|1.1.1.1"))
        self.assertIsNone(
            self.auth.verify_invite_code("frank-code-1", "invite|1.1.1.1"))
        self.assertIsNotNone(
            self.auth.verify_user("Guest", "guest demo pw", "guest|1.1.1.1"))
        self.assertTrue(self.auth.demo_creation_enabled)
        # The reset stamps once: new codes survive later reads.
        self.auth.add_invite_code("GuestTwo")
        self.assertEqual(len(self.auth.list_invite_codes()), 1)
        self.assertEqual(len(Auth(self.state).list_invite_codes()), 1)

    def test_code_required_no_code_no_account(self):
        # No codes exist: every verification refuses, blank
        # included.
        self.assertIsNone(self.auth.verify_invite_code("", "invite|2.2.2.2"))
        self.assertIsNone(self.auth.verify_invite_code("anything", "invite|2.2.2.2"))
        self.assertFalse(self.auth.demo_invite_set)
        _ok, _m, code = self.auth.add_invite_code("Guest")
        # Blank/wrong still refuse; only the real code passes.
        self.assertIsNone(self.auth.verify_invite_code("", "invite|2.2.2.2"))
        self.assertIsNone(self.auth.verify_invite_code("XXXX-XXXX-XXXX-XXXX", "invite|2.2.2.2"))
        self.assertTrue(self.auth.verify_invite_code(code, "invite|2.2.2.2"))

    def test_auto_generated_format_and_uniqueness(self):
        codes = set()
        for i in range(25):
            ok, _m, code = self.auth.add_invite_code(f"Person {i}")
            self.assertTrue(ok)
            self.assertRegex(code, CODE_RE)
            codes.add(code)
        self.assertEqual(len(codes), 25)

    def test_supplied_code_is_ignored(self):
        ok, _m, code = self.auth.add_invite_code("Guest", "my-own-code")
        self.assertTrue(ok)
        self.assertNotEqual(code, "my-own-code")
        self.assertIsNone(
            self.auth.verify_invite_code("my-own-code", "invite|3.3.3.3"))
        self.assertTrue(self.auth.verify_invite_code(code, "invite|3.3.3.3"))

    def test_code_matches_case_and_separator_insensitive(self):
        _ok, _m, code = self.auth.add_invite_code("Guest")
        typed = code.replace("-", "").lower()
        self.assertTrue(self.auth.verify_invite_code(typed, "invite|4.4.4.4"))
        spaced = code.replace("-", " ")
        self.assertTrue(self.auth.verify_invite_code(spaced, "invite|4.4.4.4"))

    def test_one_time_and_revoke_still_hold(self):
        _ok, _m, code = self.auth.add_invite_code("Guest")
        self.auth.create_user("Guest", "guest demo pw")
        self.assertIsNotNone(self.auth.redeem_invite_code(code, "Guest"))
        self.assertIsNone(self.auth.redeem_invite_code(code, "Viewer"))
        _ok, _m, code2 = self.auth.add_invite_code("GuestTwo")
        invite_id = [i for i in self.auth.list_invite_codes()
                     if i["label"] == "GuestTwo"][0]["id"]
        ok, _ = self.auth.revoke_invite_code(invite_id)
        self.assertTrue(ok)
        self.assertIsNone(self.auth.verify_invite_code(code2, "invite|5.5.5.5"))


class InviteLifecycleList(Patch8Base):
    def setUp(self):
        super().setUp()
        self.state = AppState(self.install / "app-state.json")
        self.auth = Auth(self.state)
        self.auth.create_admin("Admin", "admin-pass-123")
        _ok, _m, self.code = self.auth.add_invite_code("Guest")

    def only(self):
        listed = self.auth.list_invite_codes()
        self.assertEqual(len(listed), 1)
        return listed[0]

    def test_lifecycle_transitions(self):
        inv = self.only()
        self.assertEqual(inv["lifecycle"], "pending")
        self.assertEqual(inv["label"], "Guest")
        self.assertEqual(inv["username"], "")
        # Redeem: username chosen is recorded.
        self.auth.create_user("FrankD", "guest demo pw", invite_label="Guest")
        self.auth.redeem_invite_code(self.code, "FrankD")
        inv = self.only()
        self.assertEqual(inv["lifecycle"], "redeemed")
        self.assertEqual(inv["username"], "FrankD")
        self.assertTrue(inv["redeemed_at"])
        self.assertTrue(inv["account_exists"])
        self.assertTrue(inv["account_enabled"])
        # Disable the redeemed account from the list.
        ok, _ = self.auth.set_user_enabled("FrankD", False)
        self.assertTrue(ok)
        inv = self.only()
        self.assertEqual(inv["lifecycle"], "disabled")
        self.assertFalse(inv["account_enabled"])
        # Delete the account: lifecycle shows deleted.
        ok, _ = self.auth.delete_user("FrankD")
        self.assertTrue(ok)
        inv = self.only()
        self.assertEqual(inv["lifecycle"], "deleted")
        self.assertFalse(inv["account_exists"])
        # Delete the record: the row is gone.
        ok, _ = self.auth.delete_invite_record(inv["id"])
        self.assertTrue(ok)
        self.assertEqual(self.auth.list_invite_codes(), [])

    def test_revoke_then_delete_record(self):
        inv = self.only()
        ok, _ = self.auth.revoke_invite_code(inv["id"])
        self.assertTrue(ok)
        self.assertEqual(self.only()["lifecycle"], "revoked")
        ok, _ = self.auth.delete_invite_record(inv["id"])
        self.assertTrue(ok)
        self.assertEqual(self.auth.list_invite_codes(), [])

    def test_delete_record_never_touches_account(self):
        self.auth.create_user("FrankD", "guest demo pw")
        self.auth.redeem_invite_code(self.code, "FrankD")
        ok, message = self.auth.delete_invite_record(self.only()["id"])
        self.assertTrue(ok)
        self.assertIn("not touched", message)
        self.assertIsNotNone(
            self.auth.verify_user("FrankD", "guest demo pw", "f|1.1.1.1"))

    def test_security_page_shows_lifecycle_and_controls(self):
        self.auth.create_user("FrankD", "guest demo pw")
        self.auth.redeem_invite_code(self.code, "FrankD")
        page = templates.config_page(
            {}, {}, {}, {}, "csrf-token", section="Security",
            users=self.auth.list_users(), admin_username="Admin",
            demo_creation_enabled=True, demo_invite_set=True,
            demo_invites=self.auth.list_invite_codes())
        self.assertIn("Guest", page)
        self.assertIn("Redeemed", page)
        self.assertIn("FrankD", page)
        self.assertIn("Disable account", page)
        self.assertIn("Delete account", page)
        self.assertIn("Delete record", page)
        self.assertIn("Create an invite", page)
        # No typed-code field survives the redesign.
        self.assertNotIn("Shared invite code", page)
        self.assertNotIn("Invite code (optional)", page)


class EtaHold(Patch8Base):
    def test_hold_eta_counts_down(self):
        self.assertEqual(hold_eta(600, 1000.0, 1030.0), 570)
        self.assertEqual(hold_eta(600, 1000.0, 2000.0), 0)
        self.assertIsNone(hold_eta(None, 1000.0, 1030.0))

    def test_percent_unchanged_keeps_countdown_not_tbd(self):
        keep_encode_live(self)
        # Sample 1: live percent + ETA.
        write_progress13(self, percent=25.7, progress_age=2, eta=2100)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc["eta_seconds"])
        first_eta = enc["eta_seconds"]
        # Sample 2: percent unchanged for 90s (walk-starved
        # reporting), heartbeat fresh, CPU active. The ETA
        # must hold its countdown, never flip to TBD, and
        # the card must not claim "No progress reported".
        write_progress13(self, percent=25.7, progress_age=90, eta=2100,
                         heartbeat=True, cpu_active=True)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc["eta_seconds"])
        self.assertLessEqual(enc["eta_seconds"], first_eta)
        self.assertIsNone(enc["stale_seconds"])
        self.assertTrue(enc["percent_stalled"] or enc["reporting_delayed"])

    def test_reporting_dead_still_tbd_and_checking(self):
        keep_encode_live(self)
        write_progress13(self, percent=25.7, progress_age=2, eta=2100)
        self.reader.now_encoding()
        write_progress13(self, percent=25.7, stamp_age=300,
                         progress_age=300, eta=2100)
        enc = self.reader.now_encoding()
        self.assertIsNone(enc["eta_seconds"])
        self.assertIsNotNone(enc["stale_seconds"])


class UpdaterStagingClear(unittest.TestCase):
    def test_staging_cleared_at_startup(self):
        sys.path.insert(0, str(V10 / "updater_app"))
        import tempfile
        import updater
        with tempfile.TemporaryDirectory() as td:
            staging = Path(td) / ".update-staging"
            stale = staging / "app-backup" / "convertarr_app"
            stale.mkdir(parents=True)
            (stale / "leftover.py").write_text("stale", encoding="utf-8")
            updater._clear_staging(staging)
            self.assertTrue(staging.exists())
            self.assertFalse(stale.exists())
            # swap onto the cleared staging works (the
            # WinError 183 shape: backup dir pre-exists).
            v10_dir = Path(td) / "v10"
            (v10_dir / "convertarr_app").mkdir(parents=True)
            (v10_dir / "convertarr_app" / "app.py").write_text("old", encoding="utf-8")
            payload = Path(td) / "payload"
            (payload / "convertarr_app").mkdir(parents=True)
            (payload / "convertarr_app" / "app.py").write_text("new", encoding="utf-8")
            updater.swap_app_files(payload, v10_dir, staging)
            self.assertEqual(
                (v10_dir / "convertarr_app" / "app.py").read_text(encoding="utf-8"), "new")
            # And a second swap over the existing backup works.
            updater.swap_app_files(payload, v10_dir, staging)


class Patch14Statics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = (FILES / "Encode-Automation-v10.11.0.ps1").read_text(
            encoding="ascii")

    def test_version(self):
        self.assertIn('$ScriptVersion = "10.11.0"', self.master)

    def test_normalized_result_everywhere(self):
        self.assertIn("function New-EncodeResult", self.master)
        self.assertIn("function ConvertTo-EncodeResult", self.master)
        self.assertIn("function Get-EncodeResultField", self.master)
        # The crash shape is gone: no bare success return.
        self.assertNotIn(
            "return @{ ExitCode = $finalExitCode; TimedOut = $false; Error = $null }",
            self.master)
        self.assertIn("New-EncodeResult -ExitCode $finalExitCode", self.master)
        self.assertEqual(
            self.master.count("ConvertTo-EncodeResult (Invoke-HandBrakeEncode"), 2)

    def test_runspace_transport(self):
        self.assertIn("[runspacefactory]::CreateRunspace()", self.master)
        self.assertIn("dotnet-async-runspace", self.master)
        self.assertIn("SessionStateProxy.SetVariable", self.master)
        # The main-runspace timer is gone.
        self.assertNotIn("$progressTimer.Start()", self.master)
        self.assertNotIn("Register-ObjectEvent -InputObject $progressTimer",
                         self.master)

    def test_watchdog_never_throws(self):
        self.assertIn("WatchdogError", self.master)
        self.assertIn("watchdog errors never fail an encode", self.master)

    def test_sync_keys_all_initialized(self):
        # Every $sync.X / $encodeSync.X read in the master
        # must be initialized in the sync literal (StrictMode
        # throws on a missing hashtable key — the Patch 14
        # crash class).
        used = set(re.findall(r"\$(?:sync|encodeSync)\.(\w+)", self.master))
        m = re.search(r"\$encodeSync = \[hashtable\]::Synchronized\(@\{(.*?)\n    \}\)",
                      self.master, re.S)
        self.assertIsNotNone(m)
        init = set(re.findall(r"(\w+) =", m.group(1)))
        self.assertEqual(used - init, set())

    def test_updater_versions(self):
        updater = (V10 / "updater_app" / "updater.py").read_text(encoding="utf-8")
        self.assertIn('TO_VERSION = "10.12.1"', updater)
        self.assertIn('FROM_VERSION = "10.12.0"', updater)
        self.assertIn("bak-v10120", updater)
        self.assertIn("_clear_staging(staging)", updater)


if __name__ == "__main__":
    unittest.main()


class AttentionReset(unittest.TestCase):
    """Patch 14 (Dec 2026): Needs Attention
    starts fresh on install — every category cleared,
    nothing deleted or unmonitored, items re-derive on
    the next scan / Run All."""

    def setUp(self):
        import tempfile
        from unittest import mock
        self.mock = mock
        self.tmp = tempfile.TemporaryDirectory()
        self.install = Path(self.tmp.name) / "EncodeAutomation"
        (self.install / "v10").mkdir(parents=True)
        self.media = self.install / "media"
        self.media.mkdir()
        cfg = {"Settings": {
            "WatchFolders": [str(self.media)],
            "StateFile": str(self.install / "state.json"),
            "LogFile": str(self.install / "encode.log"),
            "HandBrakeLog": str(self.install / "handbrake.log"),
            "ModeMigration": "10.11.0",
        }, "Secrets": {}}
        (self.install / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        # Real files a below-gate close would delete: the
        # reset must leave every byte in place.
        self.original = self.media / "Held Movie (2020).mkv"
        self.output = self.media / "Held Movie (2020).mp4"
        self.original.write_bytes(b"ORIGINAL" * 100)
        self.output.write_bytes(b"OUTPUT" * 50)
        self.blocked_original = self.media / "Blocked Movie (2021).mkv"
        self.blocked_original.write_bytes(b"BLOCKED" * 80)
        state = {
            "Processed": [{"Key": "k1", "Path": str(self.original),
                           "OutputPath": str(self.output)}],
            "Retries": [],
            "Flagged": [{"Key": "k2", "Path": str(self.blocked_original),
                         "Reason": "foreign audio"}],
            "Placements": [
                {"OriginalPath": str(self.original),
                 "OutputPath": str(self.output),
                 "OriginalKey": f"{self.original}|800|1",
                 "OutputKey": f"{self.output}|300|1",
                 "UnmonitorStatus": "BelowGate",
                 "PlacedAt": "2026-12-08 10:00:00",
                 "ArrKind": "Radarr", "MovieId": 7},
                {"OriginalPath": str(self.blocked_original),
                 "OutputPath": str(self.media / "Blocked Movie (2021).mp4"),
                 "ReplaceStatus": "Blocked",
                 "ReplaceError": "file in use",
                 "PlacedAt": "2026-12-08 11:00:00",
                 "ArrKind": "Radarr", "MovieId": 8},
            ],
        }
        (self.install / "state.json").write_text(json.dumps(state), encoding="utf-8")
        (self.install / "pending-retag.json").write_text(json.dumps(
            [{"Path": str(self.original), "Key": "k3"}]), encoding="utf-8")
        (self.install / "queue.json").write_text(json.dumps({
            "UpdatedAt": "2026-12-08T20:00:00+00:00", "Entries": []}), encoding="utf-8")
        app_state = AppState(self.install / "v10" / "app_state.json")
        app_state.set("setup_completed", True)
        app_state.set("compliance_results", {
            "format-census": {
                "non_mp4_video": 3, "unknown_video_exts": [".avi"],
                "findings": [{"id": "census:.avi", "title": "Non-MP4",
                              "detail": "3 files", "fix": "ignore"}]},
            "video-compliance": {
                "findings": [{"id": "video:x", "title": "Bad codec",
                              "detail": "x", "fix": "requeue",
                              "path": str(self.original)}]},
        })
        app_state.set("compliance_ignored", {"census:.avi": "2026-12-08"})
        self.queue_entry = {"title": "Stuck Show S01E01", "series_id": 42,
                            "episode_id": 1001, "state": "importBlocked",
                            "message": "TheXEM mapping unconfirmed",
                            "output_path": ""}
        self.arr_calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def _make_app(self):
        from convertarr_app.arr_client import ArrClient
        from convertarr_app.server import ConvertarrApp
        from convertarr_app.supervisor import EncoderSupervisor
        supervisor = EncoderSupervisor(
            self.install, command_override=[sys.executable, "-c",
                                            "import time; time.sleep(30)"])
        def fake_queue_blocked(_self):
            return [dict(self.queue_entry)]
        def fake_request(_self, service, method, path, body=None):
            self.arr_calls.append((service, method, path))
            return {}
        queue_patch = self.mock.patch.object(
            ArrClient, "queue_blocked", fake_queue_blocked)
        request_patch = self.mock.patch.object(
            ArrClient, "request", fake_request)
        queue_patch.start()
        request_patch.start()
        try:
            app = ConvertarrApp(self.install, supervisor=supervisor)
        except Exception:
            queue_patch.stop()
            request_patch.stop()
            raise
        app._test_queue_patch = queue_patch
        app._test_request_patch = request_patch
        return app

    def _stop_app(self, app):
        app._test_queue_patch.stop()
        app._test_request_patch.stop()
        try:
            app.supervisor.stop()
        except Exception:
            pass

    def test_reset_clears_every_category_and_touches_nothing(self):
        app = self._make_app()
        try:
            # Compliance: results + findings + ignores gone.
            self.assertEqual(app.compliance.results(), {})
            self.assertEqual(app.compliance_findings(), [])
            self.assertEqual(
                app.app_state.get("compliance_ignored"), {})
            # First-Run is back.
            self.assertFalse(app.app_state.get("setup_completed"))
            self.assertEqual(
                app.app_state.get("attention_reset_patch14"), "10.11.0")
            # Derived holds dismissed: no rows, honest counts.
            data = app.attention_data()
            self.assertEqual(data["below_gate"], [])
            self.assertEqual(data["replace_blocked"], [])
            self.assertEqual(data["queue_blocked"], [])
            self.assertEqual(data["compliance"], [])
            counts = app.status()["counts"]
            self.assertEqual(counts["below_gate"], 0)
            self.assertEqual(counts["replace_blocked"], 0)
            self.assertEqual(counts["queue_blocked"], 0)
            self.assertEqual(counts["compliance"], 0)
            # Nothing deleted, nothing unmonitored, encoder
            # state (incl. Flagged — the encoder clears its
            # own at startup) byte-identical.
            self.assertEqual(self.original.read_bytes(), b"ORIGINAL" * 100)
            self.assertEqual(self.output.read_bytes(), b"OUTPUT" * 50)
            self.assertEqual(
                self.blocked_original.read_bytes(), b"BLOCKED" * 80)
            state = json.loads((self.install / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(len(state["Placements"]), 2)
            self.assertEqual(len(state["Processed"]), 1)
            self.assertEqual(len(state["Flagged"]), 1)
            mutations = [c for c in self.arr_calls
                         if c[1] in ("PUT", "POST", "DELETE")]
            self.assertEqual(mutations, [])
        finally:
            self._stop_app(app)

    def test_items_resurface_on_next_scan_and_run_all(self):
        app = self._make_app()
        try:
            self.assertEqual(app.attention_data()["below_gate"], [])
            # The encoder's next scan lands a newer snapshot:
            # still-applicable holds re-derive visibly.
            future = datetime.fromtimestamp(
                time.time() + 120, timezone.utc).isoformat()
            qpath = self.install / "queue.json"
            qpath.write_text(json.dumps({
                "UpdatedAt": future, "Entries": []}), encoding="utf-8")
            os.utime(qpath, (time.time() + 120, time.time() + 120))
            data = app.attention_data()
            self.assertEqual(len(data["below_gate"]), 1)
            self.assertEqual(len(data["replace_blocked"]), 1)
            self.assertEqual(len(data["queue_blocked"]), 1)
            # Run All regenerates findings from scratch.
            from convertarr_app.compliance import ComplianceRunner
            runner = ComplianceRunner(
                app.config, app.app_state, reader=app.reader,
                lister_fn=lambda: [self.original])
            runner.run_format_census()
            runner._thread.join(timeout=10)
            result = app.compliance.results()["format-census"]
            self.assertEqual(result["non_mp4_video"], 1)
            findings = app.compliance_findings()
            self.assertTrue(any(f["id"] == "census:.mkv"
                                for f in findings), findings)
        finally:
            self._stop_app(app)

    def test_reset_fires_once(self):
        app = self._make_app()
        self._stop_app(app)
        app2 = self._make_app()
        try:
            # Second start: no re-dismissal (snapshot already
            # newer than the reset), marker unchanged.
            future = datetime.fromtimestamp(
                time.time() + 120, timezone.utc).isoformat()
            qpath = self.install / "queue.json"
            qpath.write_text(json.dumps({
                "UpdatedAt": future, "Entries": []}), encoding="utf-8")
            os.utime(qpath, (time.time() + 120, time.time() + 120))
            self.assertEqual(len(app2.attention_data()["below_gate"]), 1)
            self.assertEqual(
                app2.app_state.get("attention_reset_patch14"), "10.11.0")
        finally:
            self._stop_app(app2)
