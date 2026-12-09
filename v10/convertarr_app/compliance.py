"""Compliance suite: format census + engines 2-8, all real (Patch 7; engine 8 Patch 8.1).

Each engine runs in a background thread (conversions continue),
reports progress while it walks, stores its own result + findings,
and surfaces open findings as Needs Attention rows. Fixes are
per-file and conservative:

  - video compliance: report + "re-queue for conversion" fix
    (encoder funnel; the verified chain does the rest)
  - surround audit: report-only (the source is gone for converted
    files, so there is nothing safe to fix); the one fixable
    subset — a kept original beside an AAC-only output whose
    original carries English surround — offers re-queue
  - subtitle audit: standardize-to-SRT fix (replace originals, no
    backups — the user's rule; an original is deleted only after its
    .srt verifies)
  - remnant sweep: delete fix, approved remnant classes only,
    re-validated at delete time
  - arr audit: live sweep, same buckets as the digest audit;
    findings point at the Arr Audit panel
  - A/V sync spot-check: report-only while the A/V sync verdict
    is open

Engines accept an injectable probe function and file lister so the
test suite can drive them with synthetic libraries.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config_store import ConfigStore

CHECKS = [
    {"id": "format-census", "n": 1, "title": "Format census", "estimate": "~5 min",
     "desc": "An inventory of every file extension in the library. Its job: catch a video format Convertarr does not know about before it surprises you.",
     "fix": "None needed when clean; a new video extension would offer “teach Convertarr this format” after a decode check.",
     "looking_for": "video formats Convertarr does not know about yet, and how many MP4s it made itself versus files from elsewhere.",
     "runnable": True},
    {"id": "video-compliance", "n": 2, "title": "Video compliance", "estimate": "probe pass over the library (hours on a big library)",
     "desc": "Container, codec, and audio language/tags measured against your Conversion Profiles — dual-track aware, and compliance follows the profile.",
     "fix": "Re-queue for conversion, per file, from Needs Attention. The verified conversion chain does the rest.",
     "looking_for": "files that do not match your conversion profile — wrong container or codec, missing English AAC stereo, non-English tracks — and files Convertarr did not make.",
     "runnable": True},
    {"id": "surround-audit", "n": 3, "title": "Surround audit", "estimate": "~20 min probe pass",
     "desc": "Which files carry a surround track, and which are AAC-only. Reported for your information — never forced, and it never blocks a conversion.",
     "fix": "None — informational only, except a kept original with surround beside an AAC-only output, which offers re-queue.",
     "looking_for": "which files carry an English surround track and which are stereo-only, so you can see what your 5.1 setup will actually play.",
     "runnable": True},
    {"id": "subtitle-audit", "n": 4, "title": "Subtitle audit", "estimate": "~15 min",
     "desc": "External subtitle formats, standardized to .srt — the one format every player reads.",
     "fix": "Standardize to SRT: originals are replaced, never backed up; an original is deleted only after its .srt verifies.",
     "looking_for": "external subtitle files that are not .srt yet, the one format every player reads.",
     "runnable": True},
    {"id": "remnant-sweep", "n": 5, "title": "Remnant sweep", "estimate": "~5 min",
     "desc": "Partial transfers, temp files, and orphan clutter that no longer belongs to anything.",
     "fix": "Delete remnants per file from Needs Attention — approved remnant classes only, re-checked at delete time.",
     "looking_for": "leftover clutter — partial downloads, stale temp files, zero-byte videos — that no longer belongs to anything.",
     "runnable": True},
    {"id": "arr-audit", "n": 6, "title": "Arr audit", "estimate": "~2 min",
     "desc": "Downloaded-but-still-monitored movies and episodes, bucketed as expected holds, pending decisions, repair-ready, dormant, or unexplained.",
     "fix": "Unmonitor All / Unmonitor Selected on the Arr Audit panel.", "looking_for": "downloaded files Sonarr/Radarr still monitor, sorted into holds, pending decisions, and repairs.",
     "runnable": True},
    {"id": "av-sync", "n": 7, "title": "A/V sync spot-check", "estimate": "~1 min per sampled file",
     "desc": "Samples files and compares audio/video stream timing, so a conversion that drifts out of sync is caught by measurement instead of by ear.",
     "fix": "Report-only for now: flagged files list their measured drift; re-convert or mark-as-is stays your call.",
     "looking_for": "sampled files whose audio and video timing drift apart, measured instead of guessed.",
     "runnable": True},
    {"id": "foreign-review", "n": 8, "title": "Files Convertarr didn't make", "estimate": "~5 min (no probing)",
     "desc": "Every video file Convertarr did not itself produce — grandfathered past skips and baselined files included. Normal operation leaves grandfathered files skipped (encode-always is going-forward only); this review is where they are found.",
     "fix": "Review-only by default: re-queue per file or in bulk from First-Run Setup or Needs Attention. Nothing queues without your explicit click.",
     "looking_for": "every video file Convertarr did not make itself, so you can decide per file whether to replace it with a verified conversion.",
     "runnable": True},
]

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".divx", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts", ".vob", ".webm", ".flv", ".rm", ".rmvb", ".ogv", ".3gp", ".f4v"}
SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".sub", ".vtt", ".smi", ".sbv", ".ttml", ".dfxp"}
MAX_FINDINGS = 500
AV_SYNC_SAMPLE_CAP = 300
AV_SYNC_DURATION_FLAG_SECONDS = 1.0
AV_SYNC_START_FLAG_SECONDS = 0.5


def finding_id(check_id: str, key: str) -> str:
    digest = hashlib.sha1(key.lower().encode("utf-8", "ignore")).hexdigest()[:12]
    return f"{check_id}:{digest}"


def _is_english(lang) -> bool:
    return str(lang or "").strip().lower() in ("eng", "en", "english")


def hidden_subprocess_kwargs() -> dict:
    """Kwargs that keep a console child invisible (Patch 11).

    Convertarr.exe is a windowed (no-console) process, so a plain
    subprocess.run of ffprobe/ffmpeg/powershell allocates a fresh
    console window per spawn — the flashing windows seen on
    the encode PC while check 2 probed (Dec 2026). CREATE_NO_WINDOW (plus
    stdin DEVNULL) keeps every probe fully hidden. On non-Windows
    the flag does not exist and no kwargs are needed."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW,
                "stdin": subprocess.DEVNULL}
    return {}


