"""Patch 7 poster-resolution tests (Dec 8 live defect).

Live evidence Dec 8 08:01 MST (Patch 6): Now Encoding for
"Recap (2027) - S01E01 - Episode 1.mkv" showed the initials
placeholder while all 15 Recently Converted entries showed real
posters. Recently Converted rows carry placement IDs; Now Encoding
resolves by path through the Sonarr/Radarr catalog. The catalog
was cached forever after first fetch and path misses were cached
too, so a series added after app start could never resolve.

Covers: a series added to Sonarr after the first catalog fetch
resolves on a later poll (encoding file shows its poster); an arr
item with no poster anywhere falls back to initials; a
future-dated series title ("Recap (2027)") parses/matches by path;
Up Next entries resolve through the same path.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from convertarr_app import templates  # noqa: E402
from convertarr_app.arr_client import ArrClient  # noqa: E402
from convertarr_app.config_store import ConfigStore  # noqa: E402

V10 = Path(__file__).resolve().parent.parent


class FakeConfig:
    """Minimal ConfigStore stand-in for ArrClient."""

    def __init__(self):
        self._settings = {
            "SonarrUrl": "http://sonarr.invalid:8989",
            "RadarrUrl": "http://radarr.invalid:7878",
            "ArrApiTimeoutSeconds": 5,
        }

    def settings(self):
        return dict(self._settings)

    def secret(self, name):
        return "test-key"


class CatalogStub:
    """request() replacement: catalog contents can grow mid-test."""

    def __init__(self):
        self.series_list = [
            {"id": 76, "title": "Old Show", "path": r"\\NAS\Media\TV_Shows\Old Show"},
        ]
        self.movie_list = []
        self.series_fetches = 0

    def __call__(self, kind, method, path, body=None, raw=False):
        if path == "/api/v3/series":
            self.series_fetches += 1
            return list(self.series_list)
        if path == "/api/v3/movie":
            return list(self.movie_list)
        raise RuntimeError(f"unexpected {kind} {method} {path}")


def make_client(stub):
    tmp = tempfile.mkdtemp()
    client = ArrClient(FakeConfig(), Path(tmp) / "posters")
    client.request = stub
    return client


class PosterResolutionTest(unittest.TestCase):
    def test_01_new_series_resolves_after_catalog_grows(self):
        stub = CatalogStub()
        client = make_client(stub)
        recap_path = r"M:\TV_Shows\Recap (2027)\Season 01\Recap (2027) - S01E01 - Episode 1.mkv"
        # First poll: Recap not in Sonarr yet -> miss.
        first = client.resolve_by_path(recap_path)
        self.assertEqual(first["kind"], "")
        # Sonarr imports the new series; the next poll must find it
        # without an app restart (the Dec 8 live defect). Live, the
        # catalog fetch predates the import by hours; backdate the
        # fetch stamp to simulate that passage of time.
        stub.series_list.append(
            {"id": 2401, "title": "Recap",
             "path": r"\\NAS\Media\TV_Shows\Recap (2027)"})
        client._catalog_fetched_at["Sonarr"] -= 3600
        second = client.resolve_by_path(recap_path)
        self.assertEqual(second["kind"], "Sonarr")
        self.assertEqual(second["series_id"], 2401)

    def test_02_future_dated_series_title_matches_by_path(self):
        stub = CatalogStub()
        stub.series_list.append(
            {"id": 2401, "title": "Recap",
             "path": r"\\NAS\Media\TV_Shows\Recap (2027)"})
        client = make_client(stub)
        resolved = client.resolve_by_path(
            r"M:\TV_Shows\Recap (2027)\Season 01\Recap (2027) - S01E01 - Episode 1.mkv")
        self.assertEqual(resolved["kind"], "Sonarr")
        self.assertEqual(resolved["series_id"], 2401)
        # A different 2027 series must not cross-match on the year.
        other = client.resolve_by_path(
            r"M:\TV_Shows\Other Show (2027)\Season 01\Other Show (2027) - S01E01.mkv")
        self.assertEqual(other["kind"], "")

    def test_03_no_poster_anywhere_falls_back_to_initials(self):
        # Arr resolves the item, but no poster file exists: the
        # thumbnail renders initials, never a broken <img>.
        item = {"name": "Recap (2027) - S01E01 - Episode 1.mkv",
                "arr_kind": "", "series_id": None, "movie_id": None}
        html = templates.thumb_html(item)
        self.assertNotIn("<img", html)
        self.assertIn("RS", html)
        # With identity resolved, the poster <img> renders (the
        # /poster route itself serves the placeholder JPEG while
        # fetching, so the img never 404s into initials).
        item.update({"arr_kind": "Sonarr", "series_id": 2401})
        html = templates.thumb_html(item)
        self.assertIn("/poster/sonarr/2401", html)

    def test_04_up_next_and_now_encoding_share_resolution(self):
        # Both surfaces enrich through resolve_by_path; a queued
        # file of the new series resolves the same way the
        # encoding file does.
        stub = CatalogStub()
        client = make_client(stub)
        queued = client.resolve_by_path(
            r"M:\TV_Shows\Old Show\Season 02\Old Show - S02E03.mkv")
        self.assertEqual(queued["series_id"], 76)
        stub.series_list.append(
            {"id": 2401, "title": "Recap",
             "path": r"\\NAS\Media\TV_Shows\Recap (2027)"})
        client._catalog_fetched_at["Sonarr"] -= 3600
        queued_new = client.resolve_by_path(
            r"M:\TV_Shows\Recap (2027)\Season 01\Recap (2027) - S01E02.mkv")
        self.assertEqual(queued_new["series_id"], 2401)


if __name__ == "__main__":
    unittest.main()
