"""Needs-Attention actions.

Contracts (must match the PowerShell side exactly):
- Y/A: append {Path, DecidedAt, Via:"Y"|"A"} to retag-decisions.json
  (re-read before append, tmp+move, dedupe Path+DecidedAt) and remove the
  pending entry. The encoder merges decisions at batch start and honors
  them for untagged audio only; decided outputs are re-tagged by v9.0.11.
- N: move the pending entry to declined-retag.json; the encoder flags it
  on the next scan.
- Q: leave pending; GUI remembers the skip for this session only.
- Below-gate Accept (Process Anyway): verify .mp4 with ffprobe (video+audio),
  delete original ONLY after verification, unmonitor via API, rescan.
  state.json is never edited here (encoder is its sole writer).
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from .arr_client import ArrClient
from .config_store import ConfigStore
from .state_reader import StateReader, _read_json_list


def _now_iso() -> str:
    # .NET "o" style enough for string-order comparisons in the encoder.
    return datetime.now(timezone.utc).astimezone().isoformat()


def _write_json_list(path: Path, entries: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(entries, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Actions:
    def __init__(self, config: ConfigStore, reader: StateReader, arr: ArrClient, app_state):
        self.config = config
        self.reader = reader
        self.arr = arr
        self.app_state = app_state
        self._lock = threading.RLock()
        # App actions get their own visible log (shown on the Logs
        # page): the encoder log only records encoder work, so a GUI
        # close used to leave no trace a user could read.
        self.action_log_path = Path(config.install_dir) / "v10" / "app-actions.log"

    # -- app action log ------------------------------------------------------
    def log_action(self, message: str) -> None:
        try:
            self.action_log_path.parent.mkdir(parents=True, exist_ok=True)
            line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [APP] {message}\n"
            with self.action_log_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception:
            pass  # logging must never break an action

    def action_log_lines(self, count: int = 100) -> list[str]:
        try:
            if self.action_log_path.exists():
                return self.action_log_path.read_text(
                    encoding="utf-8", errors="replace").splitlines()[-count:]
        except Exception:
            pass
        return []

    # -- close records ---------------------------------------------------------
    def closed_records(self) -> dict:
        return dict(self.app_state.get("closed_placements") or {})

    def _record_close(self, pair: dict, reclaimed_mb: float) -> None:
        records = self.closed_records()
        records[pair["original_path"]] = {
            "closed_at": _now_iso(),
            "output_path": pair.get("output_path") or "",
            "reclaimed_bytes": int(round((reclaimed_mb or 0) * 1024 * 1024)),
            "reclaimed_mb": reclaimed_mb or 0,
        }
        self.app_state.set("closed_placements", records)

    # -- re-tag decisions --------------------------------------------------
    def _append_decision(self, path: str, via: str, size_bytes: int | None = None) -> None:
        decisions_file = self.config.path_for("RetagDecisionsFile")
        decided_at = _now_iso()
        current = _read_json_list(decisions_file)
        key = f"{path}|{decided_at}"
        if any(f"{d.get('Path')}|{d.get('DecidedAt')}" == key for d in current):
            return
        entry = {"Path": path, "DecidedAt": decided_at, "Via": via}
        # Overnight-replacement audit: the decision carries the
        # byte size the user judged. The encoder honors it only for
        # a file of exactly that size — a newer download that
        # replaced the file before the merge is judged fresh,
        # never converted on a stale call.
        if size_bytes is not None:
            entry["SizeBytes"] = int(size_bytes)
        current.append(entry)
        _write_json_list(decisions_file, current)

    def _entry_size(self, entry: dict) -> int | None:
        from .state_reader import _recorded_size
        return _recorded_size(entry.get("Key"))

    def _raw_pending_entry(self, path: str) -> dict | None:
        for e in _read_json_list(self.config.path_for("PendingReTagFile")):
            if str(e.get("Path")) == path:
                return e
        return None

    def _stale_pending_result(self, path: str) -> dict | None:
        """Safe no-op result when the clicked row's file was
        replaced or vanished since it was listed; None when the
        row is still live."""
        raw = self._raw_pending_entry(path)
        if raw is None:
            return None
        state = self.reader.entry_disk_state(path, raw.get("Key"))
        if state == "live":
            return None
        self._remove_pending({path})
        self.log_action(
            f"Language decision ignored ({state}): {path} — "
            "no decision recorded; the current file is judged fresh.")
        return {"ok": True,
                "message": ("That file was replaced by a newer download since it was "
                            "listed — no decision recorded. The new file will be "
                            "judged fresh on the next scan."
                            if state == "replaced" else
                            "That file is gone — no decision recorded. "
                            "Nothing needs your call for it.")}

    def _remove_pending(self, paths: set[str]) -> None:
        pending_file = self.config.path_for("PendingReTagFile")
        current = _read_json_list(pending_file)
        kept = [e for e in current if str(e.get("Path")) not in paths]
        if len(kept) != len(current):
            _write_json_list(pending_file, kept)

    def retag_decide(self, path: str, answer: str) -> dict:
        answer = answer.upper()
        with self._lock:
            pending = self.reader.pending_retag()
            entry = next((e for e in pending if str(e.get("Path")) == path), None)
            if entry is None:
                stale = self._stale_pending_result(path)
                if stale is not None:
                    return stale
                return {"ok": False, "message": "That file is no longer pending (already decided or gone)."}
            if answer == "Y":
                self._append_decision(path, "Y", self._entry_size(entry))
                self._remove_pending({path})
                self.log_action(f"Language decision Y (tag as English + convert): {path}")
                return {"ok": True, "message": "Decision recorded (Y). The encoder converts it as English on the next scan; no re-prompt."}
            if answer == "A":
                # A = yes to this file and every remaining file in the current pending batch.
                # pending_retag() already excludes replaced/gone
                # entries, so A never stamps a decision onto a
                # file the user did not see listed.
                for e in pending:
                    self._append_decision(str(e.get("Path")), "A", self._entry_size(e))
                self._remove_pending({str(e.get("Path")) for e in pending})
                self.log_action(f"Language decision A (tag all as English) for {len(pending)} file(s), starting at: {path}")
                return {"ok": True, "message": f"Decision recorded (A) for {len(pending)} file(s) in this batch."}
            if answer == "N":
                declined_file = self.config.path_for("DeclinedReTagFile")
                declined = _read_json_list(declined_file)
                if not any(str(d.get("Key")) == str(entry.get("Key")) for d in declined):
                    declined.append({"Path": entry.get("Path"), "Key": entry.get("Key"),
                                     "DeclinedAt": _now_iso()})
                    _write_json_list(declined_file, declined)
                self._remove_pending({path})
                self.log_action(f"Language decision N (skip & ignore this file): {path}")
                return {"ok": True, "message": "Declined (N). The encoder flags it on the next scan; re-search for an English release."}
            if answer == "Q":
                skips = dict(self.app_state.get("retag_q_skips") or {})
                skips[path] = _now_iso()
                self.app_state.set("retag_q_skips", skips)
                self.log_action(f"Language decision Q (ignore until next scan): {path}")
                return {"ok": True, "message": "Skipped for now (Q). It stays pending and will be asked again."}
            return {"ok": False, "message": "Unknown answer."}

    def retag_decide_all(self) -> dict:
        """Bulk A: record an English decision for every pending language row."""
        with self._lock:
            pending = self.reader.pending_retag()
            if not pending:
                return {"ok": False, "message": "No files are waiting for a language decision."}
            for e in pending:
                self._append_decision(str(e.get("Path")), "A", self._entry_size(e))
            self._remove_pending({str(e.get("Path")) for e in pending})
            self.log_action(f"Bulk language decision: tagged all {len(pending)} pending file(s) as English.")
            return {"ok": True,
                    "message": f"Decision recorded (A) for {len(pending)} file(s). "
                               "The encoder converts them as English on the next scan."}

    # -- flagged -----------------------------------------------------------
    def flagged_convert_anyway(self, path: str) -> dict:
        """Write an ignore-list 'convert' entry (Convert Anyway & Ignore on Future Scans)."""
        with self._lock:
            # Overnight-replacement audit: if the flagged file
            # was replaced by a newer download, the flag is
            # already resolving itself — recording a path-wide
            # Convert Anyway would silently apply to future
            # files at this path. Safe no-op instead.
            for f in (self.reader.state().get("Flagged") or []):
                if str(f.get("Path") or "").lower() == path.lower():
                    if self.reader.entry_disk_state(path, f.get("Key")) != "live":
                        self.log_action(
                            f"Convert Anyway ignored (flagged file replaced/gone): {path}")
                        return {"ok": True,
                                "message": "That flagged file was replaced by a newer "
                                           "download — nothing recorded. The new file "
                                           "will be judged fresh on the next scan."}
                    break
            ignore_file = self.config.path_for("IgnoreListFile")
            entries = _read_json_list(ignore_file)
            if any(str(e.get("Path", "")).lower() == path.lower() for e in entries):
                return {"ok": True, "message": "Already on the ignore list as Convert Anyway."}
            entries.append({"Path": path, "Mode": "convert"})
            _write_json_list(ignore_file, entries)
            self.log_action(f"Flagged file set to Convert Anyway: {path}")
            return {"ok": True, "message": "Convert Anyway recorded. The encoder converts it keeping all audio and stops flagging it."}

    # -- stall-flagged (Patch 12) -------------------------------------------
    def stall_retry(self, path: str) -> dict:
        """Retry encode for a suspect-corrupt stall flag.

        Rides the requeue funnel: the encoder clears the flag,
        retry counts, and processed record, then offers the
        file to the live queue. The watchdog still guards the
        retry — a third hang flags it again.
        """
        with self._lock:
            p = Path(path)
            if not p.exists():
                return {"ok": False, "message": f"{p.name} is gone — nothing to retry."}
            if not self._under_watch_folder(p):
                return {"ok": False, "message": "Refused: the file is outside the watch folders."}
            requests_path = self.config.path_for("StateFile").parent / "requeue-requests.json"
            try:
                existing = json.loads(requests_path.read_text(encoding="utf-8")) \
                    if requests_path.exists() else []
                if not isinstance(existing, list):
                    existing = []
            except Exception:
                existing = []
            if any(str(r.get("Path") or "").lower() == str(p).lower()
                   for r in existing if isinstance(r, dict)):
                return {"ok": True, "message": f"{p.name} is already queued to retry."}
            existing.append({
                "Path": str(p),
                "RequestedAt": _now_iso(),
                "Reason": "Retry encode after stall (admin)",
            })
            tmp = requests_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(existing, indent=2), encoding="utf-8")
            tmp.replace(requests_path)
            self.log_action(f"Stall retry requested: {p}")
            self.reader.invalidate()
            return {"ok": True,
                    "message": f"Retry queued for {p.name}. The encoder clears the "
                               "stall flag and encodes it fresh on the next scan."}

    def stall_ignore(self, path: str) -> dict:
        """Skip & Ignore a stall flag: ignore-list Mode leave.

        The encoder's ignore sweep unflags the file and records
        it processed, so it leaves Needs Attention and is never
        touched again. The original stays exactly as it is.
        """
        with self._lock:
            p = Path(path)
            ignore_file = self.config.path_for("IgnoreListFile")
            entries = _read_json_list(ignore_file)
            for e in entries:
                if str(e.get("Path", "")).lower() == path.lower():
                    e["Mode"] = "leave"
                    _write_json_list(ignore_file, entries)
                    self.log_action(f"Stall flag skipped & ignored: {path}")
                    self.reader.invalidate()
                    return {"ok": True,
                            "message": f"{p.name} will be left alone. The stall flag "
                                       "clears on the next encoder scan."}
            entries.append({"Path": path, "Mode": "leave"})
            _write_json_list(ignore_file, entries)
            self.log_action(f"Stall flag skipped & ignored: {path}")
            self.reader.invalidate()
            return {"ok": True,
                    "message": f"{p.name} will be left alone. The stall flag "
                               "clears on the next encoder scan."}

    # -- below-gate close ----------------------------------------------------
    def verify_mp4(self, path: str) -> tuple[bool, str]:
        p = Path(path)
        if not p.exists():
            return False, "converted .mp4 missing"
        if p.stat().st_size <= 0:
            return False, "converted .mp4 is empty"
        ffprobe = str(self.config.settings().get("FFprobe") or "ffprobe")
        try:
            proc = subprocess.run(
                [ffprobe, "-v", "error", "-show_streams", "-of", "json", "--", str(p)],
                capture_output=True, text=True, timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdin=subprocess.DEVNULL,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return False, f"ffprobe failed (exit {proc.returncode})"
            probe = json.loads(proc.stdout)
            kinds = {s.get("codec_type") for s in probe.get("streams") or []}
            if "video" not in kinds:
                return False, "ffprobe: no video stream"
            if "audio" not in kinds:
                return False, "ffprobe: no audio stream"
            return True, ""
        except FileNotFoundError:
            return False, "ffprobe not found (check Config → Tool paths)"
        except Exception as exc:  # noqa: BLE001
            return False, f"ffprobe error: {exc}"

    def below_gate_preview(self) -> dict:
        # Output-missing pairs are re-converting, not closable
        # (Patch 5): the preview counts only actionable pairs.
        # Patch 6: the preview also surfaces the Emby in-use gate
        # — pairs being watched (or uncheckable) would skip.
        pairs = [p for p in self.reader.below_gate_pairs()
                 if not p.get("output_missing") and not p.get("original_replaced")]
        closable = []
        emby_skipped = []
        for p in pairs:
            status, reason = self.arr.emby_check(p)
            annotated = {**p, "emby_status": status, "emby_reason": reason}
            if status == "clear":
                closable.append(annotated)
            else:
                emby_skipped.append(annotated)
        total = sum(p["original_mb"] or 0 for p in closable)
        return {"pairs": closable, "count": len(closable),
                "reclaimable_mb": round(total, 1), "emby_skipped": emby_skipped}

    def _close_one(self, pair: dict, dry_run: bool = False) -> dict:
        """The ONE close implementation (single, bulk, and selected
        fixes all funnel here): verify the .mp4, delete the original,
        unmonitor, record the close so the row clears everywhere at
        once. Returns a per-file result dict."""
        result = {"original_path": pair["original_path"], "output_path": pair["output_path"],
                  "deleted": False, "unmonitored": False, "note": "",
                  "rescan_series": None, "rescan_movie": None}
        if not Path(pair["original_path"]).exists():
            result["already_closed"] = True
            result["note"] = "Already closed — the original is gone; the converted file stands."
            return result
        # Overnight-replacement audit — identity gate before any
        # delete: the file at the original path must still be
        # the file this placement recorded (byte size from its
        # OriginalKey). Sonarr/Radarr may have upgraded it to a
        # better release overnight; deleting that new download
        # and unmonitoring would destroy the very file that
        # resolves the hold. A size mismatch skips the close —
        # the encoder re-converts the new file on its next scan
        # and the hold settles itself. The converted output is
        # identity-checked the same way.
        recorded_original = pair.get("original_recorded_size")
        if recorded_original is not None:
            try:
                current_size = Path(pair["original_path"]).stat().st_size
            except Exception:
                current_size = None
            if current_size is not None and current_size != recorded_original:
                result["original_replaced"] = True
                result["note"] = ("Skipped — the original was replaced by a newer "
                                  "download since this hold was recorded. Nothing "
                                  "deleted; the encoder re-converts the new file "
                                  "on its next scan.")
                if not dry_run:
                    self.log_action(
                        f"Close skipped (original replaced by a newer download): "
                        f"{pair['original_path']} — nothing deleted.")
                return result
        recorded_output = pair.get("output_recorded_size")
        if recorded_output is not None and pair["output_path"]:
            try:
                out_size = Path(pair["output_path"]).stat().st_size
            except Exception:
                out_size = None
            if out_size is not None and out_size != recorded_output:
                result["note"] = ("Skipped — the converted file changed since it "
                                  "was placed. Original kept; the encoder will "
                                  "re-verify it on its next scan.")
                if not dry_run:
                    self.log_action(
                        f"Close skipped (converted file changed): "
                        f"{pair['output_path']} — original kept.")
                return result
        ok, reason = self.verify_mp4(pair["output_path"])
        if not ok:
            result["note"] = f"Skipped — {reason}. Original kept."
            return result
        # Patch 6 Emby gate: the same item-matched in-use check
        # as the encoder's replace pass, before any delete. In
        # use (or Emby unreachable) skips this file with a named
        # reason; the original is always kept on a skip.
        emby_status, emby_reason = self.arr.emby_check(pair)
        result["emby_status"] = emby_status
        result["emby_reason"] = emby_reason
        if emby_status != "clear":
            if dry_run:
                result["note"] = f"Dry run: would skip — {emby_reason}."
            else:
                result["note"] = f"Skipped — {emby_reason}."
                self.log_action(
                    f"Close skipped ({emby_reason}): {pair['original_path']} "
                    "— original kept.")
            return result
        if dry_run:
            result["note"] = "Dry run: .mp4 verifies; original would be deleted and the title unmonitored."
            return result
        try:
            os.remove(pair["original_path"])
            result["deleted"] = True
            result["reclaimed_mb"] = pair["original_mb"] or 0
        except Exception as exc:  # noqa: BLE001
            result["note"] = f"Delete failed: {exc}"
            return result
        # Patch 8: a below-gate .mp4 original's verified output
        # was placed beside it as .convertarr.mp4 (the original
        # is never overwritten before the user's click). Now that
        # he clicked and the original is deleted, the converted
        # file takes the original's name so Sonarr/Radarr adopt
        # it at the tracked path.
        if pair["output_path"].lower().endswith(".convertarr.mp4"):
            try:
                os.replace(pair["output_path"], pair["original_path"])
                pair = {**pair, "output_path": pair["original_path"]}
                result["output_path"] = pair["original_path"]
                result["renamed"] = True
            except Exception as exc:  # noqa: BLE001
                result["note"] = (f"Original deleted; renaming the converted "
                                  f"file into place failed ({exc}) — rename "
                                  f"{pair['output_path']} by hand.")
        self._record_close(pair, result["reclaimed_mb"])
        # Unmonitor (delete stands even if the API call fails).
        try:
            episode_ids = [int(i) for i in pair["episode_ids"] if i]
            if episode_ids and self.arr.configured("Sonarr"):
                self.arr.unmonitor_episodes(episode_ids)
                result["unmonitored"] = True
                if pair["series_id"]:
                    result["rescan_series"] = int(pair["series_id"])
            elif pair["movie_id"] and self.arr.configured("Radarr"):
                self.arr.unmonitor_movie(int(pair["movie_id"]))
                result["unmonitored"] = True
                result["rescan_movie"] = int(pair["movie_id"])
            else:
                result["note"] = "Original deleted; no *arr ID on the placement — unmonitor by hand."
        except Exception as exc:  # noqa: BLE001
            result["note"] = f"Original deleted; unmonitor failed ({exc}) — flip the flag by hand."
        self.log_action(
            f"Closed placement: deleted original {pair['original_path']} "
            f"({result['reclaimed_mb']:,.1f} MB reclaimed); "
            f"unmonitored={'yes' if result['unmonitored'] else 'no'}; "
            f"converted file kept: {pair['output_path']}")
        return result

    def _already_closed_count(self) -> int:
        closed = self.closed_records()
        n = 0
        for p in self.reader.placements():
            if str(p.get("UnmonitorStatus")) in ("BelowGate", "ManualCleanup") \
                    and self.reader._closed_before(
                        closed, str(p.get("OriginalPath") or ""),
                        str(p.get("PlacedAt") or "")):
                n += 1
        return n

    def below_gate_close(self, original_path: str | None = None, dry_run: bool = False) -> dict:
        """Accept best-available for one pair (or all when original_path is None)."""
        with self._lock:
            all_pairs = self.reader.below_gate_pairs()
            # Output-missing pairs re-convert on their own; they
            # are never close targets (Patch 5).
            pairs = [p for p in all_pairs
                     if not p.get("output_missing") and not p.get("original_replaced")]
            if original_path:
                pairs = [p for p in pairs if p["original_path"] == original_path]
                if not pairs:
                    replaced = next((p for p in all_pairs
                                     if p["original_path"] == original_path
                                     and p.get("original_replaced")), None)
                    if replaced is not None:
                        return {"ok": True,
                                "message": "The original was replaced by a newer download — "
                                           "re-conversion queued. Nothing to close; the "
                                           "encoder re-converts the new file on the next scan."}
                    missing = next((p for p in all_pairs
                                    if p["original_path"] == original_path
                                    and p.get("output_missing")), None)
                    if missing is not None:
                        return {"ok": True,
                                "message": "Converted file missing — re-conversion queued. "
                                           "Nothing to close; the encoder re-converts it on the next scan."}
                    if original_path in self.closed_records() or not Path(original_path).exists():
                        return {"ok": True,
                                "message": "Already closed — that original was already deleted and the title unmonitored. Nothing left to do."}
                    return {"ok": False, "message": "That pair is no longer a below-gate hold with an original on disk."}
            results = []
            rescan_series: set[int] = set()
            rescan_movies: set[int] = set()
            for pair in pairs:
                result = self._close_one(pair, dry_run=dry_run)
                if result.get("rescan_series"):
                    rescan_series.add(result["rescan_series"])
                if result.get("rescan_movie"):
                    rescan_movies.add(result["rescan_movie"])
                results.append(result)
            rescans = []
            if not dry_run:
                for sid in sorted(rescan_series):
                    try:
                        self.arr.rescan_series(sid)
                        rescans.append(f"RescanSeries {sid}: triggered")
                    except Exception as exc:  # noqa: BLE001
                        rescans.append(f"RescanSeries {sid}: FAILED ({exc})")
                for mid in sorted(rescan_movies):
                    try:
                        self.arr.rescan_movie(mid)
                        rescans.append(f"RescanMovie {mid}: triggered")
                    except Exception as exc:  # noqa: BLE001
                        rescans.append(f"RescanMovie {mid}: FAILED ({exc})")
                # Fresh truth on the very next render: drop the stat/
                # derived caches that still believe the originals exist.
                self.reader.invalidate([r["original_path"] for r in results])
            deleted = sum(1 for r in results if r["deleted"])
            unmonitored = sum(1 for r in results if r["unmonitored"])
            already = sum(1 for r in results if r.get("already_closed"))
            skipped = len(results) - deleted - already
            reclaimed = round(sum(r.get("reclaimed_mb") or 0 for r in results), 1)
            verb = "Would close" if dry_run else "Closed"
            message = (f"{verb}: {deleted} deleted ({reclaimed:,.1f} MB), {unmonitored} unmonitored, "
                       f"{skipped} skipped/failed.")
            if already:
                message += f" {already} already closed."
            # Named per-file skip reasons in the banner (Patch 6:
            # Emby in-use / check-failed skips say so by name).
            skip_notes = [
                f"{Path(r['original_path']).name}: {r['note']}"
                for r in results
                if not r["deleted"] and not r.get("already_closed") and r.get("note")]
            if skip_notes:
                message += " " + " ".join(skip_notes)
            if not results and not dry_run:
                prior = self._already_closed_count()
                if prior:
                    message = (f"Already closed: all {prior} below-gate placement(s) were "
                               "closed earlier — originals deleted, titles unmonitored. "
                               "Nothing left to close.")
            if not dry_run and (deleted or already):
                self.log_action(f"Below-gate close summary: {message}")
            return {
                "ok": True,
                "message": message,
                "results": results, "rescans": rescans,
            }

    def below_gate_ignore(self, original_path: str, until_next_scan: bool = False) -> dict:
        key = "belowgate_session_skips" if until_next_scan else "belowgate_ignored"
        store = dict(self.app_state.get(key) or {})
        store[original_path] = _now_iso()
        self.app_state.set(key, store)
        self.log_action(f"{'Ignore until next scan' if until_next_scan else 'Skip & Ignore'}: {original_path}")
        if until_next_scan:
            return {"ok": True, "message": "Hidden until the next scan. The pair stays monitored."}
        return {"ok": True, "message": "Skip & Ignore recorded for this placement. Convertarr stops asking about it here; the pair stays monitored in Sonarr/Radarr."}

    # -- compliance findings ---------------------------------------------------
    def compliance_ignore(self, finding_id: str) -> dict:
        ignored = dict(self.app_state.get("compliance_ignored") or {})
        ignored[finding_id] = _now_iso()
        self.app_state.set("compliance_ignored", ignored)
        self.log_action(f"Compliance finding ignored: {finding_id}")
        return {"ok": True, "message": "Finding ignored. It stays recorded on the Compliance section until the next run."}

    def _find_compliance_finding(self, finding_id: str) -> dict | None:
        for result in (self.app_state.get("compliance_results") or {}).values():
            if not isinstance(result, dict):
                continue
            for f in result.get("findings") or []:
                if isinstance(f, dict) and f.get("id") == finding_id:
                    return f
        return None

    def _under_watch_folder(self, path: Path) -> bool:
        settings = self.config.settings()
        target = str(path).lower()
        for folder in settings.get("WatchFolders") or []:
            root = str(folder).rstrip("\\/").lower()
            if target.startswith(root + "\\") or target.startswith(root + "/"):
                return True
        return False

    def compliance_fix(self, finding_id: str) -> dict:
        """Apply one finding's primary fix (Patch 7). Per-file,
        re-validated at action time; anything unrecognized falls
        back to ignore so a stale row can never delete on a guess."""
        finding = self._find_compliance_finding(finding_id)
        if finding is None:
            return {"ok": False, "message": "That finding is no longer on record — re-run the check."}
        fix = str(finding.get("fix") or "ignore")
        path_text = str(finding.get("path") or "")
        path = Path(path_text) if path_text else None
        if fix == "requeue" and path is not None:
            return self._compliance_requeue(path, finding)
        if fix == "subtitle-standardize" and path is not None:
            return self._compliance_standardize_subtitle(path, finding)
        if fix == "remnant-delete" and path is not None:
            return self._compliance_delete_remnant(path, finding)
        if fix == "panel":
            return {"ok": True, "message": "Open the Arr Audit panel — the repair actions live there."}
        return self.compliance_ignore(finding_id)

    def _compliance_requeue(self, path: Path, finding: dict) -> dict:
        if not path.exists():
            return {"ok": False, "message": f"{path.name} is gone — nothing to re-queue."}
        if not self._under_watch_folder(path):
            return {"ok": False, "message": "Refused: the file is outside the watch folders."}
        requests_path = self.config.path_for("StateFile").parent / "requeue-requests.json"
        try:
            existing = json.loads(requests_path.read_text(encoding="utf-8")) \
                if requests_path.exists() else []
            if not isinstance(existing, list):
                existing = []
        except Exception:
            existing = []
        if any(str(r.get("Path") or "").lower() == str(path).lower()
               for r in existing if isinstance(r, dict)):
            return {"ok": True, "message": f"{path.name} is already queued for re-conversion."}
        existing.append({
            "Path": str(path),
            "RequestedAt": _now_iso(),
            "Reason": f"compliance: {finding.get('title') or 're-queue'}",
        })
        tmp = requests_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        tmp.replace(requests_path)
        self.log_action(f"Compliance re-queue requested: {path}")
        self.reader.invalidate()
        return {"ok": True, "message": f"{path.name} queued for re-conversion. The encoder picks it up on its next scan."}

    def _compliance_standardize_subtitle(self, path: Path, finding: dict) -> dict:
        if not path.exists():
            return {"ok": False, "message": f"{path.name} is gone — nothing to standardize."}
        if path.suffix.lower() == ".srt" or path.suffix.lower() not in (
                ".ass", ".ssa", ".sub", ".vtt", ".smi", ".sbv", ".ttml", ".dfxp"):
            return {"ok": False, "message": "Refused: not a standardizable subtitle file."}
        if not self._under_watch_folder(path):
            return {"ok": False, "message": "Refused: the file is outside the watch folders."}
        settings = self.config.settings()
        ffmpeg = str(settings.get("FFmpeg") or "ffmpeg")
        target = path.with_suffix(".srt")
        if target.exists():
            return {"ok": False, "message": f"{target.name} already exists — left both files alone."}
        # The temp name must end in .srt (and -f srt is explicit):
        # ffmpeg refuses to guess a muxer for ".srt.converting.tmp".
        tmp = path.with_name(path.name + ".converting.srt")
        try:
            proc = subprocess.run(
                [ffmpeg, "-v", "error", "-y", "-i", str(path),
                 "-f", "srt", str(tmp)],
                capture_output=True, timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdin=subprocess.DEVNULL)
            if proc.returncode != 0 or not tmp.exists():
                raise RuntimeError("ffmpeg conversion failed")
            text = tmp.read_text(encoding="utf-8", errors="replace")
            if "-->" not in text or len(text.strip()) < 10:
                raise RuntimeError("converted .srt did not verify (no timed cues)")
            tmp.replace(target)
        except Exception as exc:  # noqa: BLE001
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            self.log_action(f"Subtitle standardize FAILED (original kept): {path} — {exc}")
            return {"ok": False, "message": f"Standardize failed; the original was kept. ({exc})"}
        # the user's rule: replace, no backups — the original goes only
        # after the .srt verified above.
        try:
            path.unlink()
        except Exception as exc:  # noqa: BLE001
            self.log_action(f"Subtitle standardized but original delete failed: {path} — {exc}")
            return {"ok": False, "message": f"{target.name} written, but the original could not be deleted: {exc}"}
        self.log_action(f"Subtitle standardized to SRT (original replaced): {path} -> {target}")
        self.reader.invalidate()
        return {"ok": True, "message": f"{path.name} standardized to {target.name}; the original was replaced."}

    def _compliance_delete_remnant(self, path: Path, finding: dict) -> dict:
        from .compliance import ComplianceRunner
        if not path.exists():
            return {"ok": True, "message": f"{path.name} is already gone."}
        if not self._under_watch_folder(path):
            return {"ok": False, "message": "Refused: the file is outside the watch folders."}
        cls = ComplianceRunner.remnant_class(path)
        if cls is None:
            return {"ok": False, "message": "Refused: the file no longer matches an approved remnant class."}
        try:
            st = path.stat()
        except Exception:
            return {"ok": False, "message": "Could not stat the file — left it alone."}
        if finding.get("size") is not None and int(finding["size"]) != st.st_size:
            return {"ok": False, "message": "Refused: the file changed size since the sweep — re-run the sweep."}
        if finding.get("mtime") and abs(float(finding["mtime"]) - st.st_mtime) > 2:
            return {"ok": False, "message": "Refused: the file changed since the sweep — re-run the sweep."}
        # Never touch the file encoding right now or its temp output.
        now_enc = self.reader.now_encoding()
        if now_enc and str(now_enc.get("path") or "").lower() == str(path).lower():
            return {"ok": False, "message": "Refused: that file is encoding right now."}
        try:
            path.unlink()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": f"Delete failed (file kept): {exc}"}
        self.log_action(f"Remnant deleted ({cls}): {path}")
        self.reader.invalidate()
        return {"ok": True, "message": f"Remnant deleted: {path.name} ({cls})."}

    # -- Apply Selected Fixes ----------------------------------------------------
    def selected_fixes(self, selected: list[str]) -> list[dict]:
        """Per-row primary fix for each selected attention row.

        Selected values are "kind:path" (compliance: "compliance:<id>").
        Returns [{kind, path, name, effect, actionable}] — the confirm
        page lists these verbatim before anything executes.
        """
        fixes = []
        pairs = {p["original_path"]: p for p in self.reader.below_gate_pairs()}
        blocked = {r["original_path"]: r for r in self.reader.replace_blocked()}
        for value in selected or []:
            kind, _, path = str(value).partition(":")
            name = Path(path).name if path else value
            if kind == "belowgate":
                pair = pairs.get(path)
                if pair is None:
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": False,
                                  "effect": "Already closed or no longer a hold — nothing to do."})
                elif pair.get("output_missing"):
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": False,
                                  "effect": "Converted file missing — re-conversion queued; nothing to close."})
                elif pair.get("original_replaced"):
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": False,
                                  "effect": "Original replaced by a newer download — re-conversion queued; nothing to close."})
                elif (emby_verdict := self.arr.emby_check(pair))[0] != "clear":
                    # Patch 6: surface the Emby gate on the confirm
                    # page — an in-use (or uncheckable) original
                    # would skip, so it is not an actionable fix.
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": False,
                                  "effect": f"Skipped — {emby_verdict[1]}."})
                else:
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": True,
                                  "effect": ("Accept best-available: verify the converted .mp4, "
                                             "delete the original, unmonitor, and rescan.")})
            elif kind == "retag":
                live = any(str(e.get("Path")) == path for e in self.reader.pending_retag())
                if live:
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": True,
                                  "effect": "Tag as English (Y): record the decision; the encoder converts it on the next scan."})
                else:
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": False,
                                  "effect": "File replaced or already decided — judged fresh; nothing to record."})
            elif kind == "flagged":
                live = any(str(f.get("Path") or "").lower() == path.lower()
                           for f in self.reader.flagged())
                if live:
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": True,
                                  "effect": "Convert Anyway: keep all audio, convert, and stop flagging this file."})
                else:
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": False,
                                  "effect": "Flagged file replaced or already settled — judged fresh; nothing to record."})
            elif kind == "replaceblocked":
                row = blocked.get(path)
                if row is not None and not Path(path).exists():
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": True,
                                  "effect": "Settle: the original is already gone — record the close and clear the row."})
                else:
                    fixes.append({"kind": kind, "path": path, "name": name, "actionable": False,
                                  "effect": "No app-side fix: the encoder retries the replace automatically (locked-file rule). Left as-is."})
            elif kind == "compliance":
                finding = self._find_compliance_finding(path)
                fix_kind = str((finding or {}).get("fix") or "ignore")
                effects = {
                    "requeue": "Re-queue for conversion (the verified chain does the rest).",
                    "subtitle-standardize": "Standardize to SRT: convert, verify, replace the original (no backup).",
                    "remnant-delete": "Delete this remnant (class and file state re-checked at delete time).",
                    "panel": "No bulk fix: the repair actions live on the Arr Audit panel.",
                }
                fixes.append({"kind": kind, "path": path,
                              "name": str((finding or {}).get("title") or path),
                              "actionable": fix_kind != "panel",
                              "effect": effects.get(fix_kind,
                                  "Ignore this compliance finding (it stays on the Compliance section's record).")})
            else:
                fixes.append({"kind": kind, "path": path, "name": name, "actionable": False,
                              "effect": "Unknown row type — skipped."})
        return fixes

    def apply_selected(self, selected: list[str]) -> dict:
        """Execute the primary fix for each selected row (post-confirm)."""
        with self._lock:
            fixes = self.selected_fixes(selected)
            pairs = {p["original_path"]: p for p in self.reader.below_gate_pairs()}
            done = 0
            notes = []
            rescan_series: set[int] = set()
            rescan_movies: set[int] = set()
            for fix in fixes:
                if not fix["actionable"]:
                    notes.append(f"{fix['name']}: {fix['effect']}")
                    continue
                try:
                    if fix["kind"] == "belowgate":
                        result = self._close_one(pairs[fix["path"]])
                        if result.get("rescan_series"):
                            rescan_series.add(result["rescan_series"])
                        if result.get("rescan_movie"):
                            rescan_movies.add(result["rescan_movie"])
                        if result["deleted"] or result.get("already_closed"):
                            done += 1
                        else:
                            notes.append(f"{fix['name']}: {result['note']}")
                    elif fix["kind"] == "retag":
                        r = self.retag_decide(fix["path"], "Y")
                        if r["ok"]:
                            done += 1
                        else:
                            notes.append(f"{fix['name']}: {r['message']}")
                    elif fix["kind"] == "flagged":
                        r = self.flagged_convert_anyway(fix["path"])
                        if r["ok"]:
                            done += 1
                        else:
                            notes.append(f"{fix['name']}: {r['message']}")
                    elif fix["kind"] == "replaceblocked":
                        row = next((x for x in self.reader.replace_blocked()
                                    if x["original_path"] == fix["path"]), None)
                        if row is not None:
                            self._record_close(
                                {"original_path": fix["path"],
                                 "output_path": row.get("output_path") or ""}, 0)
                            self.log_action(f"Settled replace-blocked row (original already gone): {fix['path']}")
                            done += 1
                    elif fix["kind"] == "compliance":
                        r = self.compliance_fix(fix["path"])
                        if r["ok"]:
                            done += 1
                        else:
                            notes.append(f"{fix['name']}: {r['message']}")
                except Exception as exc:  # noqa: BLE001
                    notes.append(f"{fix['name']}: failed ({exc})")
            for sid in sorted(rescan_series):
                try:
                    self.arr.rescan_series(sid)
                except Exception:
                    pass
            for mid in sorted(rescan_movies):
                try:
                    self.arr.rescan_movie(mid)
                except Exception:
                    pass
            self.reader.invalidate()
            message = f"Applied {done} fix(es) to {len(fixes)} selected row(s)."
            if notes:
                message += " " + " ".join(notes)
            self.log_action(f"Apply Selected Fixes: {message}")
            return {"ok": True, "message": message, "fixes": fixes}