def probe_with_ffprobe(ffprobe: str, path: Path, timeout: int = 30) -> dict | None:
    """ffprobe JSON for one file, or None when unreadable."""
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "quiet", "-print_format", "json",
             "-show_streams", "-show_format", str(path)],
            capture_output=True, timeout=timeout, **hidden_subprocess_kwargs())
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout.decode("utf-8", "replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def summarize_streams(probe: dict) -> dict:
    """Reduce ffprobe JSON to the facts the engines judge."""
    streams = probe.get("streams") or []
    video = [s for s in streams if s.get("codec_type") == "video"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]

    def lang(s):
        tags = s.get("tags") or {}
        return str(tags.get("language") or "").strip().lower()

    def dur(s):
        try:
            return float(s.get("duration"))
        except Exception:
            return None

    def start(s):
        try:
            return float(s.get("start_time"))
        except Exception:
            return None

    fmt = probe.get("format") or {}
    try:
        format_duration = float(fmt.get("duration"))
    except Exception:
        format_duration = None
    return {
        "video_codec": (str(video[0].get("codec_name") or "").lower() if video else ""),
        "width": (video[0].get("width") if video else None),
        "height": (video[0].get("height") if video else None),
        "video_duration": dur(video[0]) if video else None,
        "video_start": start(video[0]) if video else None,
        "format_duration": format_duration,
        "audio": [{
            "codec": str(a.get("codec_name") or "").lower(),
            "channels": a.get("channels"),
            "language": lang(a),
            "duration": dur(a),
            "start": start(a),
        } for a in audio],
        "subtitles": [{
            "codec": str(s.get("codec_name") or "").lower(),
            "language": lang(s),
        } for s in subs],
    }


class ComplianceRunner:
    def __init__(self, config: ConfigStore, app_state, reader=None, arr=None,
                 probe_fn=None, lister_fn=None, encoder_busy_fn=None,
                 probe_workers: int | None = None):
        self.config = config
        self.app_state = app_state
        self.reader = reader
        self.arr = arr
        self._probe_fn = probe_fn
        self._lister_fn = lister_fn
        # Patch 11 (Dec 8): compliance probing starved the encoder
        # scan — 32 min without a Found line while check 2 probed;
        # after a reboot without compliance the scan found imports
        # in ~4 min. Probing now (a) runs in parallel, (b) skips
        # trusted Convertarr-made files, and (c) yields while the
        # encoder has work: encoder_busy_fn reports pending encode
        # work and probing pauses (honestly, on the bar) until the
        # encoder is free. Core function wins.
        self._encoder_busy_fn = encoder_busy_fn
        self._probe_workers_override = probe_workers
        self._paused = False
        self._paused_total = 0.0
        self._pause_started_at: float | None = None
        self._thread: threading.Thread | None = None
        self.running: str | None = None
        self.progress: dict = {}
        # Patch 9 (Dec 2026): the Dashboard progress bar needs
        # to know WHICH check is running and to reset when the
        # next check starts. _check_seq increments at every check
        # start; _run_all marks a Run All sequence.
        self._check_seq = 0
        self._run_all = False
        # Patch 10 (Dec 2026): the progress bar carries a timer
        # like the encoder's — "TBD" until a rate is estimable,
        # then a countdown. _check_started_at anchors elapsed/ETA
        # and resets with every check.
        self._check_started_at: float | None = None

    # -- plumbing -------------------------------------------------------
    def results(self) -> dict:
        return dict(self.app_state.get("compliance_results") or {})

    def findings(self) -> list[dict]:
        """Open compliance findings for Needs Attention.

        Each check stores its findings in its result as
        [{id, title, detail, fix, path?}]. Census findings are
        derived here too so results recorded before findings
        existed still surface. Ignored findings are filtered by
        the caller.
        """
        out = []
        for check_id, result in self.results().items():
            if not isinstance(result, dict):
                continue
            stored = result.get("findings")
            if isinstance(stored, list) and stored:
                for f in stored:
                    if isinstance(f, dict) and f.get("id"):
                        out.append({"check": check_id, **f})
                continue
            if check_id == "format-census" and result.get("non_mp4_video"):
                for ext in result.get("unknown_video_exts") or []:
                    out.append({
                        "id": f"census:{ext}", "check": check_id,
                        "title": f"Non-MP4 video format present: {ext}",
                        "detail": (f"The format census found {result.get('non_mp4_video')} "
                                   f"non-MP4 video file(s); {ext} is among the formats present. "
                                   "Teach Convertarr the format or convert the files."),
                        "fix": "ignore",
                    })
        return out

    def reset_results(self) -> int:
        """Patch 14 (Dec 2026): clear every stored
        check result — findings and census aggregates alike —
        so the checks start fresh and findings regenerate on
        the next Run All. Returns how many check results were
        cleared. Encoder state, placements and decisions are
        not compliance data and are never touched here."""
        cleared = len(self.results())
        self.app_state.set("compliance_results", {})
        self.progress = {}
        self._check_started_at = None
        return cleared

    def _store_result(self, check_id: str, result: dict) -> None:
        all_results = self.results()
        all_results[check_id] = result
        self.app_state.set("compliance_results", all_results)

    def _probe(self, path: Path) -> dict | None:
        if self._probe_fn is not None:
            return self._probe_fn(path)
        settings = self.config.settings()
        return probe_with_ffprobe(str(settings.get("FFprobe") or "ffprobe"), path)

    def _watch_folders(self) -> list[Path]:
        settings = self.config.settings()
        return [Path(str(f)) for f in (settings.get("WatchFolders") or [])]

    def _list_files(self) -> list[Path]:
        if self._lister_fn is not None:
            return list(self._lister_fn())
        out: list[Path] = []
        for root in self._watch_folders():
            if not root.exists():
                continue
            for dirpath, _dirs, files in os.walk(root):
                for name in files:
                    out.append(Path(dirpath) / name)
        return out

    def _video_files(self) -> list[Path]:
        return [p for p in self._list_files() if p.suffix.lower() in VIDEO_EXTS]

    def _set_progress(self, check_id: str, done: int, total: int, current: str = "") -> None:
        self.progress = {"check": check_id, "done": done, "total": total,
                         "current": current}

    def _begin_check(self, check_id: str) -> None:
        """Start a check: progress resets to zero and the sequence
        bumps, so the Dashboard bar visibly restarts for the new
        check (Dec 2026)."""
        self.running = check_id
        self._check_seq += 1
        self._check_started_at = time.time()
        self._paused = False
        self._paused_total = 0.0
        self._pause_started_at = None
        self._set_progress(check_id, 0, 0)

    # -- Patch 11: parallel, yielding probes ------------------------------
    def _probe_workers(self) -> int:
        if self._probe_workers_override:
            return max(1, min(16, int(self._probe_workers_override)))
        try:
            workers = int(self.config.settings().get("ComplianceProbeWorkers") or 6)
        except Exception:
            workers = 6
        return max(1, min(16, workers))

    def _encoder_busy(self) -> bool:
        if self._encoder_busy_fn is None:
            return False
        try:
            return bool(self._encoder_busy_fn())
        except Exception:
            return False

    def _wait_for_encoder(self, check_id: str, done: int, total: int,
                          current: str = "") -> None:
        """Yield probing while the encoder has pending work.

        The bar reports the pause honestly ("paused" in the
        snapshot); paused time is excluded from the ETA rate so
        the countdown stays truthful after probing resumes."""
        while self._encoder_busy():
            now = time.time()
            if not self._paused:
                self._paused = True
                self._pause_started_at = now
            self._set_progress(check_id, done, total, current)
            time.sleep(0.5)
        if self._paused:
            if self._pause_started_at is not None:
                self._paused_total += max(0.0, time.time() - self._pause_started_at)
            self._paused = False
            self._pause_started_at = None

    def _probe_many(self, files: list[Path], check_id: str,
                    total: int | None = None, done_offset: int = 0) -> list:
        """Probe files in parallel (bounded), yielding to the
        encoder between chunks. Returns [(path, probe|None)] in
        the original file order, so findings keep their order.
        Progress advances as chunks complete; total/done_offset
        let a caller count already-settled files (trusted skips)
        in the bar's denominator from the start."""
        results: list = [None] * len(files)
        workers = self._probe_workers()
        chunk = max(1, workers * 4)
        grand_total = len(files) + done_offset if total is None else total
        done = done_offset
        for start in range(0, len(files), chunk):
            batch = files[start:start + chunk]
            self._wait_for_encoder(check_id, done, grand_total,
                                   batch[0].name if batch else "")
            if workers == 1 or len(batch) == 1:
                probed = [self._probe(p) for p in batch]
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    probed = list(pool.map(self._probe, batch))
            for offset, probe in enumerate(probed):
                results[start + offset] = (batch[offset], probe)
            done += len(batch)
            self._set_progress(check_id, done, grand_total, batch[-1].name)
        return results

    def progress_snapshot(self, now: float | None = None) -> dict:
        """Live compliance progress for the status API / Dashboard
        bar (Patch 9; timer Patch 10). Names the running check,
        carries a percent when the check reports a countable
        total, and flags indeterminate (named, still resets per
        check) when it does not. The timer mirrors the encoder's:
        eta_seconds stays None ("TBD") until a rate can be
        estimated from done/total over elapsed time, then counts
        down; elapsed_seconds always counts up while a check
        runs. Idle -> running None, percent None, timer None."""
        check_id = self.running
        check = next((c for c in CHECKS if c["id"] == check_id), None)
        prog = dict(self.progress or {})
        done = int(prog.get("done") or 0)
        total = int(prog.get("total") or 0)
        percent = None
        if check_id and total > 0:
            percent = round(min(100.0, 100.0 * done / total), 1)
        started_at = self._check_started_at if check_id else None
        elapsed = None
        eta = None
        if started_at is not None:
            moment = time.time() if now is None else now
            elapsed = round(max(0.0, moment - started_at), 1)
            # Patch 11: paused-for-the-encoder time does not count
            # against the probe rate, so the countdown stays honest.
            paused_span = self._paused_total
            if self._paused and self._pause_started_at is not None:
                paused_span += max(0.0, moment - self._pause_started_at)
            active = max(0.0, elapsed - paused_span)
            if total > 0 and done > 0 and active > 0:
                eta = round(active * max(0, total - done) / done, 1)
        return {
            "running": check_id,
            "check": check_id,
            "title": (check or {}).get("title") or "",
            "why": (check or {}).get("looking_for") or "",
            "paused": bool(check_id and self._paused),
            "n": (check or {}).get("n"),
            "total_checks": len(CHECKS),
            "run_all": bool(self._run_all and check_id),
            "sequence": self._check_seq,
            "done": done,
            "total": total,
            "percent": percent,
            "indeterminate": bool(check_id and percent is None),
            "started_at": started_at,
            "elapsed_seconds": elapsed,
            "eta_seconds": eta,
            "current": str(prog.get("current") or ""),
            # Backward-compatible nested progress (Patch 7 shape).
            "progress": {"check": prog.get("check") or check_id,
                         "done": done, "total": total,
                         "current": str(prog.get("current") or "")},
        }

    def _run_background(self, check_id: str, title: str, work) -> dict:
        if self.running:
            return {"ok": False, "message": f"{self.running} is already running."}
        self._run_all = False
        self._begin_check(check_id)

        def runner():
            try:
                result = work()
                self._store_result(check_id, result)
            except Exception as exc:  # noqa: BLE001 - surfaced on the card
                self._store_result(check_id, {
                    "status": "error", "ran_at": time.strftime("%Y-%m-%d %H:%M"),
                    "summary": f"{title} failed: {exc}",
                    "findings": [],
                })
            finally:
                self.running = None
                self.progress = {}
                self._run_all = False
                self._check_started_at = None

        self._thread = threading.Thread(target=runner, daemon=True)
        self._thread.start()
        return {"ok": True, "message": f"{title} started. It runs in the background; encoding continues."}

    # -- dispatch ---------------------------------------------------------
    def run_check(self, check_id: str) -> dict:
        check = next((c for c in CHECKS if c["id"] == check_id), None)
        if check is None:
            return {"ok": False, "message": "Unknown compliance check."}
        engines = {
            "format-census": self._census_work,
            "video-compliance": self._video_work,
            "surround-audit": self._surround_work,
            "subtitle-audit": self._subtitle_work,
            "remnant-sweep": self._remnant_work,
            "arr-audit": self._arr_audit_work,
            "av-sync": self._av_sync_work,
            "foreign-review": self._foreign_review_work,
        }
        return self._run_background(check_id, check["title"], engines[check_id])

    def run_all(self) -> dict:
        """Run All: every engine in order, sequentially in one
        background thread. The long-time warning is confirmed in
        the UI before this is ever called."""
        if self.running:
            return {"ok": False, "message": f"{self.running} is already running."}
        self.running = "run-all"
        self._run_all = True

        def runner():
            try:
                for check in CHECKS:
                    self._begin_check(check["id"])
                    try:
                        result = {
                            "format-census": self._census_work,
                            "video-compliance": self._video_work,
                            "surround-audit": self._surround_work,
                            "subtitle-audit": self._subtitle_work,
                            "remnant-sweep": self._remnant_work,
                            "arr-audit": self._arr_audit_work,
                            "av-sync": self._av_sync_work,
                            "foreign-review": self._foreign_review_work,
                        }[check["id"]]()
                        self._store_result(check["id"], result)
                    except Exception as exc:  # noqa: BLE001
                        self._store_result(check["id"], {
                            "status": "error", "ran_at": time.strftime("%Y-%m-%d %H:%M"),
                            "summary": f"{check['title']} failed: {exc}", "findings": [],
                        })
            finally:
                self.running = None
                self.progress = {}
                self._run_all = False
                self._check_started_at = None

        self._thread = threading.Thread(target=runner, daemon=True)
        self._thread.start()
        return {"ok": True, "message": (
            f"Run All started: all {len(CHECKS)} checks run in order in the background. "
            "Encoding continues; each card fills in as its check finishes.")}

    def run_format_census(self) -> dict:
        return self.run_check("format-census")

    def _trusted_paths(self) -> set[str]:
        if self.reader is None:
            return set()
        try:
            return self.reader.trusted_output_paths()
        except Exception:
            return set()

    # -- 1: format census --------------------------------------------------
    def _census_work(self) -> dict:
        settings = self.config.settings()
        excluded = {".png", ".jpg", ".jpeg", ".xml", ".srt", ".nfo", ".mp4"}
        counts: dict[str, int] = {}
        seen = 0
        video_non_mp4 = 0
        # Patch 8 encode-always (scope 10.5.1): "compliant"
        # means Convertarr-made. MP4s split into trusted (our
        # placements) and foreign (right format, unverified
        # source). Foreign files surface HERE, under a
        # compliance check - normal operation leaves
        # grandfathered past skips skipped (Dec 2026).
        trusted = self._trusted_paths()
        trusted_mp4 = 0
        foreign_mp4 = 0
        files = self._list_files()
        for i, p in enumerate(files):
            seen += 1
            ext = p.suffix.lower()
            if ext == ".mp4":
                if str(p).replace("\\", "/").lower() in trusted:
                    trusted_mp4 += 1
                else:
                    foreign_mp4 += 1
            if ext not in excluded:
                counts[ext or "(none)"] = counts.get(ext or "(none)", 0) + 1
                if ext in VIDEO_EXTS:
                    video_non_mp4 += 1
            if i % 2000 == 0:
                self._set_progress("format-census", i, len(files), p.name)
        unknown_video = sorted(e for e in counts if e in VIDEO_EXTS)
        findings = [{
            "id": f"census:{ext}",
            "title": f"Non-MP4 video format present: {ext}",
            "detail": (f"The format census found {video_non_mp4} non-MP4 video "
                       f"file(s); {ext} is among the formats present. Teach "
                       "Convertarr the format or convert the files."),
            "fix": "ignore",
        } for ext in unknown_video]
        trust_note = (f" MP4 trust: {trusted_mp4:,} Convertarr-made, "
                      f"{foreign_mp4:,} foreign (not Convertarr-made; "
                      "found under this compliance check - normal "
                      "operation leaves grandfathered past skips "
                      "skipped, and new foreign files encode on "
                      "arrival).")
        return {
            "status": "done",
            "ran_at": time.strftime("%Y-%m-%d %H:%M"),
            "files_seen": seen,
            "counts": dict(sorted(counts.items(), key=lambda kv: -kv[1])),
            "non_mp4_video": video_non_mp4,
            "trusted_mp4": trusted_mp4,
            "foreign_mp4_candidates": foreign_mp4,
            "unknown_video_exts": unknown_video,
            "findings": findings,
            "clean": video_non_mp4 == 0,
            "summary": ("No unconsidered video formats — library video is MP4."
                        if video_non_mp4 == 0 else
                        f"{video_non_mp4} non-MP4 video file(s) present ({', '.join(unknown_video)}).")
                       + trust_note,
        }

    # -- 2: video compliance ----------------------------------------------
    def _expected_video_codec(self) -> str:
        settings = self.config.settings()
        codec = str(settings.get("VideoCodec") or "x264").lower()
        return "hevc" if codec in ("x265", "hevc", "h265") else "h264"

    def video_findings_for(self, path: Path, probe: dict) -> list[str]:
        """Compliance violations for one probed file (empty = compliant).

        Patch 8 (scope 10.5.1): compliant means
        Convertarr-made. A foreign file that matches the
        format profile is still a finding here — its source
        cannot be verified. Normal operation leaves
        grandfathered past skips skipped; this check is where
        they are found, and the user's per-file re-queue click
        runs the verified chain. Nothing queues without it.
        """
        info = summarize_streams(probe)
        problems = []
        if str(path).replace("\\", "/").lower() not in self._trusted_paths():
            problems.append("not Convertarr-made (foreign file — "
                            "found under this compliance check; "
                            "re-queue to encode it)")
        if path.suffix.lower() != ".mp4":
            problems.append(f"container is {path.suffix.lower()}, not MP4")
        expected = self._expected_video_codec()
        if not info["video_codec"]:
            problems.append("no video stream found")
        elif info["video_codec"] != expected:
            problems.append(f"video codec is {info['video_codec']}, profile expects {expected}")
        english_aac = [a for a in info["audio"]
                       if _is_english(a["language"]) and a["codec"] == "aac"
                       and (a["channels"] or 0) in (1, 2)]
        if not english_aac:
            problems.append("no English AAC stereo track")
        for a in info["audio"]:
            if not _is_english(a["language"]):
                problems.append(f"non-English audio track ({a['language'] or 'untagged'})")
                break
        for a in info["audio"]:
            if a["codec"] not in ("aac", "ac3", "eac3"):
                problems.append(f"audio codec {a['codec']} is outside the profile (AAC/AC3/EAC3)")
                break
        for s in info["subtitles"]:
            if not _is_english(s["language"]):
                problems.append(f"non-English subtitle track ({s['language'] or 'untagged'})")
                break
        return problems

    def _video_work(self) -> dict:
        files = self._video_files()
        findings: list[dict] = []
        probed = 0
        unreadable = 0
        noncompliant = 0
        # Patch 11: trusted Convertarr-made MP4s were verified at
        # placement (decode + stream checks in the chain), so the
        # probe pass skips them; everything else probes in
        # parallel and yields to the encoder (see _probe_many).
        trusted = self._trusted_paths()
        to_probe = [p for p in files
                    if not (p.suffix.lower() == ".mp4"
                            and str(p).replace("\\", "/").lower() in trusted)]
        trusted_skipped = len(files) - len(to_probe)
        for path, probe in self._probe_many(to_probe, "video-compliance",
                                            total=len(files),
                                            done_offset=trusted_skipped):
            if probe is None:
                unreadable += 1
                continue
            probed += 1
            problems = self.video_findings_for(path, probe)
            if not problems:
                continue
            noncompliant += 1
            if len(findings) < MAX_FINDINGS:
                findings.append({
                    "id": finding_id("video-compliance", str(path)),
                    "title": f"Video not compliant: {path.name}",
                    "detail": (f"{'; '.join(problems)}. Re-queue converts it through "
                               "the normal verified chain."),
                    "fix": "requeue",
                    "path": str(path),
                })
        self._set_progress("video-compliance", len(files), len(files))
        return {
            "status": "done", "ran_at": time.strftime("%Y-%m-%d %H:%M"),
            "files_seen": len(files), "probed": probed, "unreadable": unreadable,
            "trusted_skipped": trusted_skipped,
            "noncompliant": noncompliant,
            "findings": findings,
            "findings_capped": noncompliant > len(findings),
            "clean": noncompliant == 0,
            "summary": (f"{probed:,} file(s) probed: {noncompliant:,} not compliant"
                        + (f", {unreadable:,} unreadable" if unreadable else "")
                        + (f"; {trusted_skipped:,} Convertarr-made file(s) skipped "
                           "(verified at placement)" if trusted_skipped else "")
                        + ("." if noncompliant else " — library matches the profile.")),
        }

    # -- 3: surround audit --------------------------------------------------
    def _surround_work(self) -> dict:
        files = [p for p in self._video_files() if p.suffix.lower() == ".mp4"]
        with_surround = 0
        aac_only = 0
        unreadable = 0
        findings: list[dict] = []
        # Fixable subset: a kept original beside the output whose
        # English surround the output lacks (below-gate holds).
        originals_with_surround: dict[str, bool] = {}
        if self.reader is not None:
            try:
                for pair in self.reader.below_gate_pairs():
                    originals_with_surround[str(pair.get("output_path") or "").lower()] = True
            except Exception:
                pass
        for path, probe in self._probe_many(files, "surround-audit"):
            if probe is None:
                unreadable += 1
                continue
            info = summarize_streams(probe)
            has_surround = any(
                _is_english(a["language"]) and a["codec"] in ("ac3", "eac3")
                and (a["channels"] or 0) > 2 for a in info["audio"])
            if has_surround:
                with_surround += 1
                continue
            aac_only += 1
            if str(path).lower() in originals_with_surround and len(findings) < MAX_FINDINGS:
                findings.append({
                    "id": finding_id("surround-audit", str(path)),
                    "title": f"AAC-only output, original kept: {path.name}",
                    "detail": ("This converted file has no English surround track, and "
                               "its original is still beside it. If the original carries "
                               "surround, re-queueing re-converts with the surround kept."),
                    "fix": "requeue",
                    "path": str(path),
                })
        self._set_progress("surround-audit", len(files), len(files))
        return {
            "status": "done", "ran_at": time.strftime("%Y-%m-%d %H:%M"),
            "files_seen": len(files), "with_surround": with_surround,
            "aac_only": aac_only, "unreadable": unreadable,
            "findings": findings,
            "clean": True,  # informational: AAC-only is never a failure
            "summary": (f"{with_surround:,} file(s) carry English surround; "
                        f"{aac_only:,} are AAC-only (informational — surround is "
                        "kept when the source has one and is never forced)."),
        }

    # -- 4: subtitle audit ----------------------------------------------------
    def _subtitle_work(self) -> dict:
        files = self._list_files()
        subs = [p for p in files if p.suffix.lower() in SUBTITLE_EXTS]
        findings: list[dict] = []
        non_srt = 0
        for i, path in enumerate(subs):
            if i % 25 == 0:
                self._set_progress("subtitle-audit", i, len(subs), path.name)
            if path.suffix.lower() == ".srt":
                continue
            non_srt += 1
            if len(findings) < MAX_FINDINGS:
                findings.append({
                    "id": finding_id("subtitle-audit", str(path)),
                    "title": f"Subtitle not SRT: {path.name}",
                    "detail": (f"{path.suffix.lower()} subtitle. Standardize converts it "
                               "to .srt, verifies the result, then replaces the "
                               "original (no backup — your rule)."),
                    "fix": "subtitle-standardize",
                    "path": str(path),
                })
        self._set_progress("subtitle-audit", len(subs), len(subs))
        return {
            "status": "done", "ran_at": time.strftime("%Y-%m-%d %H:%M"),
            "files_seen": len(subs), "non_srt": non_srt,
            "findings": findings,
            "findings_capped": non_srt > len(findings),
            "clean": non_srt == 0,
            "summary": (f"{len(subs):,} external subtitle(s): {non_srt:,} not SRT."
                        if non_srt else
                        f"{len(subs):,} external subtitle(s), all SRT."),
        }

    # -- 5: remnant sweep -----------------------------------------------------
    @staticmethod
    def remnant_class(path: Path, now: float | None = None) -> str | None:
        """Approved remnant classes only. Returns the class or None."""
        now = time.time() if now is None else now
        name = path.name.lower()
        try:
            st = path.stat()
        except Exception:
            return None
        age = now - st.st_mtime
        if name.endswith(".nfo-orig"):
            return "nfo-orig sidecar"
        if name.endswith(".encoding.tmp") and age > 3600:
            return "stale encode temp"
        if path.suffix.lower() in (".part", ".crdownload") and age > 86400:
            return "partial download"
        if path.suffix.lower() in VIDEO_EXTS and st.st_size == 0:
            return "zero-byte video"
        if ".tmp." in name and age > 3600 and any(
                token in name for token in ("state.json", "queue.json", "encoding-progress.json")):
            return "stale state temp"
        return None

    def _remnant_work(self) -> dict:
        files = self._list_files()
        findings: list[dict] = []
        by_class: dict[str, int] = {}
        now = time.time()
        for i, path in enumerate(files):
            if i % 500 == 0:
                self._set_progress("remnant-sweep", i, len(files), path.name)
            cls = self.remnant_class(path, now)
            if cls is None:
                continue
            by_class[cls] = by_class.get(cls, 0) + 1
            if len(findings) < MAX_FINDINGS:
                try:
                    st = path.stat()
                    size, mtime = st.st_size, st.st_mtime
                except Exception:
                    size, mtime = 0, 0.0
                findings.append({
                    "id": finding_id("remnant-sweep", str(path)),
                    "title": f"Remnant ({cls}): {path.name}",
                    "detail": (f"{cls} at {path}. Delete re-checks the class and "
                               "that the file has not changed since this sweep."),
                    "fix": "remnant-delete",
                    "path": str(path),
                    "size": size, "mtime": mtime,
                })
        self._set_progress("remnant-sweep", len(files), len(files))
        total = sum(by_class.values())
        return {
            "status": "done", "ran_at": time.strftime("%Y-%m-%d %H:%M"),
            "files_seen": len(files), "remnants": total, "by_class": by_class,
            "findings": findings,
            "findings_capped": total > len(findings),
            "clean": total == 0,
            "summary": ("No remnants found." if total == 0 else
                        f"{total:,} remnant(s): " +
                        ", ".join(f"{k} {v}" for k, v in sorted(by_class.items())) + "."),
        }

    # -- 6: arr audit (live sweep) ---------------------------------------------
    def _arr_audit_work(self) -> dict:
        buckets: dict[str, int] = {}
        findings: list[dict] = []
        if self.reader is None:
            return {
                "status": "error", "ran_at": time.strftime("%Y-%m-%d %H:%M"),
                "summary": "Arr audit could not run: the state reader is unavailable.",
                "findings": [],
            }
        for pair in self.reader.below_gate_pairs():
            if pair.get("output_missing"):
                bucket = "Pending — re-conversion queued"
            else:
                bucket = "Expected hold"
            buckets[bucket] = buckets.get(bucket, 0) + 1
        pending = self.reader.pending_retag()
        flagged = self.reader.flagged()
        blocked = self.reader.replace_blocked()
        buckets["Pending"] = buckets.get("Pending", 0) + len(pending) + len(flagged)
        if blocked:
            buckets["Repair-ready"] = buckets.get("Repair-ready", 0) + len(blocked)
            for row in blocked:
                if len(findings) >= MAX_FINDINGS:
                    break
                original = str(row.get("original_path") or "")
                findings.append({
                    "id": finding_id("arr-audit", original),
                    "title": f"Replace blocked: {Path(original).name}",
                    "detail": (f"{row.get('error') or 'The original could not be replaced; it was kept.'} "
                               "The Arr Audit panel carries the repair actions."),
                    "fix": "panel",
                    "path": original,
                })
        health_note = ""
        if self.arr is not None:
            try:
                health = self.arr.health()
                reachable = [k for k, v in health.items() if v.get("ok")]
                health_note = (f" *arr reachable: {', '.join(reachable)}."
                               if reachable else
                               " Sonarr/Radarr unreachable — state-derived rows only.")
            except Exception:
                health_note = " *arr health check failed — state-derived rows only."
        total = sum(buckets.values())
        # Arr audit has no countable walk: the bar shows it named
        # and indeterminate while it runs, then completes (Patch 9).
        self._set_progress("arr-audit", 1, 1)
        return {
            "status": "done", "ran_at": time.strftime("%Y-%m-%d %H:%M"),
            "buckets": buckets, "items": total,
            "findings": findings,
            "clean": not blocked,
            "summary": (f"{total:,} item(s) bucketed: " +
                        ", ".join(f"{k} {v}" for k, v in sorted(buckets.items())) +
                        "." + health_note),
        }

    # -- 7: A/V sync spot-check --------------------------------------------------
    @staticmethod
    def av_sync_verdict(info: dict) -> dict:
        """Measured drift for one probed file."""
        video_dur = info.get("video_duration") or info.get("format_duration")
        audio_durs = [a["duration"] for a in info.get("audio") or [] if a.get("duration")]
        duration_delta = None
        if video_dur and audio_durs:
            duration_delta = abs(video_dur - max(audio_durs))
        start_delta = None
        if info.get("video_start") is not None:
            starts = [a["start"] for a in info.get("audio") or [] if a.get("start") is not None]
            if starts:
                start_delta = max(abs(s - info["video_start"]) for s in starts)
        flagged = bool(
            (duration_delta is not None and duration_delta > AV_SYNC_DURATION_FLAG_SECONDS)
            or (start_delta is not None and start_delta > AV_SYNC_START_FLAG_SECONDS))
        return {"duration_delta": duration_delta, "start_delta": start_delta,
                "flagged": flagged}

    # -- 8: files Convertarr didn't make (foreign review) -------------------
    def _foreign_review_work(self) -> dict:
        """Opt-in review (Dec 2026): list every video file
        Convertarr did not itself produce. Review-only — this
        check queues nothing; findings carry the re-queue fix
        for the user's per-file or bulk click (First-Run Setup /
        Needs Attention). Runs standalone from the First-Run
        step and as part of Run All Setup Checks."""
        trusted = self._trusted_paths()
        files = self._video_files()
        findings: list[dict] = []
        foreign = 0
        made = 0
        for i, path in enumerate(files):
            if i % 2000 == 0:
                self._set_progress("foreign-review", i, len(files), path.name)
            if str(path).replace("\\", "/").lower() in trusted:
                made += 1
                continue
            foreign += 1
            if len(findings) < MAX_FINDINGS:
                findings.append({
                    "id": finding_id("foreign-review", str(path)),
                    "title": f"Not Convertarr-made: {path.name}",
                    "detail": ("Convertarr didn't make this file, so its "
                               "source can't be verified. Queue it to "
                               "replace it with a Convertarr-made file, "
                               "or leave it — nothing queues without "
                               "your click."),
                    "fix": "requeue",
                    "path": str(path),
                })
        self._set_progress("foreign-review", len(files), len(files))
        return {
            "status": "done", "ran_at": time.strftime("%Y-%m-%d %H:%M"),
            "files_seen": len(files), "convertarr_made": made,
            "foreign_count": foreign,
            "findings": findings,
            "findings_capped": foreign > len(findings),
            "clean": foreign == 0,
            "summary": (f"{foreign:,} file(s) Convertarr didn't make "
                        f"({made:,} Convertarr-made). Review-only: "
                        "nothing queues without your click."
                        if foreign else
                        "Every video file is Convertarr-made."),
        }

    def _av_sync_work(self) -> dict:
        files = [p for p in self._video_files() if p.suffix.lower() == ".mp4"]
        # Spot-check: newest placements first when the reader can
        # name them; otherwise a stride sample across the library.
        sampled: list[Path] = []
        if self.reader is not None:
            try:
                placed = []
                for p in self.reader.placements():
                    out = str(p.get("OutputPath") or p.get("output_path") or "")
                    if out:
                        placed.append(Path(out))
                sampled = [p for p in placed if p.suffix.lower() == ".mp4"][:AV_SYNC_SAMPLE_CAP]
            except Exception:
                sampled = []
        if not sampled:
            if len(files) <= AV_SYNC_SAMPLE_CAP:
                sampled = files
            else:
                stride = len(files) / AV_SYNC_SAMPLE_CAP
                sampled = [files[int(i * stride)] for i in range(AV_SYNC_SAMPLE_CAP)]
        findings: list[dict] = []
        probed = 0
        unreadable = 0
        max_delta = 0.0
        for path, probe in self._probe_many(sampled, "av-sync"):
            if probe is None:
                unreadable += 1
                continue
            probed += 1
            verdict = self.av_sync_verdict(summarize_streams(probe))
            delta = verdict["duration_delta"] or 0.0
            max_delta = max(max_delta, delta)
            if verdict["flagged"] and len(findings) < MAX_FINDINGS:
                parts = []
                if verdict["duration_delta"] is not None:
                    parts.append(f"audio/video duration differs by {verdict['duration_delta']:.2f}s")
                if verdict["start_delta"] is not None:
                    parts.append(f"stream start offset {verdict['start_delta']:.2f}s")
                findings.append({
                    "id": finding_id("av-sync", str(path)),
                    "title": f"A/V sync drift: {path.name}",
                    "detail": ("Measured: " + "; ".join(parts) +
                               ". Report-only while the A/V sync verdict is open — "
                               "re-convert or mark-as-is stays your call."),
                    "fix": "ignore",
                    "path": str(path),
                })
        self._set_progress("av-sync", len(sampled), len(sampled))
        return {
            "status": "done", "ran_at": time.strftime("%Y-%m-%d %H:%M"),
            "sampled": len(sampled), "probed": probed, "unreadable": unreadable,
            "flagged": len(findings), "max_duration_delta": round(max_delta, 3),
            "findings": findings,
            "clean": not findings,
            "summary": (f"{probed:,} file(s) spot-checked: {len(findings):,} flagged "
                        f"(largest duration drift {max_delta:.2f}s)."),
        }
