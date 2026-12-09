"""Sonarr/Radarr API client: identity, posters, unmonitor/rescan, queue-blocked imports."""
from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config_store import ConfigStore

POSTER_GRACE_SECONDS = 0.3    # bounded wait so a fast local *arr lands in one request
POSTER_RETRY_SECONDS = 120.0  # backoff after a failed background fetch
HEALTH_TTL_SECONDS = 30.0
QUEUE_TTL_SECONDS = 60.0
EMBY_TTL_SECONDS = 3.0        # sessions are live state; keep the cache very short


# -- Emby in-use identity matching (Patch 6) --------------------------------
# The GUI close paths run the same item-matched check as the
# encoder's replace pass before deleting an original: exact path
# → same stem/folder version (.mkv↔.mp4) → episode identity
# (series title key + season/episode, multi-episode ranges, daily
# shows by air date) → movie (title key + year).

def _norm_media_path(value) -> str:
    return str(value or "").replace("\\", "/").lower().rstrip("/")


def _title_key(text) -> str:
    """Comparable title key: lowercase alnum words, leading article dropped."""
    words = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split()
    if words and words[0] == "the":
        words = words[1:]
    return " ".join(words)


_EPISODE_RE = re.compile(r"S(\d{1,4})((?:-?E\d{1,3})+)", re.IGNORECASE)
_DAILY_RE = re.compile(r"(\d{4})[.\-_ ](\d{2})[.\-_ ](\d{2})")
_YEAR_RE = re.compile(r"\((\d{4})\)|[.\-_ ](\d{4})(?:[.\-_ ]|$)")


def _parse_media_identity(path_or_name) -> dict:
    """Episode/daily/movie identity parsed from a media file name."""
    name = Path(str(path_or_name or "").replace("\\", "/")).name
    stem = Path(name).stem
    identity = {"title_key": "", "season": None, "episodes": None,
                "air_date": None, "year": None}
    m = _EPISODE_RE.search(stem)
    if m:
        identity["title_key"] = _title_key(stem[:m.start()])
        identity["season"] = int(m.group(1))
        eps = [int(e) for e in re.findall(r"E(\d{1,3})", m.group(2), re.IGNORECASE)]
        if eps:
            identity["episodes"] = (min(eps), max(eps))
        return identity
    m = _DAILY_RE.search(stem)
    if m:
        identity["title_key"] = _title_key(stem[:m.start()])
        identity["air_date"] = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return identity
    m = _YEAR_RE.search(stem)
    if m:
        year = int(m.group(1) or m.group(2))
        if 1900 <= year <= 2099:
            identity["title_key"] = _title_key(stem[:m.start()])
            identity["year"] = year
            return identity
    identity["title_key"] = _title_key(stem)
    return identity


def _identity_from_session_item(item: dict) -> dict:
    """Identity for an Emby NowPlayingItem: structured fields first,
    file-name parse filling the gaps (multi-episode ranges and
    daily air dates often only exist in the file name)."""
    parsed = _parse_media_identity(item.get("path") or item.get("name") or "")
    series = str(item.get("series_name") or "")
    if series:
        parsed["title_key"] = _title_key(series)
    if item.get("season") is not None:
        try:
            parsed["season"] = int(item["season"])
        except Exception:
            pass
    ep = item.get("episode")
    if ep is not None:
        try:
            lo = int(ep)
            hi = int(item.get("episode_end") or lo)
            parsed["episodes"] = (min(lo, hi), max(lo, hi))
        except Exception:
            pass
    if item.get("year") is not None:
        try:
            parsed["year"] = int(item["year"])
        except Exception:
            pass
    if not parsed["title_key"] and item.get("name"):
        parsed["title_key"] = _title_key(item["name"])
    return parsed


