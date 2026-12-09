"""Patch 13 tests (Convertarr 10.10.0).

Patch 12's primary fix FAILED live (Dec 8, 14:14 MST):
HandBrake at 6.25% (47.8 fps avg) while the Dashboard
showed 0.0% and "No progress reported for 3m". The 5s
timer read the HandBrake log tail, but progress reaches a
redirected stream in bursts (PS 5.1 native-output
buffering / C-runtime full-buffering) — the same burst
pattern as the original 22.9% -> 69.7% jump. Only the
multi-signal watchdog prevented a wrongful kill.

Patch 13: HandBrake launches via .NET Process with async
stdout/stderr reads (PS harness proves the transport with
a fake HandBrake emitting \\r chunks); the 1s timer
heartbeats UpdatedAt and stamps LastProgressUtc; the
card distinguishes live percent / percent unchanged but
reporting alive ("encoding…") / reporting dead
("checking…"); ETA prefers HandBrake's own ETA. Also (Dec 2026): the Dashboard subtitle line under
the heading is deleted.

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
from test_patch8 import Patch8Base  # noqa: E402
from test_patch9 import dash_status  # noqa: E402

V10 = Path(__file__).resolve().parent.parent
SUBTITLE = ("What Convertarr is doing right now, what needs your "
            "call, and what it finished while you were away.")


_last_progress_mtime_ns: dict[str, int] = {}


def _utime_progress(p, target_seconds):
    """Stamp the progress file's mtime, guaranteeing a fresh
    cache signature on every rewrite.

    The reader caches JSON keyed on (mtime_ns, size). Two
    writes inside one Windows system-clock tick (~15.6ms)
    stamp the identical mtime, and when the payload size
    also matches (6.25%->9.5% with heartbeat true->false
    nets zero bytes) the cache serves the FIRST payload —
    CI run #3: a percent advance read back as still
    stalled.

    CI run #4: a fixed +1ns nudge is not enough — NTFS
    stores mtimes at 100ns granularity, so the nudge
    rounds away and the stored value repeats. So stamp,
    READ BACK the stored mtime_ns, and while it still
    equals the previous stored value for this path, step
    further (1ms, then x10 up to 1s steps, 12 attempts
    max) until the stored signature actually differs.
    The step direction preserves ordering: an older
    target steps older, a newer/equal target steps newer.
    Intentionally older stamps (stamp_age) differ from
    the previous stamp by seconds, so they store
    verbatim on the first attempt.
    """
    target_ns = int(target_seconds * 1_000_000_000)
    key = str(p)
    previous_ns = _last_progress_mtime_ns.get(key)
    direction = -1 if (previous_ns is not None
                       and target_ns < previous_ns) else 1
    candidate_ns = target_ns
    bump_ns = 1_000_000  # 1ms: clears NTFS 100ns granularity
    stored_ns = candidate_ns
    for _ in range(12):
        os.utime(p, ns=(candidate_ns, candidate_ns))
        stored_ns = os.stat(p).st_mtime_ns
        if previous_ns is None or stored_ns != previous_ns:
            break
        candidate_ns += direction * bump_ns
        bump_ns = min(bump_ns * 10, 1_000_000_000)
    _last_progress_mtime_ns[key] = stored_ns


def write_progress13(base, percent=6.25, stamp_age=0, progress_age=2,
                     eta=2700, heartbeat=False, cpu_active=True):
    """A Patch 13 payload: fresh heartbeat stamp, percent last
    advanced progress_age seconds ago."""
    now = datetime.now(timezone.utc).timestamp()
    payload = {
        "State": "Encoding",
        "Path": str(base.media / "Little Italy (2018).mkv"),
        "Name": "Little Italy (2018).mkv",
        "Percent": percent,
        "Fps": 47.8,
        "EtaSeconds": eta,
        "StartedAt": datetime.fromtimestamp(now - 180, timezone.utc).isoformat(),
        "UpdatedAt": datetime.fromtimestamp(now - stamp_age, timezone.utc).isoformat(),
        "Heartbeat": heartbeat,
        "LastProgressUtc": datetime.fromtimestamp(
            now - progress_age, timezone.utc).isoformat(),
        "Transport": "dotnet-async",
        "HbCpuActive": cpu_active,
        "ReportingDelayed": False,
    }
    p = base.install / "encoding-progress.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    _utime_progress(p, now - stamp_age)
    return p


def keep_encode_live(base):
    (base.install / "handbrake.log").write_text(
        "Encoding: task 1 of 1, 6.25 % (47.80 fps, avg 47.80 fps, ETA 00h45m00s)\r", encoding="utf-8")
    (base.install / "encode.log").write_text(
        "[2026-12-08 14:10:45] [INFO] HandBrake starting: -i Little Italy (2018).mkv\n", encoding="utf-8")


class ThreeCardStates(Patch8Base):
    def test_live_percent_shows_hb_eta(self):
        keep_encode_live(self)
        write_progress13(self, percent=6.25, progress_age=2, eta=2700)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc)
        self.assertEqual(enc["progress"], 6.25)
        self.assertEqual(enc["eta_seconds"], 2700)
        self.assertFalse(enc["percent_stalled"])
        self.assertIsNone(enc["stale_seconds"])
        self.assertFalse(enc["reporting_delayed"])

    def test_percent_unchanged_reporting_alive_is_encoding(self):
        # The Dec 8 14:14 shape, now honest: heartbeat fresh,
        # percent has not advanced for 45s.
        keep_encode_live(self)
        write_progress13(self, percent=6.25, progress_age=45,
                         heartbeat=True)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc)
        self.assertTrue(enc["percent_stalled"])
        self.assertTrue(enc["heartbeat"])
        self.assertIsNone(enc["stale_seconds"])
        # Patch 14: CPU-active + percent unchanged reports
        # as reporting-delayed ("encoding..."), and the ETA
        # holds its countdown instead of flipping to TBD.
        self.assertTrue(enc["reporting_delayed"])
        self.assertEqual(enc["eta_seconds"], 2700)
        self.assertEqual(enc["progress"], 6.25)
        self.assertGreaterEqual(enc["progress_age_seconds"], 45)

    def test_reporting_dead_is_checking(self):
        keep_encode_live(self)
        write_progress13(self, percent=6.25, stamp_age=180,
                         progress_age=180)
        enc = self.reader.now_encoding()
        self.assertIsNotNone(enc)
        self.assertGreaterEqual(enc["stale_seconds"], 180)
        self.assertFalse(enc["percent_stalled"])
        self.assertIsNone(enc["eta_seconds"])

    def test_percent_advance_clears_stalled_state(self):
        keep_encode_live(self)
        write_progress13(self, percent=6.25, progress_age=45,
                         heartbeat=True)
        self.assertTrue(self.reader.now_encoding()["percent_stalled"])
        write_progress13(self, percent=9.5, progress_age=1, eta=2600)
        enc = self.reader.now_encoding()
        self.assertFalse(enc["percent_stalled"])
        self.assertEqual(enc["progress"], 9.5)
        self.assertEqual(enc["eta_seconds"], 2600)

    def test_same_tick_rewrite_gets_fresh_signature(self):
        # CI run #3 root cause: two writes inside one Windows
        # clock tick stamp the identical mtime; with an
        # identical payload size the reader's (mtime_ns, size)
        # cache served the first payload and a percent advance
        # read back as still stalled. CI run #4: the +1ns
        # nudge rounded away under NTFS 100ns mtime
        # granularity. The stamp helper must produce a
        # DISTINCT stored signature on a same-tick rewrite
        # (second > first — the exact step is filesystem
        # business), the reader must re-parse the advance,
        # and intentionally older stamps pass through exact.
        keep_encode_live(self)
        now = datetime.now(timezone.utc).timestamp()

        def payload(percent, progress_age, eta, heartbeat):
            return json.dumps({
                "State": "Encoding",
                "Path": str(self.media / "Little Italy (2018).mkv"),
                "Name": "Little Italy (2018).mkv",
                "Percent": percent,
                "Fps": 47.8,
                "EtaSeconds": eta,
                "StartedAt": datetime.fromtimestamp(
                    now - 180, timezone.utc).isoformat(),
                "UpdatedAt": datetime.fromtimestamp(
                    now, timezone.utc).isoformat(),
                "Heartbeat": heartbeat,
                "LastProgressUtc": datetime.fromtimestamp(
                    now - progress_age, timezone.utc).isoformat(),
                "Transport": "dotnet-async",
                "HbCpuActive": True,
                "ReportingDelayed": False,
            })

        # Same byte size (6.25->9.5 nets -1 char, true->false
        # +1): the cache key hinges on the mtime alone.
        first_payload = payload(6.25, 45, 2700, True)
        second_payload = payload(9.5, 1, 2600, False)
        self.assertEqual(len(first_payload), len(second_payload))
        p = self.install / "encoding-progress.json"
        target = 1_800_000_000.0
        p.write_text(first_payload, encoding="utf-8")
        _utime_progress(p, target)
        first = os.stat(p).st_mtime_ns
        self.assertTrue(self.reader.now_encoding()["percent_stalled"])
        # Same-tick rewrite: identical target stamp.
        p.write_text(second_payload, encoding="utf-8")
        _utime_progress(p, target)
        second = os.stat(p).st_mtime_ns
        self.assertGreater(second, first)
        enc = self.reader.now_encoding()
        self.assertFalse(enc["percent_stalled"])
        self.assertEqual(enc["progress"], 9.5)
        self.assertEqual(enc["eta_seconds"], 2600)
        _utime_progress(p, target - 300)
        self.assertEqual(os.stat(p).st_mtime_ns,
                         int((target - 300) * 1_000_000_000))

    def test_hb_eta_never_counts_up_without_advance(self):
        keep_encode_live(self)
        write_progress13(self, percent=6.25, progress_age=1, eta=2700)
        first = self.reader.now_encoding()
        self.assertEqual(first["eta_seconds"], 2700)
        # Same percent, HandBrake estimate jittered upward:
        # the smoothed ETA must not count up.
        write_progress13(self, percent=6.25, progress_age=3, eta=2900)
        second = self.reader.now_encoding()
        self.assertLessEqual(second["eta_seconds"], 2700)

    def test_legacy_payload_keeps_patch12_semantics(self):
        # No LastProgressUtc: CPU-active frozen percent still
        # reads reporting-delayed, never stale, never killed
        # by the card.
        keep_encode_live(self)
        now = datetime.now(timezone.utc).timestamp()
        payload = {
            "State": "Encoding",
            "Path": str(self.media / "Little Italy (2018).mkv"),
            "Name": "Little Italy (2018).mkv",
            "Percent": 22.9, "Fps": 51.6, "EtaSeconds": 2339,
            "StartedAt": datetime.fromtimestamp(now - 1800, timezone.utc).isoformat(),
            "UpdatedAt": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "HbCpuActive": True,
        }
        p = self.install / "encoding-progress.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        os.utime(p, (now, now))
        path = str(self.media / "Little Italy (2018).mkv")
        self.reader._percent_watch = (path, 22.9, time.time() - 300)
        enc = self.reader.now_encoding()
        self.assertTrue(enc["reporting_delayed"])
        self.assertIsNone(enc["stale_seconds"])
        self.assertFalse(enc["percent_stalled"])


class CardRendering(unittest.TestCase):
    def _body(self, now_enc):
        status = dash_status(None)
        status["now_encoding"] = now_enc
        return templates.dashboard_page(
            status, {"pending": [], "flagged": [], "below_gate": [],
                     "replace_blocked": [], "queue_blocked": [],
                     "compliance": []}, [], [], "csrf")

    def _enc(self, **kw):
        base = {
            "name": "Little Italy (2018).mkv",
            "path": "M:\\Little Italy (2018).mkv",
            "progress": 6.25, "eta_seconds": None, "paused": False,
            "phase": "", "stale_seconds": None,
            "reporting_delayed": False, "percent_stalled": False,
            "hb_cpu_active": True, "size_mb": 8681.3,
            "started_at": "2026-12-08 14:10:45",
        }
        base.update(kw)
        return base

    def test_card_says_encoding_when_percent_stalled(self):
        # Patch 14: "Encoding -" note + the held countdown.
        body = self._body(self._enc(percent_stalled=True, eta_seconds=2700))
        self.assertIn("Encoding —", body)
        self.assertIn("45:00", body)
        self.assertIn("6.2%", body)
        self.assertNotIn("No progress reported", body)
        self.assertNotIn("checking…", body)

    def test_card_says_checking_when_reporting_dead(self):
        body = self._body(self._enc(stale_seconds=180))
        self.assertIn("No progress reported for 3m", body)
        self.assertIn("checking…", body)

    def test_dashboard_subtitle_removed(self):
        body = self._body(self._enc(eta_seconds=2700))
        self.assertIn("<h2>Dashboard</h2>", body)
        self.assertNotIn(SUBTITLE, body)
        self.assertNotIn("What Convertarr is doing right now", body)

    def test_app_js_knows_percent_stalled(self):
        js = (V10 / "convertarr_app" / "static" / "app.js").read_text(
            encoding="utf-8")
        self.assertIn("percent_stalled", js)
        self.assertIn("encoding…", js)


class TransportStatics(unittest.TestCase):
    def test_encoder_uses_dotnet_async_transport(self):
        master = (V10.parent / "Encode-Automation-v10.11.0.ps1").read_text(
            encoding="utf-8")
        self.assertIn('$ScriptVersion = "10.11.0"', master)
        self.assertIn("BeginOutputReadLine", master)
        self.assertIn("BeginErrorReadLine", master)
        self.assertIn("OutputDataReceived", master)
        self.assertIn("ErrorDataReceived", master)
        self.assertIn("RedirectStandardOutput", master)
        self.assertIn("CreateNoWindow", master)
        # Patch 14: the transport runs on its own runspace.
        self.assertIn('Transport = `"dotnet-async-runspace`"', master)
        self.assertIn("[runspacefactory]::CreateRunspace()", master)
        self.assertIn("$tickWatch.ElapsedMilliseconds -lt 900", master)
        self.assertIn("ConvertFrom-HandBrakeProgressLine", master)
        self.assertNotIn("-RedirectStandardOutput $HandBrakeLog", master)
        self.assertNotIn("Start-Process -FilePath $HandBrakeCLI", master)

    def test_watchdog_unchanged(self):
        master = (V10.parent / "Encode-Automation-v10.11.0.ps1").read_text(
            encoding="utf-8")
        self.assertIn("function Test-EncodeStalled", master)
        self.assertIn("$StallWatchdogMinutes  = 5", master)
        self.assertIn("Encode stalled twice - file may be damaged", master)

    def test_make_patches_pure_deletion_reproduces(self):
        sys.path.insert(0, str(V10 / "updater_app"))
        import make_patches
        old = "alpha\nbravo\ncharlie\ndelta\necho\n"
        new = "alpha\nbravo\ndelta\necho\n"
        payload = make_patches.build_payload(old, new)
        self.assertEqual(
            make_patches.apply_patches(old, payload["patches"]), new)

    def test_version(self):
        self.assertEqual(templates.VERSION, "10.12.1")
        data = json.loads(
            (V10 / "updater_app" / "patches.json").read_text(encoding="utf-8"))
        self.assertEqual(data["from_version"], "10.12.0")
        self.assertEqual(data["to_version"], "10.12.1")
        self.assertEqual(data["payload_state"], "complete")


if __name__ == "__main__":
    unittest.main()
