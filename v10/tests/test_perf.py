"""Perf tweak tests: JSON caching, non-blocking posters/stats, derived-view invalidation."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from convertarr_app.arr_client import ArrClient
from convertarr_app.config_store import ConfigStore
from convertarr_app.state_reader import StateReader, mb


def bump_mtime(path: Path):
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


class ReaderFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.install = Path(self.tmp.name)
        self.config = ConfigStore(self.install)
        self.config.settings()  # materialize default config.json
        self.reader = StateReader(self.config)
        self.media = self.install / "media"
        self.media.mkdir()
        self.orig = self.media / "Show - S01E01.mkv"
        self.orig.write_bytes(b"x" * (5 * 1024 * 1024))
        self.out = self.media / "Show - S01E01.mp4"
        self.out.write_bytes(b"y" * (2 * 1024 * 1024))
        self.write_state()

    def tearDown(self):
        self.tmp.cleanup()

    def write_state(self, extra_placements=None, flagged=None):
        placements = [{
            "OriginalPath": str(self.orig), "OutputPath": str(self.out),
            "OriginalKey": f"{self.orig}|{5 * 1024 * 1024}|123",
            "OutputKey": f"{self.out}|{2 * 1024 * 1024}|124",
            "PlacedAt": "2026-12-07T10:00:00", "SourceQualityName": "Bluray-1080p",
            "UnmonitorStatus": "BelowGate", "ReplaceStatus": "Pending",
            "EpisodeIds": [101], "SeriesId": 76, "ArrKind": "Sonarr",
        }]
        placements.extend(extra_placements or [])
        state = {
            "Processed": [{"Key": f"k{i}", "Path": f"/m/f{i}.mp4"} for i in range(2000)],
            "Placements": placements,
            "Flagged": flagged or [],
        }
        path = self.install / "state.json"
        path.write_text(json.dumps(state), encoding="utf-8")
        bump_mtime(path)


class TestJsonCache(ReaderFixture):
    def test_cache_hit_avoids_reparse(self):
        self.reader.state()
        self.reader.flagged()  # warm the ignore-list read (batch 3: flagged() consults it once, then caches)
        before = self.reader.cache_stats()["parses"]
        for _ in range(5):
            self.reader.state()
            self.reader.placements()
            self.reader.flagged()
        after = self.reader.cache_stats()
        self.assertEqual(after["parses"], before)
        self.assertGreater(after["hits"], 0)

    def test_mtime_change_invalidates(self):
        self.assertEqual(len(self.reader.processed()), 2000)
        before = self.reader.cache_stats()["parses"]
        state = json.loads((self.install / "state.json").read_text(encoding="utf-8"))
        state["Processed"] = state["Processed"][:7]
        (self.install / "state.json").write_text(json.dumps(state), encoding="utf-8")
        bump_mtime(self.install / "state.json")
        self.assertEqual(len(self.reader.processed()), 7)
        self.assertEqual(self.reader.cache_stats()["parses"], before + 1)

    def test_pending_and_decisions_cached(self):
        pending = self.install / "pending-retag.json"
        pending.write_text(json.dumps([{"Path": "/m/a.mkv", "Key": "k1"}]), encoding="utf-8")
        bump_mtime(pending)
        self.assertEqual(len(self.reader.pending_retag()), 1)
        before = self.reader.cache_stats()["parses"]
        self.reader.pending_retag()
        self.reader.pending_retag()
        self.assertEqual(self.reader.cache_stats()["parses"], before)
        pending.write_text(json.dumps([]), encoding="utf-8")
        bump_mtime(pending)
        self.assertEqual(len(self.reader.pending_retag()), 0)


class TestBelowGateSizes(ReaderFixture):
    def test_recorded_sizes_preferred_no_stat_needed(self):
        pairs = self.reader.below_gate_pairs()
        self.assertEqual(len(pairs), 1)
        # Recorded 5 MB / 2 MB win over the 100/50-byte fixture files.
        self.assertEqual(pairs[0]["original_mb"], 5.0)
        self.assertEqual(pairs[0]["output_mb"], 2.0)

    def test_stat_fallback_fills_in_background(self):
        orig2 = self.media / "Other - S01E02.mkv"
        orig2.write_bytes(b"z" * 2048)
        out2 = self.media / "Other - S01E02.mp4"
        out2.write_bytes(b"z" * 1024)
        self.write_state(extra_placements=[{
            "OriginalPath": str(orig2), "OutputPath": str(out2),
            "OriginalKey": "dummy", "OutputKey": "dummy",
            "PlacedAt": "2026-12-07T11:00:00", "SourceQualityName": "DVD",
            "UnmonitorStatus": "BelowGate", "ReplaceStatus": "Pending",
            "EpisodeIds": [102], "SeriesId": 76, "ArrKind": "Sonarr",
        }])
        deadline = time.monotonic() + 5
        found = None
        while time.monotonic() < deadline:
            pairs = self.reader.below_gate_pairs()
            found = next((p for p in pairs if p["original_path"] == str(orig2)), None)
            if found and found["original_mb"] is not None and found["output_mb"] is not None:
                break
            time.sleep(0.05)
        self.assertIsNotNone(found)
        self.assertEqual(found["original_mb"], mb(2048))
        self.assertEqual(found["output_mb"], mb(1024))

    def test_derived_view_invalidates_on_state_change(self):
        self.assertEqual(len(self.reader.below_gate_pairs()), 1)
        self.assertEqual(len(self.reader.recently_converted()), 1)
        orig2 = self.media / "Two - S01E01.mkv"
        orig2.write_bytes(b"q" * 10)
        self.write_state(extra_placements=[{
            "OriginalPath": str(orig2), "OutputPath": str(self.out),
            "OriginalKey": f"{orig2}|{1024 * 1024}|9", "OutputKey": f"{self.out}|{1024}|9",
            "PlacedAt": "2026-12-07T12:00:00", "SourceQualityName": "DVD",
            "UnmonitorStatus": "BelowGate", "ReplaceStatus": "Pending",
            "EpisodeIds": [103], "SeriesId": 76, "ArrKind": "Sonarr",
        }])
        self.assertEqual(len(self.reader.below_gate_pairs()), 2)
        recent = self.reader.recently_converted()
        self.assertEqual(len(recent), 2)
        self.assertEqual(recent[0]["original_path"], str(orig2))  # newest first

    def test_status_summary_reflects_changes(self):
        sup = {"running": False, "paused": False}
        first = self.reader.status_summary(sup)
        self.assertEqual(first["counts"]["below_gate"], 1)
        self.assertEqual(first["counts"]["flagged"], 0)
        self.write_state(flagged=[{"Path": "/m/bad.mkv", "Reason": "foreign audio"}])
        second = self.reader.status_summary(sup)
        self.assertEqual(second["counts"]["flagged"], 1)
        self.assertEqual(second["counts"]["needs_attention"],
                         first["counts"]["needs_attention"] + 1)


class TestUpNextCache(ReaderFixture):
    def test_up_next_cached_until_state_changes(self):
        watch = self.install / "watch"
        watch.mkdir()
        (watch / "a.mkv").write_bytes(b"a" * 10)
        self.config.save({"WatchFolders": [str(watch)]}, {})
        first = self.reader.up_next()
        self.assertEqual([c["name"] for c in first], ["a.mkv"])
        (watch / "b.mkv").write_bytes(b"b" * 10)
        # Within TTL and unchanged state: cached view, no rescan.
        self.assertEqual([c["name"] for c in self.reader.up_next()], ["a.mkv"])
        # State change invalidates: rescan sees both.
        self.write_state()
        names = sorted(c["name"] for c in self.reader.up_next())
        self.assertEqual(names, ["a.mkv", "b.mkv"])


class GatedStub:
    """*arr stub whose responses are gated on a threading.Event.

    Every request records itself, signals `entered`, then blocks
    until `release` is set (30s backstop so teardown can never
    hang). Tests therefore assert event ordering — "the call
    returned while the stub was still blocked" — instead of
    wall-clock thresholds that flake on a loaded CI runner.
    """

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()
        self.paths: list[str] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                with outer._lock:
                    outer.paths.append(self.path)
                outer.entered.set()
                outer.release.wait(timeout=30)
                if self.path.startswith("/api/v3/series/76"):
                    body = json.dumps({"id": 76, "images": [
                        {"coverType": "poster", "url": "/MediaCover/76/poster.jpg"}]}).encode()
                    ctype = "application/json"
                elif self.path.startswith("/MediaCover/76/poster.jpg"):
                    body = b"\xff\xd8\xff" + b"poster-bytes"
                    ctype = "image/jpeg"
                elif self.path.startswith("/api/v3/system/status"):
                    body = json.dumps({"version": "5.0.0.3119"}).encode()
                    ctype = "application/json"
                else:
                    body = b"{}"
                    ctype = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def count(self, prefix: str) -> int:
        with self._lock:
            return sum(1 for p in self.paths if p.startswith(prefix))

    def stop(self):
        self.release.set()  # unblock any gated handler before shutdown
        self.httpd.shutdown()
        self.httpd.server_close()


class TestPosterNonBlocking(unittest.TestCase):
    def make_client(self, stub: GatedStub):
        tmp = tempfile.TemporaryDirectory()
        install = Path(tmp.name)
        config = ConfigStore(install)
        config.save({"SonarrUrl": f"http://127.0.0.1:{stub.port}"},
                    {"SonarrApiKey": "test-key"})
        client = ArrClient(config, install / "cache" / "posters")
        self.addCleanup(tmp.cleanup)
        return client

    def test_slow_arr_returns_placeholder_fast_then_caches(self):
        stub = GatedStub()  # release unset: every response blocks
        self.addCleanup(stub.stop)
        client = self.make_client(stub)
        # The call must return (placeholder path) even though the
        # stub cannot answer: result is None while the gate is shut.
        # No elapsed-time assertion — ordering is the proof. The
        # call returns after the 0.3s grace join regardless of how
        # the runner schedules threads, because the cache is empty
        # and the fetch cannot complete behind a shut gate.
        result = client.poster_path("Sonarr", 76)
        self.assertIsNone(result)
        self.assertFalse(stub.release.is_set())
        placeholder = client.placeholder_bytes()
        self.assertTrue(placeholder and placeholder[:2] == b"\xff\xd8")
        # The background fetch is in flight and blocked in the stub.
        self.assertTrue(stub.entered.wait(timeout=10),
                        "background poster fetch never reached the stub")
        self.assertEqual(stub.count("/api/v3/series/76"), 1)
        # A second call while blocked still returns the placeholder
        # path and starts no duplicate fetch.
        self.assertIsNone(client.poster_path("Sonarr", 76, wait=0))
        self.assertEqual(stub.count("/api/v3/series/76"), 1)
        # Release the stub: the background fetch completes and the
        # real poster lands in the cache. The 30s bound is only a
        # safety net for local HTTP hops after release — the pass
        # condition is the cached bytes, not a speed threshold.
        stub.release.set()
        deadline = time.monotonic() + 30
        landed = None
        while time.monotonic() < deadline:
            landed = client.poster_path("Sonarr", 76, wait=0)
            if landed:
                break
            time.sleep(0.05)
        self.assertIsNotNone(landed)
        self.assertIn(b"poster-bytes", landed.read_bytes())
        self.assertEqual(stub.count("/api/v3/series/76"), 1)

    def test_fast_arr_returns_poster_in_one_request(self):
        stub = GatedStub()
        self.addCleanup(stub.stop)
        client = self.make_client(stub)
        # Release the stub the moment the fetch arrives, so the
        # *arr answers promptly; one poster_path call must return
        # the real poster (not the placeholder). wait=10 is the
        # grace budget for that single call — completion is driven
        # by the release event, so runner load cannot flip the
        # outcome the way the 0.3s default grace could.
        releaser = threading.Thread(
            target=lambda: (stub.entered.wait(timeout=10), stub.release.set()),
            daemon=True)
        releaser.start()
        result = client.poster_path("Sonarr", 76, wait=10)
        releaser.join(timeout=10)
        self.assertIsNotNone(result)
        self.assertIn(b"poster-bytes", result.read_bytes())
        self.assertEqual(stub.count("/api/v3/series/76"), 1)

    def test_health_ttl_cache(self):
        stub = GatedStub()
        stub.release.set()  # health stub answers immediately
        self.addCleanup(stub.stop)
        client = self.make_client(stub)
        first = client.health()
        self.assertTrue(first["Sonarr"]["ok"])
        self.assertEqual(stub.count("/api/v3/system/status"), 1)
        # Within the TTL the cached value is served with no new
        # HTTP request — proven by request count and identity,
        # not by a sub-100ms wall-clock threshold.
        second = client.health()
        self.assertIs(second, first)
        self.assertEqual(stub.count("/api/v3/system/status"), 1)
        # Expire the entry deterministically (no 30s sleep): the
        # next call must refetch exactly once.
        client._ttl_cache["health"] = (time.monotonic() - 1, first)
        third = client.health()
        self.assertTrue(third["Sonarr"]["ok"])
        self.assertEqual(stub.count("/api/v3/system/status"), 2)


if __name__ == "__main__":
    unittest.main()