def emby_match_reason(pair: dict, sessions: list[dict],
                      series_title: str = "") -> str | None:
    """Why a below-gate pair is in use in Emby, or None when clear.

    `sessions` are normalized NowPlayingItems (see
    ArrClient.emby_sessions). Reasons are user-facing and name
    the match level, mirroring the encoder's replace-pass check.
    """
    original = str(pair.get("original_path") or "")
    output = str(pair.get("output_path") or "")
    pair_identity = _parse_media_identity(original)
    title_keys = {pair_identity["title_key"]} if pair_identity["title_key"] else set()
    if series_title:
        key = _title_key(series_title)
        if key:
            title_keys.add(key)
    orig_norm = _norm_media_path(original)
    out_norm = _norm_media_path(output)
    orig_parts = orig_norm.split("/")
    orig_stem = Path(orig_norm).stem if orig_norm else ""
    orig_parent = orig_parts[-2] if len(orig_parts) >= 2 else ""
    for item in sessions or []:
        sess_path = _norm_media_path(item.get("path") or "")
        if sess_path and sess_path in (orig_norm, out_norm):
            return "being watched in Emby (this file)"
        if sess_path:
            parts = sess_path.split("/")
            sess_stem = Path(sess_path).stem
            sess_parent = parts[-2] if len(parts) >= 2 else ""
            if sess_stem and sess_stem == orig_stem and sess_parent == orig_parent:
                return "being watched in Emby (same title, other version)"
        sess_identity = _identity_from_session_item(item)
        if not sess_identity["title_key"] or sess_identity["title_key"] not in title_keys:
            continue
        # Episode identity (incl. multi-episode ranges).
        if (pair_identity["season"] is not None and sess_identity["season"] is not None
                and pair_identity["episodes"] and sess_identity["episodes"]
                and pair_identity["season"] == sess_identity["season"]):
            p_lo, p_hi = pair_identity["episodes"]
            s_lo, s_hi = sess_identity["episodes"]
            if p_lo <= s_hi and s_lo <= p_hi:
                return "being watched in Emby (same episode)"
        # Daily shows match by air date.
        if (pair_identity["air_date"] and sess_identity["air_date"]
                and pair_identity["air_date"] == sess_identity["air_date"]):
            return "being watched in Emby (same episode)"
        # Movie identity: title key + year (year tolerant when one
        # side is unknown — skipping is the safe direction).
        is_movie = str(pair.get("arr_kind") or "").lower() == "radarr" \
            or pair.get("movie_id") not in (None, "")
        sess_is_movie = str(item.get("type") or "").lower() == "movie" \
            or (pair_identity["year"] is not None and pair_identity["season"] is None)
        if is_movie or sess_is_movie:
            p_year, s_year = pair_identity["year"], sess_identity["year"]
            if p_year is None or s_year is None or p_year == s_year:
                if pair_identity["season"] is None and sess_identity["season"] is None:
                    return "being watched in Emby (same movie)"
    return None

# Embedded 2:3 violet placeholder JPEG (base64). Served whenever a real
# poster is still fetching or the *arr is unreachable, so a poster
# request never 404s into the initials fallback. No PIL dependency.
_PLACEHOLDER_JPEG_B64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAYEBQYFBAYGBQYHBwYIChAKCgkJChQODwwQFxQYGBcUFhYaHSUfGhsjHBYWICwgIyYn"
    "KSopGR8tMC0oMCUoKSj/2wBDAQcHBwoIChMKChMoGhYaKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgo"
    "KCgoKCgoKCj/wAARCAC0AHgDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUF"
    "BAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVW"
    "V1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi"
    "4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAEC"
    "AxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVm"
    "Z2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq"
    "8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDyCilxRivvbHoCUUuKMUWASilxRiiwCUUuKMUWASilxRiiwCUUuKMUWASilxRiiwCUUuKK"
    "LAOopaKqwxKKWiiwCUUtFFgEopaKLAJRS0UWASiloosAlFLRRYBKKWiiwDsUYpaKuwCYoxS0UWATFGKWiiwCYoxS0UWATFGKWiiw"
    "CYoxS0UWATFGKWiiwCYopaKLALijFOoqrDG4oxTqKLANxRinUUWAbijFOoosA3FGKdRRYBuKMU6iiwDcUYp1FFgG4op1FFgHYoxS"
    "4oxV2GJijFLijFFgExRilxXr3gXSNG8DeGrXxx4sT7TqFxltH0wgqzMDxKcj6MGwVUEMNzMoGFesqMb2u3ol3ZMnynP+FPhJ4q8S"
    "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"
    "ooA//9k="
)


