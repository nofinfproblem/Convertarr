"""Patch 12 tests (Convertarr 10.10.0).

BREAK (Dec 8, root cause corrected 13:43 MST): HandBrake was
NOT hung — it reached 74.38% on Little Italy while progress
reporting froze at 22.9% (progress-json UpdatedAt stale
20 min, log silent 29 min, join scans stopped, ETA looping
38:55 <-> 38:59). The encoder poll loop blocked in a
join-scan walk; reporting lived in that loop.

Patch 12: progress reporting moves to a 5s timer that reads
the HandBrake log tail directly (PS harness covers the
encoder side); the watchdog kills only when percent advance
AND log growth AND CPU activity are all dead; CPU-active
with stale reporting reads "reporting delayed — encode
still running"; ETA never counts up while the percent
stands still; posters bind to the file's actual series
(exact-year + year-field identity, ambiguity falls back to
initials); invite codes are one-time, named, revocable;
demo accounts list invite/created/last-login beside
Disable/Delete; stall-flagged files get Retry encode /
Skip & Ignore.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import os
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from convertarr_app import templates  # noqa: E402
from convertarr_app.actions import Actions  # noqa: E402
from convertarr_app.arr_client import ArrClient  # noqa: E402
from convertarr_app.auth import AppState, Auth  # noqa: E402
from convertarr_app.state_reader import smooth_eta  # noqa: E402
from test_patch8 import Patch8Base  # noqa: E402
from test_patch9 import dash_status  # noqa: E402

V10 = Path(__file__).resolve().parent.parent


def write_progress(base, percent=22.9, age=0, cpu_active=None,
                   reporting_delayed=None, eta=2339):
    now = datetime.now(timezone.utc).timestamp() - age
    payload = {
        "State": "Encoding",
        "Path": str(base.media / "Little Italy (2018).mkv"),
        "Name": "Little Italy (2018).mkv",
        "Percent": percent,
        "Fps": 51.6,
        "EtaSeconds": eta,
        "StartedAt": datetime.fromtimestamp(now - 1800, timezone.utc).isoformat(),
        "UpdatedAt": datetime.fromtimestamp(now, timezone.utc).isoformat(),
    }
    if cpu_active is not None:
        payload["HbCpuActive"] = cpu_active
    if reporting_delayed is not None:
        payload["ReportingDelayed"] = reporting_delayed
    p = base.install / "encoding-progress.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    os.utime(p, (now, now))
    return p


def keep_encode_live(base):
    """HandBrake log fresh + encoder log shows the start, so a
    stale progress stamp still reads Encoding (Patch 8 rule)."""
    (base.install / "handbrake.log").write_text(
        "Encoding: task 1 of 1, 22.90 % (51.60 fps, avg 51.60 fps, ETA 00h38m59s)\r", encoding="utf-8")
    (base.install / "encode.log").write_text(
        "[2026-12-08 13:03:47] [INFO] HandBrake starting: -i Little Italy (2018).mkv\n", encoding="utf-8")


class EtaSmoothing(unittest.TestCase):
    def test_eta_never_counts_up_while_percent_frozen(self):
        # Dec 8: 38:55 <-> 38:59 loop at a frozen 22.9%.
        out = smooth_eta(2335, 1000.0, 22.9, 2339, 22.9, 1005.0)
        self.assertLessEqual(out, 2335)

    def test_percent_advance_rebases_eta(self):
        out = smooth_eta(2335, 1000.0, 22.9, 2400, 25.0, 1005.0)
        self.assertEqual(out, 2400)

    def test_no_prev_no_clamp(self):
        self.assertEqual(smooth_eta(None, None, None, 900, 10.0, 5.0), 900)
        self.assertIsNone(smooth_eta(900, 0.0, 10.0, None, 10.0, 5.0))


class ProgressHonesty(Patch8Base):
    def test_stale_stamp_reports_stale_seconds_and_tbd_eta(self):
        keep_encode_live(self)
        write_progress(self, age=120)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc)
        self.assertGreaterEqual(enc["stale_seconds"], 60)
        self.assertIsNone(enc["eta_seconds"])
        self.assertFalse(enc["reporting_delayed"])

    def test_cpu_active_frozen_percent_is_reporting_delayed_not_stale(self):
        keep_encode_live(self)
        write_progress(self, cpu_active=True)
        path = str(self.media / "Little Italy (2018).mkv")
        self.reader._percent_watch = (path, 22.9, time.time() - 300)
        enc = self.reader.now_encoding()
        self.assertTrue(enc["reporting_delayed"])
        self.assertIsNone(enc["stale_seconds"])
        # Patch 14: the ETA holds its countdown between
        # samples instead of dropping to TBD.
        self.assertIsNotNone(enc["eta_seconds"])

    def test_encoder_reporting_delayed_flag_surfaces(self):
        keep_encode_live(self)
        write_progress(self, cpu_active=True, reporting_delayed=True)
        enc = self.reader.now_encoding()
        self.assertTrue(enc["reporting_delayed"])
        self.assertTrue(enc["hb_cpu_active"])

    def test_progress_writes_resume_clears_stale(self):
        # Simulated reader stall, then reporting resumes at
        # the percent HandBrake actually reached (74.38%).
        keep_encode_live(self)
        write_progress(self, age=120)
        self.assertIsNotNone(self.reader.now_encoding()["stale_seconds"])
        write_progress(self, percent=74.38, age=0)
        enc = self.reader.now_encoding()
        self.assertEqual(enc["progress"], 74.38)
        self.assertIsNone(enc["stale_seconds"])

    def test_card_says_reporting_delayed(self):
        status = dash_status(None)
        status["now_encoding"] = {
            "name": "Little Italy (2018).mkv", "path": "M:\\Little Italy (2018).mkv",
            "progress": 22.9, "eta_seconds": None, "paused": False,
            "phase": "", "stale_seconds": None, "reporting_delayed": True,
            "hb_cpu_active": True, "size_mb": 8681.3,
            "started_at": "2026-12-08 13:03:47",
        }
        body = templates.dashboard_page(
            status, {"pending": [], "flagged": [], "below_gate": [],
                     "replace_blocked": [], "queue_blocked": [],
                     "compliance": []}, [], [], "csrf")
        self.assertIn("Progress reporting delayed", body)
        self.assertIn("still running", body)

    def test_card_says_checking_when_stale(self):
        status = dash_status(None)
        status["now_encoding"] = {
            "name": "Little Italy (2018).mkv", "path": "M:\\Little Italy (2018).mkv",
            "progress": 22.9, "eta_seconds": None, "paused": False,
            "phase": "", "stale_seconds": 1250, "reporting_delayed": False,
            "hb_cpu_active": False, "size_mb": 8681.3,
            "started_at": "2026-12-08 13:03:47",
        }
        body = templates.dashboard_page(
            status, {"pending": [], "flagged": [], "below_gate": [],
                     "replace_blocked": [], "queue_blocked": [],
                     "compliance": []}, [], [], "csrf")
        self.assertIn("No progress reported for 20m", body)
        self.assertIn("checking", body)


class PosterBinding(Patch8Base):
    def client_with(self, series):
        client = ArrClient(self.config, self.install)
        client.configured = lambda kind: kind == "Sonarr"
        client.series = lambda refresh=False: series
        client.movies = lambda refresh=False: []
        return client

    def test_exact_year_folder_binds_anime_not_live_action(self):
        client = self.client_with([
            {"id": 7, "title": "One Piece", "year": 2023,
             "path": "\\\\NAS\\Media\\TV_Shows\\One Piece (2023)"},
            {"id": 3, "title": "One Piece", "year": 1999,
             "path": "\\\\NAS\\Media\\TV_Shows\\One Piece (1999)"},
        ])
        got = client.resolve_by_path(
            "M:\\TV_Shows\\One Piece (1999)\\Season 23\\One Piece - S23E01.mkv")
        self.assertEqual(got["series_id"], 3)

    def test_year_field_breaks_yearless_path_tie(self):
        client = self.client_with([
            {"id": 7, "title": "One Piece", "year": 2023,
             "path": "\\\\NAS\\Media\\TV_Shows\\One Piece"},
            {"id": 3, "title": "One Piece", "year": 1999,
             "path": "\\\\NAS\\Media\\TV_Shows\\One Piece"},
        ])
        got = client.resolve_by_path(
            "M:\\TV_Shows\\One Piece (1999)\\Season 23\\One Piece - S23E01.mkv")
        self.assertEqual(got["series_id"], 3)

    def test_ambiguous_title_falls_back_to_initials(self):
        client = self.client_with([
            {"id": 7, "title": "One Piece",
             "path": "\\\\NAS\\Media\\TV_Shows\\One Piece"},
            {"id": 3, "title": "One Piece",
             "path": "\\\\NAS\\Media\\TV_Shows\\One Piece"},
        ])
        got = client.resolve_by_path(
            "M:\\TV_Shows\\One Piece\\Season 1\\One Piece - S01E01.mkv")
        self.assertEqual(got["kind"], "")
        self.assertIsNone(got["series_id"])

    def test_unique_series_still_resolves(self):
        client = self.client_with([
            {"id": 3, "title": "One Piece", "year": 1999,
             "path": "\\\\NAS\\Media\\TV_Shows\\One Piece"},
        ])
        got = client.resolve_by_path(
            "M:\\TV_Shows\\One Piece (1999)\\Season 23\\One Piece - S23E01.mkv")
        self.assertEqual(got["series_id"], 3)


class OneTimeInvites(Patch8Base):
    def setUp(self):
        super().setUp()
        self.state = AppState(self.install / "app-state.json")
        self.auth = Auth(self.state)
        self.auth.create_admin("Admin", "admin-pass-123")

    def test_one_time_redemption_second_use_rejected(self):
        # Patch 14: codes are auto-generated (a supplied
        # code is ignored); the generated one is returned.
        ok, _, generated = self.auth.add_invite_code("Guest", "frank-code-1")
        self.assertTrue(ok)
        self.assertTrue(generated)
        self.assertNotEqual(generated, "frank-code-1")
        self.assertTrue(self.auth.verify_invite_code(generated, "invite|1.1.1.1"))
        redeemed = self.auth.redeem_invite_code(generated, "Guest")
        self.assertEqual(redeemed["label"], "Guest")
        self.assertEqual(redeemed["status"], "redeemed")
        self.assertIsNone(self.auth.verify_invite_code(generated, "invite|1.1.1.1"))
        self.assertIsNone(self.auth.redeem_invite_code(generated, "Viewer"))

    def test_verify_alone_never_burns_the_code(self):
        _ok, _m, code = self.auth.add_invite_code("GuestTwo")
        self.assertTrue(self.auth.verify_invite_code(code, "invite|2.2.2.2"))
        # Failed signup (no redemption): the code still works.
        self.assertTrue(self.auth.verify_invite_code(code, "invite|2.2.2.2"))

    def test_revoke_blocks_redemption(self):
        _ok, _m, code = self.auth.add_invite_code("GuestThree")
        invite_id = self.auth.list_invite_codes()[0]["id"]
        ok, _ = self.auth.revoke_invite_code(invite_id)
        self.assertTrue(ok)
        self.assertIsNone(self.auth.verify_invite_code(code, "invite|3.3.3.3"))
        self.assertIsNone(self.auth.redeem_invite_code(code, "GuestThree"))

    def test_name_label_and_history_persist(self):
        _ok, _m, code = self.auth.add_invite_code("Employee")
        self.auth.redeem_invite_code(code, "Coworker")
        listed = self.auth.list_invite_codes()
        self.assertEqual(listed[0]["label"], "Employee")
        self.assertEqual(listed[0]["status"], "redeemed")
        self.assertEqual(listed[0]["redeemed_by"], "Coworker")
        self.assertTrue(listed[0]["redeemed_at"])
        self.assertTrue(listed[0]["created_at"])

    def test_generated_code_returned_once_and_works(self):
        ok, _, generated = self.auth.add_invite_code("Viewer")
        self.assertTrue(ok)
        self.assertGreaterEqual(len(generated), 6)
        self.assertTrue(self.auth.verify_invite_code(generated, "invite|4.4.4.4"))
        # The stored record never carries the plaintext.
        raw = json.dumps(self.state.get("demo_invites"))
        self.assertNotIn(generated, raw)

    def test_legacy_shared_code_wiped_by_patch14_fresh_start(self):
        # Patch 14 fresh start: a Patch 8/12-era code is
        # wiped on first read, not migrated. Simulate the
        # pre-14 state (legacy hash + a Patch 12 list, no
        # reset stamp) and read.
        from convertarr_app.auth import _hash_password
        salt = "abcd" * 8
        self.state.set("demo_invite", {
            "enabled": True, "salt": salt,
            "code_hash": _hash_password("legacy-code", salt)})
        self.state.set("demo_invites", [{
            "id": "old1", "label": "Guest", "salt": salt,
            "code_hash": _hash_password("frank-code-1", salt),
            "created_at": "2026-12-08T00:00:00Z", "status": "unused",
            "redeemed_by": "", "redeemed_at": ""}])
        self.assertEqual(self.auth.list_invite_codes(), [])
        self.assertIsNone(self.auth.verify_invite_code("legacy-code", "invite|5.5.5.5"))
        self.assertIsNone(self.auth.verify_invite_code("frank-code-1", "invite|5.5.5.5"))
        self.assertTrue(self.auth.demo_creation_enabled)

    def test_redeemed_code_cannot_be_revoked(self):
        _ok, _m, code = self.auth.add_invite_code("Guest")
        self.auth.redeem_invite_code(code, "Guest")
        invite_id = self.auth.list_invite_codes()[0]["id"]
        ok, message = self.auth.revoke_invite_code(invite_id)
        self.assertFalse(ok)
        self.assertIn("already redeemed", message)


class DemoRevocation(Patch8Base):
    def setUp(self):
        super().setUp()
        self.state = AppState(self.install / "app-state.json")
        self.auth = Auth(self.state)
        self.auth.create_admin("Admin", "admin-pass-123")
        _ok, _m, code = self.auth.add_invite_code("Guest")
        invite = self.auth.verify_invite_code(code, "invite|6.6.6.6")
        ok, _ = self.auth.create_user("Guest", "guest demo pw",
                                      invite_label=invite["label"])
        self.assertTrue(ok)
        self.auth.redeem_invite_code(code, "Guest")

    def test_account_lists_invite_created_and_last_login(self):
        self.assertIsNotNone(
            self.auth.verify_user("Guest", "guest demo pw", "guest|6.6.6.6"))
        listed = self.auth.list_users()
        self.assertEqual(listed[0]["invite_label"], "Guest")
        self.assertGreater(listed[0]["created_at"], 0)
        self.assertGreater(listed[0]["last_login_at"], 0)

    def test_disable_blocks_login_and_kills_sessions(self):
        token = self.auth.create_session(False, "Guest", "readonly")
        self.assertTrue(self.auth.session_valid(token))
        ok, _ = self.auth.set_user_enabled("Guest", False)
        self.assertTrue(ok)
        self.assertIsNone(
            self.auth.verify_user("Guest", "guest demo pw", "guest|6.6.6.6"))
        self.assertFalse(self.auth.session_valid(token))

    def test_delete_removes_account_and_sessions(self):
        token = self.auth.create_session(False, "Guest", "readonly")
        ok, _ = self.auth.delete_user("Guest")
        self.assertTrue(ok)
        self.assertEqual(self.auth.list_users(), [])
        self.assertFalse(self.auth.session_valid(token))
        self.assertIsNone(
            self.auth.verify_user("Guest", "guest demo pw", "guest|6.6.6.6"))


class StallActions(Patch8Base):
    def actions(self):
        state = AppState(self.install / "app-state.json")
        return Actions(self.config, self.reader, None, state)

    def test_stall_retry_writes_requeue_request(self):
        target = self.media / "Little Italy (2018).mkv"
        target.write_bytes(b"x")
        r = self.actions().stall_retry(str(target))
        self.assertTrue(r["ok"], r)
        requests = json.loads(
            (self.install / "requeue-requests.json").read_text(encoding="utf-8"))
        self.assertEqual(requests[0]["Path"], str(target))
        self.assertIn("Retry encode", requests[0]["Reason"])

    def test_stall_ignore_writes_leave_entry(self):
        target = self.media / "Little Italy (2018).mkv"
        r = self.actions().stall_ignore(str(target))
        self.assertTrue(r["ok"], r)
        entries = json.loads(
            self.config.path_for("IgnoreListFile").read_text(encoding="utf-8"))
        self.assertEqual(entries[0]["Mode"], "leave")

    def test_stall_row_renders_retry_and_skip(self):
        body = templates.attention_rows({
            "pending": [], "below_gate": [], "replace_blocked": [],
            "queue_blocked": [], "compliance": [],
            "flagged": [{
                "Path": str(self.media / "Little Italy (2018).mkv"),
                "Reason": "Encode stalled twice - file may be damaged. "
                          "HandBrake made no progress for 5 minute(s) "
                          "on both attempts (last stall at 22.9%). "
                          "The original was kept.",
            }],
        }, "csrf")
        self.assertIn("Encode stalled — file may be damaged", body)
        self.assertIn("Retry encode", body)
        self.assertIn("Skip &amp; Ignore", body)
        self.assertIn("/attention/stall-retry", body)
        self.assertIn("/attention/stall-ignore", body)


class VersionTest(unittest.TestCase):
    def test_version_1090(self):
        self.assertEqual(templates.VERSION, "10.12.1")
        master = (V10.parent / "Encode-Automation-v10.10.0.ps1").read_text(
            encoding="utf-8-sig")
        self.assertIn('$ScriptVersion = "10.10.0"', master)
        self.assertIn("Test-EncodeStalled", master)
        self.assertIn("LastCpuActivityUtc", master)
        self.assertIn("ReportingDelayed", master)
        self.assertIn("StallWatchdogMinutes", master)


if __name__ == "__main__":
    unittest.main()
