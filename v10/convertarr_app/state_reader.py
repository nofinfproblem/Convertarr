"""Read-only views over encoder state: state.json, pending/declined lists, logs.

The encoder is the sole writer of state.json; this module only reads it.
File keys are "FullPath|SizeBytes|LastWriteTimeUtcTicks" (.NET ticks).

Performance (Dec 7 perf tweak): state.json holds 136k+ Processed entries, so
every JSON read is cached keyed on (mtime_ns, size) and re-parsed only when
the file actually changes. Derived views (below-gate pairs, recently
converted, status summary, up-next) are cached keyed on the state file
signature. Media sizes come from the placement record's OriginalKey /
OutputKey when present; filesystem stats over SMB run in background threads
with a TTL cache, so a page render never blocks on a slow NAS stat.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .config_store import ConfigStore

STAT_TTL_SECONDS = 120.0       # how long a background stat result stays fresh
UP_NEXT_TTL_SECONDS = 60.0     # up-next walks SMB folders; bound its cost
PROGRESS_FRESH_SECONDS = 15.0  # encoding-progress.json liveness window (Patch 6)
PROGRESS_STALE_SECONDS = 60.0  # no progress advance this long = card says so (Patch 12)
PERCENT_STALLED_SECONDS = 15.0  # percent unchanged this long with a fresh heartbeat = "encoding…" (Patch 13)


def smooth_eta(prev_eta, prev_at, prev_progress, eta, progress, now):
    """Clamp ETA oscillation (Patch 12).

    Dec 8: the Now Encoding ETA looped 38:55 <-> 38:59 while
    the percent sat frozen — each poll re-based the countdown
    on a jittery HandBrake estimate. The smoothed ETA never
    counts UP while the percent stands still: it follows the
    previous estimate's countdown, and only a real percent
    advance may re-base it upward (a genuinely slower encode
    phase). Returns the ETA to display (None = TBD).
    """
    if eta is None:
        return None
    if prev_eta is None or prev_at is None:
        return eta
    expected = prev_eta - max(0.0, now - prev_at)
    advanced = (progress is not None and prev_progress is not None
                and progress > prev_progress + 0.05)
    if advanced:
        return eta
    if expected <= 0:
        return eta
    return int(min(eta, expected)) if eta > expected else eta


def hold_eta(prev_eta, prev_at, now):
    """ETA hold between samples (Patch 14).

    Live Dec 8: the card flipped countdown <-> TBD every
    sample gap — the percent arrived in 60-90s steps, and
    each unchanged-percent poll dropped the ETA to TBD.
    Between samples the last ETA keeps counting down by
    elapsed wall time instead. TBD is reserved for "no ETA
    sampled yet" and reporting-dead (stale stamp >60s).
    Returns the held ETA, or None when nothing was sampled.
    """
    if prev_eta is None or prev_at is None:
        return None
    return max(0, int(prev_eta - max(0.0, now - prev_at)))


def _norm_path(value) -> str:
    """Path spelling normalized for identity comparisons."""
    return str(value or "").replace("\\", "/").lower().rstrip("/")


def _same_media_path(a, b) -> bool:
    """True when two path spellings name the same media file.

    Exact after slash/case normalization, a relative-vs-absolute
    suffix match, or the same file name under the same parent
    folder name (drive-letter vs UNC spellings of one library).
    """
    na, nb = _norm_path(a), _norm_path(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if na.endswith("/" + nb) or nb.endswith("/" + na):
        return True
    pa, pb = na.split("/"), nb.split("/")
    return len(pa) >= 2 and len(pb) >= 2 and pa[-1] == pb[-1] and pa[-2] == pb[-2]


def _file_sig(path: Path):
    """(mtime_ns, size) for cache keying, or None when the file is absent."""
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _parse_json_list(raw: str) -> list:
    raw = raw.strip()
    if not raw:
        return []
    data = json.loads(raw)
    if isinstance(data, list):
        # flatten one level (PS 5.1 ConvertFrom-Json quirk)
        out = []
        for item in data:
            if isinstance(item, list):
                out.extend(item)
            else:
                out.append(item)
        return [i for i in out if isinstance(i, dict)]
    return []


def _parse_json_obj(raw: str) -> dict:
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _read_json_list(path: Path) -> list:
    """Uncached read (write paths in actions.py use this for read-modify-write)."""
    try:
        if not path.exists():
            return []
        return _parse_json_list(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []


class _JsonFileCache:
    """mtime+size-keyed JSON cache: re-parse only when the file changed."""

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict[str, tuple] = {}  # str(path) -> (sig, value)
        self.stats = {"parses": 0, "hits": 0}

    def get(self, path: Path, kind: str):
        key = str(path)
        sig = _file_sig(path)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0] == sig:
                self.stats["hits"] += 1
                return entry[1]
        # Parse outside the lock so one slow parse doesn't serialize readers.
        value = self._load(path, sig, kind)
        with self._lock:
            self.stats["parses"] += 1
            # Only store if the file didn't change again mid-parse.
            if _file_sig(path) == sig:
                self._entries[key] = (sig, value)
        return value

    @staticmethod
    def _load(path: Path, sig, kind: str):
        empty = {} if kind == "obj" else []
        if sig is None:
            return empty
        try:
            raw = path.read_text(encoding="utf-8-sig")
            return _parse_json_obj(raw) if kind == "obj" else _parse_json_list(raw)
        except Exception:
            return empty


_tail_cache: dict[tuple, list[str]] = {}
_tail_lock = threading.Lock()


def tail_lines(path: Path, count: int = 200, max_bytes: int = 512_000) -> list[str]:
    sig = _file_sig(path)
    if sig is None:
        return []
    key = (str(path), sig, count, max_bytes)
    with _tail_lock:
        cached = _tail_cache.get(key)
        if cached is not None:
            return list(cached)
    try:
        size = sig[1]
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            data = fh.read().decode("utf-8", errors="replace")
        lines = data.splitlines()[-count:]
    except Exception:
        return []
    with _tail_lock:
        if len(_tail_cache) > 64:
            _tail_cache.clear()
        _tail_cache[key] = lines
    return list(lines)


def _parse_eta_seconds(line: str) -> int | None:
    """HandBrake ETA from a progress line ('ETA 00h12m34s' or 'ETA: 0:12:34')."""
    m = re.search(r"ETA\s*:?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?", line)
    if m and any(m.groups()):
        total = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)
        return total if total > 0 else None
    m = re.search(r"ETA\s*:?\s*(\d+):(\d{2}):(\d{2})", line)
    if m:
        total = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        return total if total > 0 else None
    return None


def mb(num_bytes) -> float:
    try:
        return round(int(num_bytes) / (1024 * 1024), 1)
    except Exception:
        return 0.0


def fmt_mb(value) -> str:
    try:
        return f"{float(value):,.1f} MB"
    except Exception:
        return "—"


def _recorded_size(key_value) -> int | None:
    """SizeBytes from a 'FullPath|SizeBytes|Ticks' key, when recorded."""
    try:
        parts = str(key_value or "").rsplit("|", 2)
        if len(parts) == 3 and parts[1].isdigit():
            return int(parts[1])
    except Exception:
        pass
    return None


class StateReader:
    def __init__(self, config: ConfigStore):
        self.config = config
        self._json = _JsonFileCache()
        # path -> (size_bytes|None, exists, checked_at_monotonic)
        self._stat_cache: dict[str, tuple] = {}
        self._stat_inflight: set[str] = set()
        self._stat_lock = threading.Lock()
        self._stat_gen = 0  # bumps when a background stat lands
        self._derived: dict[str, tuple] = {}  # name -> (cache_key, value)
        self._derived_lock = threading.Lock()
        self._up_next: tuple | None = None    # (cache_key, expires_at, value)
        self._up_next_total: int = 0          # full remainder behind the 10-row cap
        self._status_memo: tuple | None = None  # (cache_key, value)
        # Patch 12 progress honesty: (path, percent, first_seen)
        # for percent-freeze detection, and the last displayed
        # ETA for oscillation clamping. Percent frozen >60s
        # (or a stale progress stamp) makes the card say "No
        # progress reported for Xm — checking…" instead of
        # looping a frozen percent/ETA (Dec 8 break).
        self._percent_watch: tuple | None = None
        self._eta_watch: tuple | None = None  # (path, eta, at, progress)
        # Set by the server: returns {original_path: close_record} for
        # placements the app already closed (accept-best-available).
        # Closed placements leave Needs Attention immediately and read
        # as closed in Recently Converted, even before the encoder's
        # next state save settles its own bookkeeping.
        self.closed_records_provider = None

    def closed_records(self) -> dict:
        if self.closed_records_provider is None:
            return {}
        try:
            return dict(self.closed_records_provider() or {})
        except Exception:
            return {}

    def invalidate(self, paths=None) -> None:
        """Drop derived/stat caches after an app action changed disk state.

        The Dec 7 live defect: a bulk close deleted originals, but the
        stat cache still said "exists" and state.json was unchanged, so
        Needs Attention kept showing closed rows until navigation
        forced a re-stat. Actions call this so the very next render
        (the post-action redirect included) reads the truth.
        """
        with self._derived_lock:
            self._derived.clear()
        self._up_next = None
        self._status_memo = None
        with self._stat_lock:
            if paths:
                for p in paths:
                    self._stat_cache.pop(str(p), None)
            else:
                self._stat_cache.clear()
            self._stat_gen += 1

    # -- cache helpers ---------------------------------------------------
    def cache_stats(self) -> dict:
        return dict(self._json.stats)

    def _sig_for(self, setting_name: str):
        return _file_sig(self.config.path_for(setting_name))

    def _derived_get(self, name: str, cache_key):
        with self._derived_lock:
            entry = self._derived.get(name)
            if entry is not None and entry[0] == cache_key:
                return entry[1]
        return None

    def _derived_put(self, name: str, cache_key, value):
        with self._derived_lock:
            self._derived[name] = (cache_key, value)
        return value

    # -- raw state -------------------------------------------------------
    def state(self) -> dict:
        return self._json.get(self.config.path_for("StateFile"), "obj")

    def pending_retag(self) -> list[dict]:
        # Patch 7 overnight-replacement audit (Dec 7 22:54): a
        # pending entry whose file was replaced on disk (Sonarr/
        # Radarr swapped in a newer download overnight) or is
        # confirmed gone must not render as a live decision row.
        # The encoder prunes it on its next loop, but the row
        # must clear on live refresh even while the encoder is
        # stopped or paused — and never invite a decision on a
        # file that no longer exists.
        return [e for e in self._json.get(self.config.path_for("PendingReTagFile"), "list")
                if e.get("Path") and e.get("Key")
                and self.entry_disk_state(str(e.get("Path")), e.get("Key")) == "live"]

    def entry_disk_state(self, path_str: str, key_value) -> str:
        """'live' | 'replaced' | 'gone' for a keyed state entry.

        Replaced = the file at the path is confirmed present but
        its byte size differs from the size recorded in the
        entry's Key (Path|Size|Ticks) — different content, judged
        fresh by the encoder. Gone = confirmed absent with its
        parent folder reachable. Anything unconfirmed (stat not
        landed, folder unreachable) stays 'live': doubt never
        hides a row the user may still need to decide.
        """
        if not path_str:
            return "gone"
        size, exists = self._stat_info(path_str)
        if exists is False:
            parent = str(Path(path_str.replace("\\", "/")).parent)
            if parent and parent != ".":
                _psize, parent_exists = self._stat_info(parent)
                if parent_exists is False:
                    return "live"  # cannot tell: folder unreachable
            return "gone"
        recorded = _recorded_size(key_value)
        if exists and recorded is not None and size is not None and size != recorded:
            return "replaced"
        return "live"

    def decisions(self) -> list[dict]:
        return list(self._json.get(self.config.path_for("RetagDecisionsFile"), "list"))

    def placements(self) -> list[dict]:
        return list(self.state().get("Placements") or [])

    def flagged(self) -> list[dict]:
        # A flagged file with a recorded Convert Anyway decision (ignore
        # list, Mode=convert) is settled app-side the moment the user clicks —
        # the row clears immediately; the encoder clears its state entry
        # when it honors the decision on the next scan.
        settled = self._convert_anyway_paths()
        # Overnight-replacement audit: a flagged file replaced by
        # a newer download (the common fix — re-search lands an
        # English release) clears its row on live refresh; the
        # encoder's stale-flag prune settles state on its loop.
        return [f for f in (self.state().get("Flagged") or [])
                if str(f.get("Path") or "").lower() not in settled
                and self.entry_disk_state(str(f.get("Path") or ""), f.get("Key")) == "live"]

    def _convert_anyway_paths(self) -> set[str]:
        try:
            entries = self._json.get(self.config.path_for("IgnoreListFile"), "list")
        except Exception:
            return set()
        return {str(e.get("Path") or "").lower() for e in entries
                if str(e.get("Mode") or "").lower() == "convert"}

    def processed(self) -> list[dict]:
        return list(self.state().get("Processed") or [])

    # -- non-blocking filesystem stats ------------------------------------
    def _schedule_stat(self, path_str: str) -> None:
        with self._stat_lock:
            if path_str in self._stat_inflight:
                return
            self._stat_inflight.add(path_str)

        def work():
            try:
                st = os.stat(path_str)
                result = (st.st_size, True)
            except OSError:
                result = (None, False)
            with self._stat_lock:
                self._stat_cache[path_str] = (result[0], result[1], time.monotonic())
                self._stat_inflight.discard(path_str)
                self._stat_gen += 1

        threading.Thread(target=work, daemon=True, name="convertarr-stat").start()

    def _stat_info(self, path_str: str):
        """(size_bytes|None, exists|None): None exists = not checked yet.

        Never blocks: stale or missing entries schedule a background stat and
        return the last known values (or unknown) immediately.
        """
        now = time.monotonic()
        with self._stat_lock:
            entry = self._stat_cache.get(path_str)
        if entry is None:
            self._schedule_stat(path_str)
            return None, None
        size, exists, checked_at = entry
        if now - checked_at > STAT_TTL_SECONDS:
            self._schedule_stat(path_str)
        return size, exists

    def _size_mb(self, path_str: str, recorded: int | None, placed_at: str = ""):
        # The placement record's own size is authoritative. A stat is
        # only a fallback, and a stat captured BEFORE the placement
        # landed (mid-write) must never stand in for the finished
        # file's size — that is how one row's size repeated across
        # its neighbours in the Dec 7 live test.
        if recorded is not None:
            return mb(recorded)
        if not path_str:
            return None
        size, _exists = self._stat_info(path_str)
        if size is None:
            return None
        if placed_at:
            with self._stat_lock:
                entry = self._stat_cache.get(path_str)
            if entry is not None:
                try:
                    placed_ts = datetime.fromisoformat(placed_at).timestamp()
                    checked_wall = time.time() - (time.monotonic() - entry[2])
                    if checked_wall < placed_ts:
                        self._schedule_stat(path_str)
                        return None
                except Exception:
                    pass
        return mb(size)

    # -- derived views ---------------------------------------------------
    def _closed_before(self, closed: dict, original: str, placed_at: str) -> bool:
        """True when an app close settles this placement.

        A close settles only placements recorded at or before it.
        A placement NEWER than the close is a re-conversion after
        a re-grab (the close deleted the old original, Sonarr
        brought it back, the encoder converted it again) — it is
        a live hold again and must surface, never hide behind the
        earlier close.
        """
        rec = closed.get(original)
        if rec is None:
            return False
        closed_at = str(rec.get("closed_at") or "")
        if not closed_at or not placed_at:
            return True
        return placed_at <= closed_at

    def _output_missing(self, output: str, original: str = "") -> bool:
        """Confirmed-missing check for a placement's converted file.

        Missing means: the output stat says absent AND its parent
        folder is reachable (an unmapped drive must never read as
        a missing file). Unknown (stat not landed yet) is not
        missing — the _stat_gen cache key refreshes the view when
        the stat lands. An in-place output (output IS the
        original) is never missing while the original stands.
        """
        if not output:
            return False
        if original and output.replace("\\", "/").lower() == original.replace("\\", "/").lower():
            return False
        _size, exists = self._stat_info(output)
        if exists is not False:
            return False
        parent = str(Path(output.replace("\\", "/")).parent)
        if parent and parent != ".":
            _psize, parent_exists = self._stat_info(parent)
            if parent_exists is False:
                return False  # cannot tell: folder unreachable
        return True

    def trusted_output_paths(self) -> set[str]:
        """Convertarr-made files (Patch 8 encode-always rule).

        Trust comes only from Convertarr's own records: placement
        outputs, plus processed entries whose recorded output is
        a different file Convertarr placed. A foreign file that
        merely matches the format profile is NOT trusted — its
        source cannot be verified (Dec 2026). Scope
        (10.5.1): new foreign files encode on arrival;
        grandfathered past skips stay skipped in normal
        operation and surface only under a compliance check.
        """
        trusted: set[str] = set()
        for p in self.placements():
            out = str(p.get("OutputPath") or "")
            if out:
                trusted.add(out.replace("\\", "/").lower())
        for e in self.processed():
            out = str(e.get("OutputPath") or "")
            path = str(e.get("Path") or "")
            if out and out.replace("\\", "/").lower() != path.replace("\\", "/").lower():
                trusted.add(out.replace("\\", "/").lower())
        return trusted

    def below_gate_pairs(self) -> list[dict]:
        """Placements awaiting the user's per-file call: below-gate holds
        (Replace mode) and manual-cleanup placements (Place mode).
        App-closed placements and placements whose original is
        confirmed gone are excluded — a closed row never lingers.

        Patch 5: the latest placement per original wins (a
        re-conversion supersedes the re-queued record), and a
        placement whose converted output is confirmed missing is
        flagged output_missing — it renders as re-conversion
        queued, never as an actionable hold."""
        closed = self.closed_records()
        cache_key = (self._sig_for("StateFile"), self._stat_gen,
                     tuple(sorted(closed.keys())))
        cached = self._derived_get("below_gate", cache_key)
        if cached is not None:
            return [dict(p) for p in cached]
        latest: dict[str, dict] = {}
        for p in self.placements():
            status = str(p.get("UnmonitorStatus"))
            if status not in ("BelowGate", "ManualCleanup"):
                continue
            original = str(p.get("OriginalPath") or "")
            if not original:
                continue
            placed_at = str(p.get("PlacedAt") or "")
            prior = latest.get(original)
            if prior is None or placed_at >= str(prior.get("PlacedAt") or ""):
                latest[original] = p
        pairs = []
        for original, p in latest.items():
            placed_at = str(p.get("PlacedAt") or "")
            if self._closed_before(closed, original, placed_at):
                continue  # settled by an app close; never re-ask
            output = str(p.get("OutputPath") or "")
            orig_recorded = _recorded_size(p.get("OriginalKey"))
            out_recorded = _recorded_size(p.get("OutputKey"))
            _size, exists = self._stat_info(original)
            if exists is False:
                continue  # confirmed gone; the encoder will settle the record
            # Overnight-replacement audit: the original at this
            # path is no longer the file the placement recorded
            # (Sonarr/Radarr upgraded it to a better release).
            # The hold resolves itself — the encoder re-queues
            # and re-converts the new file — so the pair leaves
            # the actionable set and must never be a close
            # target: closing would delete the NEW download.
            original_replaced = bool(
                exists and orig_recorded is not None
                and _size is not None and _size != orig_recorded)
            pairs.append({
                "original_path": original,
                "output_path": output,
                "original_recorded_size": orig_recorded,
                "output_recorded_size": out_recorded,
                "original_replaced": original_replaced,
                "source_quality": str(p.get("SourceQualityName") or ""),
                "quality": str(p.get("SourceResolution") or ""),
                "arr_kind": str(p.get("ArrKind") or ""),
                "episode_ids": list(p.get("EpisodeIds") or []),
                "movie_id": p.get("MovieId"),
                "series_id": p.get("SeriesId"),
                "manual_cleanup": str(p.get("UnmonitorStatus")) == "ManualCleanup",
                "original_mb": self._size_mb(original, orig_recorded, placed_at),
                "output_mb": self._size_mb(output, out_recorded, placed_at) if output else None,
                "placed_at": placed_at,
                "output_missing": self._output_missing(output, original),
                "requeued": bool(p.get("RequeuedAt")),
            })
        pairs.sort(key=lambda x: x["original_path"].lower())
        self._derived_put("below_gate", cache_key, pairs)
        return [dict(p) for p in pairs]

    def replace_blocked(self) -> list[dict]:
        closed = self.closed_records()
        cache_key = (self._sig_for("StateFile"), tuple(sorted(closed.keys())))
        cached = self._derived_get("replace_blocked", cache_key)
        if cached is not None:
            return [dict(x) for x in cached]
        out = []
        for p in self.placements():
            if self._closed_before(closed, str(p.get("OriginalPath") or ""),
                                   str(p.get("PlacedAt") or "")):
                continue  # settled by an app close
            if str(p.get("ReplaceStatus")) in ("Blocked", "Flagged", "Failed"):
                out.append({
                    "original_path": str(p.get("OriginalPath") or ""),
                    "output_path": str(p.get("OutputPath") or ""),
                    "status": str(p.get("ReplaceStatus")),
                    "error": str(p.get("ReplaceError") or p.get("LastError") or ""),
                    "source_quality": str(p.get("SourceQualityName") or ""),
                    "quality": str(p.get("SourceResolution") or ""),
                    "first_blocked_at": str(p.get("ReplaceFirstBlockedAt") or ""),
                    "arr_kind": str(p.get("ArrKind") or ""),
                    "episode_ids": list(p.get("EpisodeIds") or []),
                    "movie_id": p.get("MovieId"),
                    "series_id": p.get("SeriesId"),
                })
        self._derived_put("replace_blocked", cache_key, out)
        return [dict(x) for x in out]

    def recently_converted(self, limit: int = 15) -> list[dict]:
        closed = self.closed_records()
        cache_key = (self._sig_for("StateFile"), self._stat_gen,
                     tuple(sorted(closed.keys())))
        cached = self._derived_get("recently_converted", cache_key)
        if cached is None:
            placements = self.placements()
            # Latest placement per original: an older re-queued
            # record with a newer placement behind it was
            # re-converted; without one it is still queued.
            latest_at: dict[str, str] = {}
            for p in placements:
                orig = str(p.get("OriginalPath") or "")
                placed = str(p.get("PlacedAt") or "")
                if orig and placed >= latest_at.get(orig, ""):
                    latest_at[orig] = placed
            items = []
            for p in placements:
                original = str(p.get("OriginalPath") or "")
                output = str(p.get("OutputPath") or "")
                reclaimed = p.get("ReclaimedBytes") or 0
                status = str(p.get("UnmonitorStatus") or "")
                replace = str(p.get("ReplaceStatus") or "")
                placed_at = str(p.get("PlacedAt") or "")
                close_rec = closed.get(original) \
                    if self._closed_before(closed, original, placed_at) else None
                if close_rec is not None:
                    # Settled by an app close (accept best-available):
                    # say so, instead of leaving it labelled a hold.
                    outcome = "Closed — original deleted"
                    if not reclaimed:
                        reclaimed = close_rec.get("reclaimed_bytes") or 0
                elif p.get("RequeuedAt"):
                    # The converted file vanished and the encoder
                    # re-queued the original (Patch 5).
                    if latest_at.get(original, "") > placed_at:
                        outcome = "Re-converted (output was missing)"
                    else:
                        outcome = "Output missing — re-queued"
                elif self._output_missing(output, original):
                    # Derivation sees it before the encoder's next
                    # scan stamps the re-queue: never a "hold".
                    outcome = "Output missing"
                elif replace in ("Deleted", "Done", "ReplacedInPlace"):
                    outcome = "Replaced"
                elif status == "BelowGate":
                    outcome = "Below-gate hold"
                elif status == "ManualCleanup":
                    outcome = "Placed — cleanup manual"
                elif status == "Done":
                    outcome = "Unmonitored"
                else:
                    outcome = status or "Placed"
                items.append({
                    "path": output or original,
                    "original_path": original,
                    "placed_at": placed_at,
                    "outcome": outcome,
                    "reclaimed_mb": mb(reclaimed) if reclaimed else None,
                    "source_quality": str(p.get("SourceQualityName") or ""),
                    "arr_kind": str(p.get("ArrKind") or ""),
                    "series_id": p.get("SeriesId"),
                    "movie_id": p.get("MovieId"),
                })
            items.sort(key=lambda x: x["placed_at"], reverse=True)
            cached = self._derived_put("recently_converted", cache_key, items)
        return [dict(x) for x in cached[:limit]]

    def history(self, limit: int = 100) -> dict:
        cache_key = (self._sig_for("StateFile"), limit)
        cached = self._derived_get("history", cache_key)
        if cached is not None:
            return {**cached, "items": [dict(x) for x in cached["items"]]}
        items = self.recently_converted(limit=10_000)
        total_reclaimed = 0.0
        for p in self.placements():
            try:
                total_reclaimed += float(p.get("ReclaimedBytes") or 0)
            except Exception:
                pass
        result = {
            "items": items[:limit],
            "placements": len(self.placements()),
            "processed": len(self.processed()),
            "reclaimed_mb": mb(total_reclaimed),
        }
        self._derived_put("history", cache_key, result)
        return {**result, "items": [dict(x) for x in result["items"]]}

    # -- encoding progress file (Patch 6) ----------------------------------
    def progress_path(self) -> Path:
        """encoding-progress.json beside state.json / queue.json."""
        return self.config.path_for("StateFile").parent / "encoding-progress.json"

    def _progress_state(self) -> dict | None:
        """Live encode state from encoding-progress.json.

        Contract (encoder, Patch 6): written at encode start and
        refreshed every ~5s with {file, percent, fps, eta_seconds,
        started_at, updated_at}; cleared/idle at encode end. Key
        spellings are matched case-insensitively with common
        aliases tolerated.

        Returns None when the file is missing entirely (pre-Patch-6
        encoder — the caller falls back to log detection). When the
        file exists, returns {"encoding": {...} | None}: a fresh
        update (within PROGRESS_FRESH_SECONDS) with a file named
        means Encoding; stale or idle means Idle, and the log
        fallback must NOT resurrect a finished encode.
        """
        path = self.progress_path()
        sig = _file_sig(path)
        if sig is None:
            return None
        data = self._json.get(path, "obj")
        if not isinstance(data, dict):
            data = {}
        lowered = {str(k).lower(): v for k, v in data.items()}

        def pick(*names):
            for n in names:
                if n in lowered and lowered[n] not in (None, ""):
                    return lowered[n]
            return None

        file_value = pick("file", "path", "filepath", "input", "originalpath")
        state_value = str(pick("state", "status") or "")
        # Patch 7: State Paused is a live encode suspended in
        # place — same file/percent, frozen. It must render as
        # Paused, never as Idle/"stopped" (Dec 7 defect).
        # Patch 8: Decoding/Verifying/Placing are live phases of
        # the same file's chain — the card shows the phase, never
        # Idle, while the verified chain finishes (Dec 8 defect).
        # Patch 15 (Dec 2026): at 100% the card says
        # "Building file" — one stable label through the decode
        # check and placement, no flipping between TBD and
        # decoding wording. The encoder's Decoding/Placing
        # states and a 100% Encoding sample all read as the
        # building phase.
        paused = state_value.lower() == "paused"
        phase = {"decoding": "Building file", "verifying": "Building file",
                 "placing": "Building file"}.get(state_value.lower(), "")
        if (not file_value or lowered.get("idle") is True
                or (state_value and state_value.lower()
                    not in ("encoding", "paused", "decoding",
                            "verifying", "placing"))):
            return {"encoding": None}
        # Freshness: updated_at within the window, with the file's
        # own mtime as a tiebreak (a UTC-naive timestamp read as
        # local time must not mark a live encode stale).
        now_ts = time.time()
        ages = [now_ts - sig[0] / 1e9]
        updated_raw = pick("updated_at", "updatedat", "updated", "timestamp")
        if updated_raw:
            try:
                parsed = datetime.fromisoformat(str(updated_raw).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
                ages.append(now_ts - parsed.timestamp())
            except Exception:
                pass
        # A paused encode's progress file is refreshed every poll
        # too, but allow a wider window: a suspended HandBrake is
        # still the truth even if a write is briefly delayed.
        # Decoding is one blocking ffmpeg call in the encoder —
        # no heartbeat lands during it — so its window covers a
        # long decode; the encoder log cross-check below still
        # ends it the moment a PLACED/completion line lands.
        if paused:
            fresh_window = 120.0
        elif phase:
            fresh_window = 1800.0
        else:
            fresh_window = PROGRESS_FRESH_SECONDS
        fresh = any(-fresh_window <= a <= fresh_window for a in ages)
        if not fresh and not paused and not phase:
            # Patch 8 (Dec 8 defect, proven by test): the
            # encoder's in-poll join scan can starve progress
            # writes past the 15s window while HandBrake is
            # still encoding — the card read Idle at 96%. A
            # stale progress stamp alone never proves Idle:
            # cross-check the HandBrake log (fresh <90s) and the
            # encoder log (a HandBrake start for this file with
            # no PLACED/Batch-complete after it). Live evidence
            # keeps the card Encoding; only when every witness
            # is stale does the encode read Idle.
            if not self._encode_still_live(str(file_value)):
                return {"encoding": None}
        elif not fresh:
            return {"encoding": None}
        if phase and self._encode_chain_finished(str(file_value)):
            return {"encoding": None}
        progress = None
        raw_progress = pick("percent", "percentage", "progress", "pct")
        try:
            if raw_progress is not None:
                progress = max(0.0, min(100.0, float(raw_progress)))
        except Exception:
            progress = None
        eta_seconds = None
        raw_eta = pick("eta_seconds", "etaseconds", "eta")
        try:
            if raw_eta is not None:
                eta_seconds = int(float(raw_eta))
        except Exception:
            eta_seconds = None
        # An ETA is only estimable mid-encode (same rule as the log path).
        if progress is None or progress <= 0 or progress >= 100 or not eta_seconds:
            eta_seconds = None
        fps = None
        try:
            raw_fps = pick("fps")
            if raw_fps is not None:
                fps = float(raw_fps)
        except Exception:
            fps = None
        started_raw = str(pick("started_at", "startedat", "started", "start_time") or "")
        started_at = started_raw
        try:
            parsed_start = datetime.fromisoformat(started_raw.replace("Z", "+00:00"))
            if parsed_start.tzinfo is None:
                parsed_start = parsed_start.replace(tzinfo=datetime.now().astimezone().tzinfo)
            started_at = parsed_start.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
        file_str = str(file_value)
        # Patch 12 progress honesty. Two stale witnesses: the
        # progress stamp itself (encoder loop wedged — Dec 8:
        # UpdatedAt 20 min old) and a frozen percent with a
        # fresh stamp (HandBrake hung, poll still writing).
        # Either past 60s: the card stops pretending — ETA
        # drops to TBD and the stale duration is reported so
        # the UI can say "No progress reported for Xm".
        stale_seconds = None
        # Patch 12 (root-cause corrected): the encoder's timer
        # reports HandBrake CPU liveness. CPU-active with a
        # frozen percent means HandBrake is buffering output,
        # not hung — the card says "reporting delayed", never
        # "stalled", and no kill logic ever keys off it.
        hb_cpu_active = bool(pick("hb_cpu_active", "hbcpuactive"))
        reporting_delayed = bool(pick("reporting_delayed", "reportingdelayed"))
        # Patch 13: the encoder heartbeats UpdatedAt every ~1s
        # while HandBrake runs and stamps LastProgressUtc when
        # the percent last advanced, so three states are
        # distinguishable: percent advancing (live); percent
        # unchanged but reporting alive (fresh heartbeat —
        # HandBrake is encoding, percent updates as it
        # reports: "encoding…"); reporting dead (UpdatedAt
        # stale >60s: the Patch 12 checking message). Legacy
        # payloads without LastProgressUtc keep Patch 12
        # semantics (frozen-percent watch + CPU witness).
        heartbeat = bool(pick("heartbeat"))
        progress_age = None
        last_progress_raw = pick("last_progress_utc", "lastprogressutc")
        if last_progress_raw:
            try:
                parsed_lp = datetime.fromisoformat(
                    str(last_progress_raw).replace("Z", "+00:00"))
                if parsed_lp.tzinfo is None:
                    parsed_lp = parsed_lp.replace(
                        tzinfo=datetime.now().astimezone().tzinfo)
                progress_age = max(0.0, now_ts - parsed_lp.timestamp())
            except Exception:
                progress_age = None
        percent_stalled = False
        # Patch 15: 100% reached while the progress state still
        # reads Encoding (HandBrake done, the Decoding write
        # not yet landed) is the building phase too — the card
        # must not sit at 100% with a TBD ETA for that gap.
        building = bool(phase) or (
            not paused and progress is not None and progress >= 100)
        if building:
            phase = "Building file"
            eta_seconds = None
        if not paused and not phase:
            stamp_age = min(ages) if ages else 0.0
            frozen_for = 0.0
            watch = self._percent_watch
            if (watch is not None and watch[0] == file_str
                    and progress is not None and watch[1] is not None
                    and progress <= watch[1] + 0.005):
                frozen_for = max(0.0, now_ts - watch[2])
            else:
                self._percent_watch = (file_str, progress, now_ts)
            if progress_age is None:
                progress_age = frozen_for
            # Patch 14: between samples the ETA holds its
            # countdown (hold_eta); TBD only before the first
            # real sample or when reporting is dead (stale
            # stamp). A CPU-active encode with an unchanged
            # percent is "encoding…" / reporting-delayed —
            # never "No progress reported".
            def _apply_eta():
                prev = self._eta_watch
                same = prev is not None and prev[0] == file_str
                if eta_seconds is not None:
                    value = smooth_eta(prev[1], prev[2], prev[3],
                                       eta_seconds, progress, now_ts) \
                        if same else eta_seconds
                elif same:
                    value = hold_eta(prev[1], prev[2], now_ts)
                else:
                    value = None
                if value is not None:
                    self._eta_watch = (file_str, value, now_ts, progress)
                return value

            if progress_age is not None and last_progress_raw:
                # Patch 13 payload: the stamp is the reporting
                # witness; the percent age is its own witness.
                if stamp_age > PROGRESS_STALE_SECONDS:
                    stale_seconds = int(stamp_age)
                    eta_seconds = None
                    reporting_delayed = False
                elif progress_age > PERCENT_STALLED_SECONDS:
                    percent_stalled = True
                    reporting_delayed = hb_cpu_active
                    eta_seconds = _apply_eta()
                else:
                    eta_seconds = _apply_eta()
            else:
                if hb_cpu_active and frozen_for > PROGRESS_STALE_SECONDS:
                    reporting_delayed = True
                worst = max(stamp_age, frozen_for)
                if reporting_delayed:
                    eta_seconds = _apply_eta()
                elif worst > PROGRESS_STALE_SECONDS:
                    stale_seconds = int(worst)
                    eta_seconds = None
                else:
                    eta_seconds = _apply_eta()
        return {"encoding": {
            "path": file_str,
            "name": Path(file_str.replace("\\", "/")).name,
            "started_at": started_at,
            "progress": progress,
            "eta_seconds": eta_seconds,
            "fps": fps,
            "paused": paused,
            "phase": phase,
            "building": building,
            "stale_seconds": stale_seconds,
            "hb_cpu_active": hb_cpu_active,
            "reporting_delayed": reporting_delayed,
            "percent_stalled": percent_stalled,
            "heartbeat": heartbeat,
            "progress_age_seconds": (int(progress_age)
                                     if progress_age is not None else None),
            "size_mb": self._size_mb(file_str, None),
            "source": "progress",
        }}

    def _encode_chain_finished(self, file_value: str) -> bool:
        """True when the encoder log shows this file's chain ended.

        A PLACED line naming the file, or any Batch complete,
        after the last HandBrake start for it ends the chain.
        Used to retire Decoding/Placing phases the moment the
        chain lands, however fresh the progress stamp is.
        """
        try:
            lines = tail_lines(self.config.path_for("LogFile"), 1000,
                               max_bytes=2_000_000)
        except Exception:
            return False
        name = Path(file_value.replace("\\", "/")).name
        start_idx = None
        for idx in range(len(lines) - 1, -1, -1):
            if "HandBrake starting:" in lines[idx] and name in lines[idx]:
                start_idx = idx
                break
        if start_idx is None:
            return False
        for line in lines[start_idx + 1:]:
            if "PLACED" in line and name in line:
                return True
            if "Batch complete" in line or "Loop complete" in line:
                return True
        return False

    def _encode_still_live(self, file_value: str) -> bool:
        """Cross-check a stale progress stamp against live evidence.

        Live = HandBrake log written within 90s AND the encoder
        log shows a HandBrake start for this file with no chain
        completion after it. Either witness stale/absent means
        the encode is not proven live.
        """
        try:
            hb_age = time.time() - self.config.path_for(
                "HandBrakeLog").stat().st_mtime
        except Exception:
            return False
        if hb_age >= 90:
            return False
        try:
            lines = tail_lines(self.config.path_for("LogFile"), 1000,
                               max_bytes=2_000_000)
        except Exception:
            return False
        name = Path(file_value.replace("\\", "/")).name
        start_idx = None
        for idx in range(len(lines) - 1, -1, -1):
            if "HandBrake starting:" in lines[idx] and name in lines[idx]:
                start_idx = idx
                break
        if start_idx is None:
            return False
        return not self._encode_chain_finished(file_value)

    def encode_cost(self) -> dict:
        """Mid-encode cost of a restart/shutdown, for confirm steps.

        Minutes lost = work already spent on the current file:
        derived from ETA + progress when both are known
        (elapsed = eta * p / (100 - p)), else from started_at.
        Idle reports encoding=False so the UI can say plainly that
        nothing is encoding.
        """
        enc = self.now_encoding()
        if not enc:
            return {"encoding": False, "name": "", "path": "", "progress": None,
                    "eta_seconds": None, "minutes_lost": None, "started_at": ""}
        progress = enc.get("progress")
        eta = enc.get("eta_seconds")
        minutes = None
        if eta and progress and 0 < progress < 100:
            minutes = eta * progress / (100.0 - progress) / 60.0
        elif enc.get("started_at"):
            try:
                started = datetime.strptime(str(enc["started_at"]), "%Y-%m-%d %H:%M:%S")
                elapsed = (datetime.now() - started).total_seconds()
                if elapsed >= 0:
                    minutes = elapsed / 60.0
            except Exception:
                minutes = None
        return {"encoding": True, "name": enc.get("name") or "",
                "path": enc.get("path") or "", "progress": progress,
                "eta_seconds": eta, "minutes_lost": minutes,
                "started_at": enc.get("started_at") or ""}

    def reconverting(self) -> list[dict]:
        """Output-missing placements re-converting on their own (Patch 6).

        These leave Needs Attention entirely; the Queue page lists
        them with a state: "converting" when the live progress file
        names the file, otherwise "queued". A placement with a
        newer placement behind it has finished re-converting (the
        latest placement wins in below_gate_pairs, so it is no
        longer output-missing) and drops off this list.
        """
        enc = self.now_encoding()
        enc_path = str((enc or {}).get("path") or "")
        out = []
        for p in self.below_gate_pairs():
            if not p.get("output_missing") and not p.get("original_replaced"):
                continue
            converting = bool(enc_path) and _same_media_path(enc_path, p["original_path"])
            out.append({
                "original_path": p["original_path"],
                "output_path": p["output_path"],
                "name": Path(p["original_path"].replace("\\", "/")).name,
                "state": "converting" if converting else "queued",
                "reason": ("original replaced by a newer download"
                           if p.get("original_replaced") and not p.get("output_missing")
                           else "converted file missing"),
                "progress": (enc or {}).get("progress") if converting else None,
                "eta_seconds": (enc or {}).get("eta_seconds") if converting else None,
                "placed_at": p.get("placed_at") or "",
                "requeued": bool(p.get("requeued")),
                "arr_kind": p.get("arr_kind") or "",
                "series_id": p.get("series_id"),
                "movie_id": p.get("movie_id"),
            })
        out.sort(key=lambda x: x["name"].lower())
        return out

    def now_encoding(self) -> dict | None:
        # Patch 6: the encoder's progress file is the live source
        # of truth whenever it exists (fresh → Encoding, stale or
        # idle → Idle). The log-based detection below is only the
        # fallback for a missing progress file (first run before
        # the encoder update lands).
        progress_state = self._progress_state()
        if progress_state is not None:
            enc = progress_state["encoding"]
            return dict(enc) if enc else None
        log_path = self.config.path_for("LogFile")
        hb_path = self.config.path_for("HandBrakeLog")
        cache_key = (_file_sig(log_path), _file_sig(hb_path))
        cached = self._derived_get("now_encoding", cache_key)
        if cached is not None:
            return dict(cached) if cached else None
        result = self._now_encoding_uncached(log_path, hb_path)
        self._derived_put("now_encoding", cache_key, result)
        return dict(result) if result else None

    def _now_encoding_uncached(self, log_path: Path, hb_path: Path) -> dict | None:
        # Tweaks2 pairing fix (Dec 7 incident): the encoding file is derived
        # from the LAST "HandBrake starting:" line, never from the latest
        # "Processing:" line. A Processing line without a matching HandBrake
        # start means probing/pending, not encoding. An orphaned HandBrake
        # (encoder restarted mid-encode) still reports its true file.
        lines = tail_lines(log_path, 1000, max_bytes=2_000_000)
        hb_idx = None
        hb_input = None
        hb_started_at = ""
        for idx in range(len(lines) - 1, -1, -1):
            m = re.search(r'HandBrake starting:.*-i\s+"([^"]+)"', lines[idx])
            if m:
                hb_idx = idx
                hb_input = m.group(1)
                hb_started_at = lines[idx][1:20]
                break
        if hb_input is None:
            return None
        # A PLACED (or batch end) after the HandBrake start means it finished.
        hb_name = Path(hb_input.replace("\\", "/")).name
        for line in lines[hb_idx + 1:]:
            if "PLACED:" in line and hb_name in line:
                return None
            if "Batch complete" in line or "Loop complete" in line:
                return None
        # Liveness gate: fresh HandBrake log (<90s), or the HandBrake start
        # itself is within the last 90 seconds (log file not yet flushed).
        now_ts = time.time()
        hb_fresh = False
        try:
            hb_fresh = (now_ts - hb_path.stat().st_mtime) < 90
        except Exception:
            hb_fresh = False
        if not hb_fresh:
            try:
                started_ts = datetime.strptime(hb_started_at, "%Y-%m-%d %H:%M:%S").timestamp()
                if now_ts - started_ts >= 90:
                    return None
            except Exception:
                return None
        # Size from the matching Processing line when present.
        size_mb = None
        for line in lines:
            if "Processing:" in line and hb_input in line:
                m = re.search(r"\(([\d,]+\.\d+)\s*MB\)", line)
                if m:
                    try:
                        size_mb = float(m.group(1).replace(",", ""))
                    except Exception:
                        size_mb = None
                break
        progress = None
        eta_seconds = None
        if hb_fresh:
            hb_lines = tail_lines(hb_path, 80)
            for line in reversed(hb_lines):
                if progress is None:
                    m = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
                    if m:
                        progress = float(m.group(1))
                if eta_seconds is None:
                    eta_seconds = _parse_eta_seconds(line)
                if progress is not None and eta_seconds is not None:
                    break
        # An ETA is only estimable once HandBrake reports both real
        # progress and a positive ETA; until then the UI shows TBD.
        if progress is None or progress <= 0 or progress >= 100:
            eta_seconds = None
        # Patch 15: 100% in the log fallback is the building
        # phase too — same "Building file" label, never TBD.
        building = progress is not None and progress >= 100
        return {
            "path": hb_input,
            "name": hb_name,
            "started_at": hb_started_at,
            "progress": progress,
            "eta_seconds": eta_seconds,
            "phase": "Building file" if building else "",
            "building": building,
            "stale_seconds": None,
            "size_mb": size_mb,
        }

    def queue_snapshot(self) -> dict | None:
        """The encoder's live queue snapshot (queue.json beside state.json).

        Written by the encoder (10.1.0+) at batch start and updated as
        each file completes: {UpdatedAt, BatchStartedAt, Entries:
        [{Path, Name, SizeBytes, Tier, Decided, Status}]} in encode
        order, Status Queued|Encoding. Finished files are removed.
        Returns None when no snapshot file exists (pre-10.1.0
        encoder), so Up Next can fall back to the folder scan.
        """
        path = self.config.path_for("StateFile").parent / "queue.json"
        if _file_sig(path) is None:
            return None
        snap = self._json.get(path, "obj")
        return snap if isinstance(snap, dict) else {}

    def queue_snapshot_info(self) -> dict | None:
        """Snapshot freshness for the Queue page (Patch 5 proof).

        the user verifies the snapshot mechanism at a glance:
        "Queue snapshot 15:34:41 · 7 file(s)". UpdatedAt is UTC
        in queue.json; rendered in local time here.
        """
        snap = self.queue_snapshot()
        if snap is None:
            return None
        updated_raw = str(snap.get("UpdatedAt") or "")
        updated_local = updated_raw
        try:
            parsed = datetime.fromisoformat(updated_raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            updated_local = parsed.astimezone().strftime("%H:%M:%S")
        except Exception:
            pass
        # Patch 6: the header count is everything listed beneath
        # it — the Up Next rows the Queue page renders, including
        # decision-recorded entries the snapshot has not merged
        # yet. Any count carried by queue.json itself is ignored
        # in favour of the listed entries (Patch 5 bug: the header
        # said 0 while listing 5 decision-recorded files).
        try:
            listed = len(self.up_next())
            overflow = self.up_next_overflow()
        except Exception:
            entries = snap.get("Entries") or []
            listed = len(entries) if isinstance(entries, list) else 0
            overflow = 0
        return {
            "updated_at": updated_raw,
            "updated_local": updated_local,
            "batch_started_at": str(snap.get("BatchStartedAt") or ""),
            "count": listed,
            "overflow": overflow,
        }

    def up_next(self, limit: int = 10, scan_cap: int = 4000) -> list[dict]:
        """Mirror the encoder's real queue.

        Source of truth (Patch 4): the encoder's queue.json snapshot
        — ordered batch candidates minus the file encoding right
        now — plus app-recorded language decisions the encoder has
        not merged yet ("Decision recorded · queued", visible the
        moment the user clicks). Undecided pending files are excluded
        (they wait on the user, not on the encoder). With no snapshot
        (pre-10.1.0 encoder) the folder scan below is the fallback.
        """
        settings = self.config.settings()
        fingerprint = json.dumps({
            "folders": settings.get("WatchFolders") or [],
            "ext": settings.get("MediaExtensions") or [],
            "window": settings.get("RecentEpisodePriorityDays") or 0,
        }, sort_keys=True)
        now_enc = self.now_encoding()
        now_path = str((now_enc or {}).get("path") or "").lower()
        queue_path = self.config.path_for("StateFile").parent / "queue.json"
        cache_key = (self._sig_for("StateFile"), self._sig_for("PendingReTagFile"),
                     self._sig_for("RetagDecisionsFile"), _file_sig(queue_path),
                     _file_sig(self.progress_path()),
                     now_path, fingerprint, limit, scan_cap)
        now = time.monotonic()
        if self._up_next is not None and self._up_next[0] == cache_key and now < self._up_next[1]:
            return [dict(c) for c in self._up_next[2]]
        snap = self.queue_snapshot()
        if snap is not None:
            result = self._up_next_from_snapshot(snap, limit, now_path)
        else:
            result = self._up_next_uncached(settings, limit, scan_cap, now_path)
        self._up_next = (cache_key, now + UP_NEXT_TTL_SECONDS, result)
        return [dict(c) for c in result]

    def _up_next_from_snapshot(self, snap: dict, limit: int, now_path: str) -> list[dict]:
        state = self.state()
        processed_paths = {str(e.get("Path", "")).lower() for e in (state.get("Processed") or [])}
        flagged_paths = {str(e.get("Path", "")).lower() for e in (state.get("Flagged") or [])}
        placed_outputs = {str(p.get("OutputPath", "")).lower() for p in self.placements()}
        decided_paths = {str(d.get("Path", "")).lower() for d in self.decisions()}
        decided_paths |= {str(d.get("Path", "")).lower()
                          for d in (state.get("RetagDecisions") or [])}
        # A snapshot older than 15 minutes with nothing encoding is
        # stale (encoder stopped mid-batch): its entries no longer
        # describe a moving queue. Pre-merge decisions still show.
        stale = False
        if not now_path:
            try:
                updated = datetime.fromisoformat(str(snap.get("UpdatedAt") or ""))
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                stale = (datetime.now(timezone.utc) - updated).total_seconds() > 900
            except Exception:
                stale = False
        result: list[dict] = []
        seen: set[str] = set()
        if not stale:
            for e in snap.get("Entries") or []:
                if not isinstance(e, dict):
                    continue
                path = str(e.get("Path") or "")
                key = path.lower()
                if not path or key in seen:
                    continue
                status = str(e.get("Status") or "Queued")
                # The file encoding right now is never "next"
                # (Patch 6: matched from the live progress file,
                # with path-spelling normalization).
                if _same_media_path(path, now_path) or status in ("Encoding", "Done"):
                    continue
                seen.add(key)
                size_bytes = e.get("SizeBytes")
                # Patch 7 amendment (Dec 7 20:47 ruling): the
                # snapshot is the encoder's live queue truth — a
                # Queued entry is never dropped by the app's
                # processed/flagged/placed filters. Those filters
                # hid re-queued files (Wick Is Pain: in the batch,
                # invisible in Up Next). The encoder removes Done
                # entries itself; the app only excludes the file
                # encoding now.
                result.append({
                    "path": path,
                    "name": str(e.get("Name") or Path(path).name),
                    "size_mb": mb(size_bytes) if size_bytes else self._size_mb(path, None),
                    "mtime": 0,
                    "priority": str(e.get("Tier") or "") == "Priority" or bool(e.get("Priority")),
                    "decided": bool(e.get("Decided")) or key in decided_paths,
                })
        # Pre-merge visibility: a decision the user recorded in the app
        # shows as queued immediately, before the encoder's next
        # scan merges it into a batch snapshot.
        for key in sorted(decided_paths):
            if key in seen or _same_media_path(key, now_path):
                continue
            if key in processed_paths or key in flagged_paths or key in placed_outputs:
                continue
            path = next((str(d.get("Path") or "") for d in self.decisions()
                         if str(d.get("Path", "")).lower() == key), key)
            _size, exists = self._stat_info(path)
            if exists is False:
                continue
            seen.add(key)
            result.append({
                "path": path,
                "name": Path(path).name,
                "size_mb": self._size_mb(path, None),
                "mtime": 0,
                "priority": False,
                "decided": True,
            })
        self._up_next_total = len(result)
        return result[:limit]

    def _up_next_uncached(self, settings: dict, limit: int, scan_cap: int,
                          now_path: str = "") -> list[dict]:
        extensions = {str(e).lower() for e in (settings.get("MediaExtensions") or [])}
        state = self.state()
        processed_paths = {str(e.get("Path", "")).lower() for e in (state.get("Processed") or [])}
        flagged_paths = {str(e.get("Path", "")).lower() for e in (state.get("Flagged") or [])}
        pending_paths = {str(e.get("Path", "")).lower() for e in self.pending_retag()}
        decided_paths = {str(d.get("Path", "")).lower() for d in self.decisions()}
        # Decisions also live in state after the encoder merges them.
        decided_paths |= {str(d.get("Path", "")).lower()
                          for d in (state.get("RetagDecisions") or [])}
        placed_outputs = {str(p.get("OutputPath", "")).lower() for p in self.placements()}
        window_days = int(settings.get("RecentEpisodePriorityDays") or 0)
        now = datetime.now(timezone.utc).timestamp()
        candidates = []
        scanned = 0
        for folder in settings.get("WatchFolders") or []:
            root = Path(str(folder))
            if not root.exists():
                continue
            for dirpath, _dirs, files in os.walk(root):
                for name in files:
                    scanned += 1
                    if scanned > scan_cap:
                        break
                    p = Path(dirpath) / name
                    if p.suffix.lower() not in extensions:
                        continue
                    key = str(p).lower()
                    if _same_media_path(str(p), now_path):
                        continue  # encoding right now, not "next"
                    if key in processed_paths or key in flagged_paths or key in placed_outputs:
                        continue
                    decided = key in decided_paths
                    if key in pending_paths and not decided:
                        continue  # waiting on a language decision, not queued
                    try:
                        st = p.stat()
                    except Exception:
                        continue
                    priority = bool(window_days and (now - st.st_mtime) <= window_days * 86400 and st.st_mtime <= now + 86400)
                    candidates.append({
                        "path": str(p), "name": name, "size_mb": mb(st.st_size),
                        "mtime": st.st_mtime, "priority": priority,
                        "decided": decided,
                    })
                if scanned > scan_cap:
                    break
            if scanned > scan_cap:
                break
        candidates.sort(key=lambda c: (0 if c["priority"] else 1, c["mtime"]))
        self._up_next_total = len(candidates)
        return candidates[:limit]

    def up_next_overflow(self, limit: int = 10) -> int:
        """Queued files beyond the Up Next display cap (Patch 7
        amendment: the Dec 2026 ruling — Up Next shows up
        to 10 items; anything beyond is named "+N more", never
        silently dropped)."""
        rows = self.up_next(limit=limit)
        return max(0, self._up_next_total - len(rows))

    def status_summary(self, supervisor_status: dict) -> dict:
        cache_key = (
            self._sig_for("StateFile"), self._sig_for("PendingReTagFile"),
            self._sig_for("LogFile"), self._sig_for("HandBrakeLog"),
            self._sig_for("IgnoreListFile"),
            _file_sig(self.progress_path()),
            # Encoding liveness is time-based (15s window): bucket
            # the memo so a stale progress file flips to Idle on
            # the next poll even though no file changed.
            int(time.time() // 5),
            bool(supervisor_status.get("running")), bool(supervisor_status.get("paused")),
            self._stat_gen, tuple(sorted(self.closed_records().keys())),
        )
        if self._status_memo is not None and self._status_memo[0] == cache_key:
            return self._status_memo[1]
        state = self.state()
        pending = self.pending_retag()
        below = self.below_gate_pairs()
        # Output-missing pairs are re-converting on their own —
        # they need no call from the user, so they never inflate the
        # Needs Attention counts. Patch 6 removes them from Needs
        # Attention entirely (no rows, no counts segment); the
        # Queue page lists them via reconverting().
        below_actionable = [p for p in below
                            if not p.get("output_missing") and not p.get("original_replaced")]
        flagged = self.flagged()
        blocked = self.replace_blocked()
        # Truthful even for an orphaned HandBrake: if HandBrake is encoding,
        # say so, whoever started it.
        now_enc = self.now_encoding()
        if supervisor_status.get("paused") or (now_enc and now_enc.get("paused")):
            pill = "Paused"
        elif now_enc:
            pill = "Encoding"
        elif supervisor_status.get("running"):
            pill = "Idle"
        else:
            pill = "Stopped"
        # Patch 7: the live status payload carries Up Next + the
        # queue snapshot stamp so the Dashboard and Queue page
        # refresh their queue rows on the same 5s poll as Now
        # Encoding — no manual refresh (Dec 7 defect).
        try:
            live_up_next = self.up_next()
        except Exception:
            live_up_next = []
        try:
            live_snapshot = self.queue_snapshot_info()
        except Exception:
            live_snapshot = None
        result = {
            "pill": pill,
            "encoder": supervisor_status,
            "now_encoding": now_enc,
            "up_next": live_up_next,
            "up_next_overflow": self.up_next_overflow() if live_up_next else 0,
            "queue_snapshot": live_snapshot,
            "counts": {
                "processed": len(state.get("Processed") or []),
                "placements": len(state.get("Placements") or []),
                "flagged": len(flagged),
                "pending_retag": len(pending),
                "below_gate": len(below_actionable),
                "replace_blocked": len(blocked),
                "needs_attention": len(pending) + len(flagged) + len(below_actionable) + len(blocked),
            },
        }
        self._status_memo = (cache_key, result)
        return result