class ArrClient:
    def __init__(self, config: ConfigStore, cache_dir: Path):
        self.config = config
        self.cache_dir = Path(cache_dir)
        self._series_cache = None
        self._movie_cache = None
        self._ttl_cache: dict[str, tuple] = {}  # key -> (expires_at, value)
        self._poster_lock = threading.Lock()
        self._poster_inflight: dict[str, threading.Thread] = {}
        self._poster_failed_at: dict[str, float] = {}
        self._placeholder: bytes | None = None
        self._resolve_cache: dict[str, dict] = {}
        self._catalog_fetched_at = {"Sonarr": 0.0, "Radarr": 0.0}

    # -- plumbing --------------------------------------------------------
    def _base(self, kind: str) -> tuple[str, str, int]:
        s = self.config.settings()
        timeout = int(s.get("ArrApiTimeoutSeconds") or 30)
        timeout = max(2, min(timeout, 30))
        if kind == "Sonarr":
            return str(s.get("SonarrUrl") or "").rstrip("/"), self.config.secret("SonarrApiKey"), timeout
        return str(s.get("RadarrUrl") or "").rstrip("/"), self.config.secret("RadarrApiKey"), timeout

    def configured(self, kind: str) -> bool:
        base, key, _ = self._base(kind)
        return bool(base and key and not key.startswith("FILL-IN"))

    def request(self, kind: str, method: str, path: str, body=None, raw: bool = False):
        base, key, timeout = self._base(kind)
        if not base or not key or key.startswith("FILL-IN"):
            raise RuntimeError(f"{kind} not configured")
        url = base + path
        data = None
        headers = {"X-Api-Key": key, "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            if raw:
                return payload
            if not payload:
                return None
            return json.loads(payload.decode("utf-8"))

    def _ttl_get(self, key: str):
        entry = self._ttl_cache.get(key)
        if entry is not None and time.monotonic() < entry[0]:
            return entry[1]
        return None

    def _ttl_put(self, key: str, ttl: float, value):
        self._ttl_cache[key] = (time.monotonic() + ttl, value)
        return value

    def health(self) -> dict:
        cached = self._ttl_get("health")
        if cached is not None:
            return cached
        out = {}
        for kind, path in (("Sonarr", "/api/v3/system/status"), ("Radarr", "/api/v3/system/status")):
            if not self.configured(kind):
                out[kind] = {"configured": False, "ok": False, "message": "Not configured"}
                continue
            try:
                data = self.request(kind, "GET", path)
                out[kind] = {"configured": True, "ok": True,
                             "message": f"Connected · version {data.get('version', '?')}"}
            except Exception as exc:  # noqa: BLE001
                out[kind] = {"configured": True, "ok": False, "message": f"Unreachable: {exc}"}
        return self._ttl_put("health", HEALTH_TTL_SECONDS, out)

    # -- catalog ---------------------------------------------------------
    # Catalog freshness (Dec 8 live defect): the catalogs were
    # cached forever after first fetch, so a series/movie added
    # after app start never resolved by path — Now Encoding for
    # a brand-new show ("Recap (2027)") showed initials while
    # Recently Converted (placement IDs, no catalog walk) showed
    # posters. Catalogs now refresh on a TTL, and a resolve miss
    # forces one refresh (throttled) and retries.
    CATALOG_TTL_SECONDS = 600.0
    CATALOG_REFRESH_MIN_INTERVAL = 60.0

    def series(self, refresh: bool = False):
        stale = (time.monotonic() - self._catalog_fetched_at["Sonarr"]
                 > self.CATALOG_TTL_SECONDS)
        if self._series_cache is None or refresh or stale:
            self._series_cache = self.request("Sonarr", "GET", "/api/v3/series") or []
            self._catalog_fetched_at["Sonarr"] = time.monotonic()
            self._resolve_cache.clear()
        return self._series_cache

    def movies(self, refresh: bool = False):
        stale = (time.monotonic() - self._catalog_fetched_at["Radarr"]
                 > self.CATALOG_TTL_SECONDS)
        if self._movie_cache is None or refresh or stale:
            self._movie_cache = self.request("Radarr", "GET", "/api/v3/movie") or []
            self._catalog_fetched_at["Radarr"] = time.monotonic()
            self._resolve_cache.clear()
        return self._movie_cache

    @staticmethod
    def _path_components(path: str) -> list[str]:
        return [c for c in str(path or "").replace("/", "\\").lower().split("\\") if c]

    @staticmethod
    def _norm_component(comp: str) -> str:
        """Folder-name normalization for poster identity matching
        (Patch 11): drop a trailing year parenthetical and
        punctuation so "One Piece (1999)" (library folder) matches
        Sonarr's "One Piece" catalog folder. Dec 8 live defect:
        an One Piece episode in Up Next showed initials because
        the exact-suffix match failed on the year suffix."""
        text = re.sub(r"\(\d{4}\)\s*$", "", str(comp or "").strip().lower())
        text = re.sub(r"[^a-z0-9]+", " ", text)
        return " ".join(text.split())

    @staticmethod
    def _exact_component(comp: str) -> str:
        """Component normalization that KEEPS the year (Patch 12).

        Patch 11 stripped "(1999)" so "One Piece (1999)" matched
        Sonarr's "One Piece" — but it also made the anime and the
        live-action "One Piece (2023)" indistinguishable, and the
        first catalog entry won (Dec 8: live-action poster on an
        anime episode). Exact-year components outrank
        year-stripped ones, so the file's own series folder
        decides.
        """
        text = re.sub(r"[^a-z0-9]+", " ", str(comp or "").strip().lower())
        return " ".join(text.split())

    def _component_match(self, catalog_path: str, file_components: list[str]) -> int:
        """Identity score for a catalog path against a file path.

        Exact-year component suffixes score 100+k (k = matched
        components); year-stripped suffixes (Patch 11) score k.
        An exact series-folder match therefore always beats a
        same-title series from another year. 0 = no match.

        Drive letters and UNC server/share roots differ between
        the encoder's view (M:\\...) and Sonarr's
        (\\\\NAS\\Media\\...), so a plain prefix match fails.
        Matching on trailing components (library folder + series
        folder) bridges both spellings.
        """
        if len(file_components) < 2:
            return 0
        raw_comps = self._path_components(catalog_path)
        exact = [self._exact_component(c) for c in raw_comps]
        exact = [c for c in exact if c]
        parents_exact = [self._exact_component(c) for c in file_components[:-1]]
        if exact:
            min_k = 1 if len(exact) == 1 else 2
            for k in range(min(len(exact), len(parents_exact)), min_k - 1, -1):
                suffix = exact[-k:]
                for i in range(len(parents_exact) - k + 1):
                    if parents_exact[i:i + k] == suffix:
                        return 100 + k
        comps = [self._norm_component(c) for c in raw_comps]
        comps = [c for c in comps if c]
        if not comps:
            return 0
        parents = [self._norm_component(c) for c in file_components[:-1]]
        min_k = 1 if len(comps) == 1 else 2
        for k in range(min(len(comps), len(parents)), min_k - 1, -1):
            suffix = comps[-k:]
            for i in range(len(parents) - k + 1):
                if parents[i:i + k] == suffix:
                    return k
        return 0

    def _filename_title_match(self, title: str, file_components: list[str]) -> int:
        """Identity from the episode/movie filename (Patch 12).

        *arr naming puts the series/movie title at the front
        of the file name ("Old Show - S1955E01 - ....mkv"). When
        catalog paths tie (shared roots, flat libraries), the
        filename title is the file's own identity claim and
        breaks the tie toward the right series.
        """
        norm_title = self._norm_component(title)
        if not norm_title or not file_components:
            return 0
        filename = file_components[-1]
        stem = re.sub(r"\.[a-z0-9]{2,4}$", "", filename)
        norm_file = self._norm_component(stem)
        if norm_file == norm_title or norm_file.startswith(norm_title + " "):
            return 10
        return 0

    def _title_match(self, title: str, file_components: list[str]) -> int:
        """Fallback identity match (Patch 11): the series/movie
        title, normalized, equals a parent folder component
        (season folders and the file name excluded). Catches
        libraries whose folder naming differs from the *arr's
        catalog path beyond a year suffix."""
        norm_title = self._norm_component(title)
        if not norm_title or len(file_components) < 2:
            return 0
        for comp in file_components[:-1]:
            norm = self._norm_component(comp)
            if norm and norm == norm_title and not norm.startswith("season"):
                return 1
        return 0

    def resolve_by_path(self, path: str) -> dict:
        """Best-effort identity for a media path (used when state lacks IDs).

        Results are cached per normalized path so page renders never
        re-walk the full *arr catalogs per row. A miss caused by an
        unreachable *arr is NOT cached, so posters recover on their own
        once the *arr answers again.
        """
        norm = str(path or "").replace("/", "\\").lower()
        if not norm:
            return {"kind": "", "series_id": None, "movie_id": None, "title": ""}
        cached = self._resolve_cache.get(norm)
        if cached is not None:
            return dict(cached)
        result, cacheable = self._resolve_by_path_uncached(norm)
        if not result.get("kind"):
            # Miss: the file may belong to a series/movie the *arr
            # imported after our last catalog fetch (the encoding
            # file usually is the newest download). Refresh the
            # catalogs once (throttled) and retry; a miss is never
            # cached, so the next poll can still heal.
            if self._refresh_catalogs_if_due():
                result, cacheable = self._resolve_by_path_uncached(norm)
            cacheable = bool(result.get("kind")) and cacheable
        if cacheable:
            self._resolve_cache[norm] = dict(result)
        return result

    def _refresh_catalogs_if_due(self) -> bool:
        """Force-refresh catalogs whose last fetch is old enough.

        Returns True when at least one catalog was refreshed.
        Failures leave the old catalog in place (posters degrade
        to initials, never an exception into a render).
        """
        now = time.monotonic()
        refreshed = False
        for kind, fetch in (("Sonarr", self.series), ("Radarr", self.movies)):
            if not self.configured(kind):
                continue
            if now - self._catalog_fetched_at[kind] < self.CATALOG_REFRESH_MIN_INTERVAL:
                continue
            try:
                fetch(refresh=True)
                refreshed = True
            except Exception:
                pass
        return refreshed

    def _resolve_by_path_uncached(self, norm: str) -> tuple[dict, bool]:
        result = {"kind": "", "series_id": None, "movie_id": None, "title": ""}
        file_components = self._path_components(norm)
        cacheable = True
        # Patch 12: identity binds to the file's actual series/
        # movie. Every candidate scores; the unique best wins.
        # A tie at the top (two "One Piece" series, same score)
        # is ambiguous — initials, never the wrong artwork.
        candidates: list[tuple[int, str, dict]] = []
        # The series folder's year ("One Piece (1999)") is part
        # of the file's identity: a catalog entry whose year
        # agrees outranks a same-title entry from another year
        # even when the catalog path itself carries no year.
        folder_year = None
        for comp in file_components[:-1]:
            ym = re.search(r"\((\d{4})\)\s*$", comp)
            if ym:
                folder_year = int(ym.group(1))
        def demote_shared_root(score: int, entry: dict) -> int:
            # An exact-path score only counts as series identity
            # when the catalog path's last component is the
            # series/movie folder (title or title+year). A
            # shared library root ending in a generic folder
            # ("media") matches every series equally and must
            # not outrank the filename's own title claim.
            if score < 100:
                return score
            comps = self._path_components(str(entry.get("path") or ""))
            if not comps:
                return score
            last = self._norm_component(comps[-1])
            title = self._norm_component(str(entry.get("title") or ""))
            if last and title and (last == title or last.startswith(title + " ")):
                return score
            return score - 100

        def year_boost(entry: dict) -> int:
            if folder_year is None:
                return 0
            try:
                return 50 if int(entry.get("year") or 0) == folder_year else 0
            except (TypeError, ValueError):
                return 0
        try:
            if self.configured("Sonarr"):
                for s in self.series():
                    score = self._component_match(str(s.get("path") or ""), file_components)
                    if score == 0:
                        score = self._title_match(str(s.get("title") or ""), file_components)
                    score = demote_shared_root(score, s)
                    score = max(score, self._filename_title_match(
                        str(s.get("title") or ""), file_components))
                    if score > 0:
                        candidates.append((score + year_boost(s), "Sonarr", s))
        except Exception:
            cacheable = False
        try:
            if self.configured("Radarr"):
                for m in self.movies():
                    score = self._component_match(str(m.get("path") or ""), file_components)
                    if score == 0:
                        score = self._title_match(str(m.get("title") or ""), file_components)
                    score = demote_shared_root(score, m)
                    score = max(score, self._filename_title_match(
                        str(m.get("title") or ""), file_components))
                    folder = str(m.get("folderName") or "").lower()
                    if folder and folder in file_components[:-1]:
                        score = max(score, 1)
                    if score > 0:
                        candidates.append((score + year_boost(m), "Radarr", m))
        except Exception:
            cacheable = False
        if not candidates:
            return result, cacheable
        candidates.sort(key=lambda c: c[0], reverse=True)
        top_score, top_kind, top = candidates[0]
        tied = [c for c in candidates if c[0] == top_score]
        if len(tied) > 1:
            # Ambiguous title identity: two different series/
            # movies claim this path equally. Wrong artwork is
            # worse than initials (Dec 8 live-action One Piece).
            return result, cacheable
        if top_kind == "Sonarr":
            return ({"kind": "Sonarr", "series_id": top.get("id"),
                     "movie_id": None, "title": top.get("title", "")}, True)
        return ({"kind": "Radarr", "series_id": None,
                 "movie_id": top.get("id"), "title": top.get("title", "")}, True)

    # -- posters ---------------------------------------------------------
    @staticmethod
    def _is_image_bytes(data: bytes) -> bool:
        """Magic-byte image check (JPEG/PNG/WebP).

        Dec 7 live defect: Sonarr's /MediaCover/... path answers with
        the web-UI SPA HTML and HTTP 200, and the old fetch cached
        that HTML as a .jpg. A body that is not really an image is a
        candidate FAILURE — never cached, next candidate tried.
        """
        if not data or len(data) < 12:
            return False
        if data[:3] == b"\xff\xd8\xff":                      # JPEG
            return True
        if data[:8] == b"\x89PNG\r\n\x1a\n":                 # PNG
            return True
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":    # WebP
            return True
        return False

    @staticmethod
    def image_content_type(data: bytes) -> str:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "image/png"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        return "image/jpeg"

    def _valid_cached_poster(self, cached: Path) -> bool:
        """True when the cache file exists AND holds real image bytes.

        Validate-on-read: a junk cache entry (HTML saved as .jpg by
        the pre-Patch-4 fetch) is deleted here and refetched, so the
        11 broken files on a real install purge themselves on first view.
        """
        try:
            if not cached.exists() or cached.stat().st_size <= 0:
                return False
            with cached.open("rb") as fh:
                head = fh.read(12)
            if self._is_image_bytes(head):
                return True
            self._poster_debug(f"cache purge: {cached.name} is not image data "
                               f"({cached.stat().st_size} bytes) - deleting for refetch")
            cached.unlink()
        except OSError:
            pass
        return False

    def _poster_file(self, kind: str, item_id) -> Path:
        return self.cache_dir / f"{kind.lower()}-{item_id}.jpg"

    def poster_path(self, kind: str, item_id, wait: float = POSTER_GRACE_SECONDS) -> Path | None:
        """Cached poster if present; otherwise fetch in the background.

        Never blocks on the *arr API timeout: at most `wait` seconds of grace
        so a fast local *arr still lands in a single request. On a slow or
        down *arr this returns None quickly and the caller serves the
        placeholder; the background thread fills the cache for next time.
        """
        if not kind or item_id in (None, "", 0):
            return None
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cached = self._poster_file(kind, item_id)
        if self._valid_cached_poster(cached):
            return cached
        key = f"{kind.lower()}-{item_id}"
        with self._poster_lock:
            failed_at = self._poster_failed_at.get(key)
            if failed_at is not None and time.monotonic() - failed_at < POSTER_RETRY_SECONDS:
                return None
            thread = self._poster_inflight.get(key)
            if thread is None or not thread.is_alive():
                thread = threading.Thread(target=self._fetch_poster, args=(kind, item_id, key),
                                          daemon=True, name="convertarr-poster")
                self._poster_inflight[key] = thread
                thread.start()
        if wait and wait > 0:
            thread.join(timeout=wait)
        if self._valid_cached_poster(cached):
            return cached
        return None

    def _fetch_poster(self, kind: str, item_id, key: str) -> None:
        cached = self._poster_file(kind, item_id)
        try:
            if kind == "Sonarr":
                item = self.request("Sonarr", "GET", f"/api/v3/series/{item_id}")
            else:
                item = self.request("Radarr", "GET", f"/api/v3/movie/{item_id}")
            images = (item or {}).get("images") or []
            poster = next((i for i in images if str(i.get("coverType", "")).lower() == "poster"), None)
            base, api_key, timeout = self._base(kind)
            candidates: list[str] = []

            def add(url: str) -> None:
                if url and url not in candidates:
                    candidates.append(url)

            # Candidate order (Patch 4): the authenticated API
            # mediacover endpoint FIRST — it serves real artwork.
            # The item's images[] URL comes next; on the user's Sonarr
            # that path answers with the web-UI SPA HTML (HTTP 200),
            # which the magic-byte check below rejects. The capital
            # MediaCover API spelling is the same endpoint (ASP.NET
            # routing is case-insensitive) and is tried as a variant.
            add(f"{base}/api/v3/mediacover/{item_id}/poster-250.jpg")
            add(f"{base}/api/v3/MediaCover/{item_id}/poster-250.jpg")
            if poster:
                raw = str(poster.get("url") or "")
                if raw:
                    add(urllib.parse.urljoin(base + "/", raw.lstrip("/"))
                        if not raw.startswith(("http://", "https://")) else raw)
            add(f"{base}/MediaCover/{item_id}/poster.jpg")
            if poster:
                add(str(poster.get("remoteUrl") or ""))
            if not candidates:
                raise RuntimeError("no poster candidates")
            base_netloc = urllib.parse.urlparse(base).netloc
            data = b""
            last_error: Exception | None = None
            for url in candidates:
                # The API key only ever goes to the *arr itself (same
                # host), never to a remote image host.
                headers = {"X-Api-Key": api_key} \
                    if urllib.parse.urlparse(url).netloc == base_netloc else {}
                try:
                    req = urllib.request.Request(url, headers=headers)
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        status = getattr(resp, "status", 200)
                        ctype = resp.headers.get("Content-Type", "") if resp.headers else ""
                        body = resp.read()
                    if self._is_image_bytes(body):
                        data = body
                        self._poster_debug(
                            f"{kind} {item_id}: {url} -> HTTP {status} "
                            f"{ctype or '?'} {len(body)} bytes: accepted")
                        break
                    last_error = RuntimeError("response is not image data")
                    self._poster_debug(
                        f"{kind} {item_id}: {url} -> HTTP {status} "
                        f"{ctype or '?'} {len(body)} bytes: rejected (not image data)")
                except Exception as exc:  # noqa: BLE001 - try the next candidate
                    last_error = exc
                    self._poster_debug(f"{kind} {item_id}: {url} failed: {exc}")
            if not data:
                raise RuntimeError(f"poster fetch failed: {last_error}")
            tmp = cached.with_suffix(".jpg.tmp")
            tmp.write_bytes(data)
            tmp.replace(cached)
            with self._poster_lock:
                self._poster_failed_at.pop(key, None)
        except Exception as exc:  # noqa: BLE001
            self._poster_debug(f"{kind} {item_id}: poster unavailable: {exc}")
            with self._poster_lock:
                self._poster_failed_at[key] = time.monotonic()
        finally:
            with self._poster_lock:
                self._poster_inflight.pop(key, None)

    def _poster_debug(self, message: str) -> None:
        """Append one line to v10/poster-debug.log (set by the server).

        Failures are cached at most POSTER_RETRY_SECONDS (120s), so a
        transient *arr hiccup never sticks a title on the placeholder
        for long; the debug log says why a fetch failed.
        """
        path = getattr(self, "debug_log_path", None)
        if not path:
            return
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with Path(path).open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] [POSTER] {message}\n")
        except Exception:
            pass

    def placeholder_bytes(self) -> bytes:
        """2:3 violet placeholder served while a poster fetches.

        Always returns real JPEG bytes (embedded constant first, cached
        PIL-rendered file when present) so a poster request never 404s
        into the initials fallback.
        """
        if self._placeholder is not None:
            return self._placeholder
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            cached = self.cache_dir / "_placeholder.jpg"
            if cached.exists() and cached.stat().st_size > 0:
                data = cached.read_bytes()
                if self._is_image_bytes(data):
                    self._placeholder = data
                    return self._placeholder
        except Exception:
            pass
        self._placeholder = base64.b64decode(_PLACEHOLDER_JPEG_B64)
        return self._placeholder

    # -- actions ---------------------------------------------------------
    def unmonitor_episodes(self, episode_ids: list[int]) -> None:
        self.request("Sonarr", "PUT", "/api/v3/episode/monitor",
                     {"episodeIds": [int(i) for i in episode_ids], "monitored": False})

    def unmonitor_movie(self, movie_id: int) -> None:
        self.request("Radarr", "PUT", "/api/v3/movie/editor",
                     {"movieIds": [int(movie_id)], "monitored": False})

    def rescan_series(self, series_id: int) -> None:
        self.request("Sonarr", "POST", "/api/v3/command",
                     {"name": "RescanSeries", "seriesId": int(series_id)})

    def rescan_movie(self, movie_id: int) -> None:
        self.request("Radarr", "POST", "/api/v3/command",
                     {"name": "RescanMovie", "movieId": int(movie_id)})

    def queue_blocked(self) -> list[dict]:
        """Sonarr downloads stuck pre-import (e.g. unconfirmed TheXEM mapping)."""
        cached = self._ttl_get("queue_blocked")
        if cached is not None:
            return cached
        if not self.configured("Sonarr"):
            return self._ttl_put("queue_blocked", QUEUE_TTL_SECONDS, [])
        try:
            data = self.request("Sonarr", "GET", "/api/v3/queue?page=1&pageSize=200&includeUnknownSeriesItems=true")
            records = (data or {}).get("records") or []
            blocked = []
            for r in records:
                state = str(r.get("trackedDownloadState") or "")
                status = str(r.get("trackedDownloadStatus") or "")
                messages = r.get("statusMessages") or []
                msg_text = " ".join(
                    " ".join(m.get("messages") or []) for m in messages if isinstance(m, dict))
                if state in ("importBlocked", "importPending") or "import" in msg_text.lower():
                    blocked.append({
                        "title": r.get("title") or r.get("series", {}).get("title", "Unknown download"),
                        "series_title": (r.get("series") or {}).get("title", ""),
                        "series_id": r.get("seriesId") or (r.get("series") or {}).get("id"),
                        "episode_id": r.get("episodeId"),
                        "state": state or status,
                        "message": msg_text.strip() or "Sonarr cannot import this download yet.",
                        "output_path": r.get("outputPath") or "",
                    })
            return self._ttl_put("queue_blocked", QUEUE_TTL_SECONDS, blocked)
        except Exception:
            return self._ttl_put("queue_blocked", QUEUE_TTL_SECONDS, [])

    # -- Emby in-use gate (Patch 6) ------------------------------------------
    def emby_configured(self) -> bool:
        s = self.config.settings()
        base = str(s.get("EmbyUrl") or "").rstrip("/")
        key = self.config.secret("EmbyApiKey")
        return bool(base and key and not key.startswith("FILL-IN"))

    def emby_sessions(self) -> list[dict]:
        """Normalized NowPlayingItems from Emby /Sessions.

        Raises on any fetch/parse failure — the close gate fails
        closed on error, so callers must not swallow this.
        """
        cached = self._ttl_get("emby_sessions")
        if cached is not None:
            return cached
        s = self.config.settings()
        base = str(s.get("EmbyUrl") or "").rstrip("/")
        key = self.config.secret("EmbyApiKey")
        if not base or not key or key.startswith("FILL-IN"):
            raise RuntimeError("Emby not configured")
        timeout = max(2, min(int(s.get("ArrApiTimeoutSeconds") or 30), 30))
        req = urllib.request.Request(
            base + "/Sessions",
            headers={"X-Emby-Token": key, "Accept": "application/json"},
            method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
        data = json.loads(payload.decode("utf-8")) if payload else []
        if not isinstance(data, list):
            raise RuntimeError("Emby /Sessions returned an unexpected shape")
        sessions = []
        for entry in data:
            if not isinstance(entry, dict):
                continue
            item = entry.get("NowPlayingItem")
            if not isinstance(item, dict):
                continue  # idle session: nothing playing
            sessions.append({
                "path": str(item.get("Path") or ""),
                "name": str(item.get("Name") or ""),
                "series_name": str(item.get("SeriesName") or ""),
                "season": item.get("ParentIndexNumber"),
                "episode": item.get("IndexNumber"),
                "episode_end": item.get("IndexNumberEnd"),
                "year": item.get("ProductionYear"),
                "type": str(item.get("Type") or ""),
            })
        return self._ttl_put("emby_sessions", EMBY_TTL_SECONDS, sessions)

    def emby_check(self, pair: dict) -> tuple[str, str]:
        """In-use verdict for one pair: ("clear"|"in_use"|"error", reason).

        "error" covers unreachable Emby and an unconfigured Emby
        (unless AllowDeleteWithoutEmbyCheck explicitly permits
        deleting without the check) — the gate fails closed.
        """
        allow_without = bool(self.config.settings().get("AllowDeleteWithoutEmbyCheck"))
        if not self.emby_configured():
            if allow_without:
                return "clear", ""
            return "error", "Emby check failed — original kept"
        try:
            sessions = self.emby_sessions()
        except Exception:
            if allow_without:
                return "clear", ""
            return "error", "Emby check failed — original kept"
        series_title = ""
        series_id = pair.get("series_id")
        if series_id not in (None, "") and self.configured("Sonarr"):
            try:
                for entry in self.series():
                    if str(entry.get("id")) == str(series_id):
                        series_title = str(entry.get("title") or "")
                        break
            except Exception:
                series_title = ""
        reason = emby_match_reason(pair, sessions, series_title)
        if reason:
            return "in_use", reason
        return "clear", ""
