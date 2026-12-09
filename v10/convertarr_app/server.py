"""HTTP server (stdlib http.server). Routes, auth, JSON APIs, static files."""
from __future__ import annotations

import json
import mimetypes
import os
import subprocess
import sys
import threading
import time
import re
import urllib.parse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import templates
from .actions import Actions
from .arr_client import ArrClient
from .auth import REMEMBER_TTL, SESSION_TTL, AppState, Auth
from .compliance import ComplianceRunner
from .config_store import SECRET_NAMES, SETTING_NAMES, ConfigStore
from .ombi import OmbiReceiver
from .resources import static_dir
from .state_reader import StateReader, tail_lines
from .supervisor import EncoderSupervisor

STATIC_DIR = static_dir()
SESSION_COOKIE = "convertarr_session"


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def sweep_stale_encode_temps(temp_dir: Path, cutoff: float,
                             keep_names: set[str] | None = None) -> list[str]:
    """Remove stale encoder temp files (*.encoding.tmp) older than cutoff.

    Item 16 (Dec 2026): every update/run cleans up after itself. A
    temp still being written has a fresh mtime, so anything older than
    this run's start is residue from a dead encode. Only *.encoding.tmp
    files in the encoder temp folder are eligible — config, state,
    logs, and user data are never touched. keep_names protects the
    temp belonging to the file encoding right now.
    """
    removed: list[str] = []
    keep = {str(n).lower() for n in (keep_names or set())}
    try:
        entries = list(Path(temp_dir).iterdir())
    except Exception:
        return removed
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            if not entry.name.lower().endswith(".encoding.tmp"):
                continue
            if entry.name.lower() in keep:
                continue
            if entry.stat().st_mtime >= cutoff:
                continue  # written during this run: in progress, hands off
            entry.unlink()
            removed.append(entry.name)
        except Exception:
            continue
    return removed



class ConvertarrApp:
    def __init__(self, install_dir: Path, supervisor: EncoderSupervisor | None = None):
        self._started_at = time.time()
        self.install_dir = Path(install_dir)
        self.v10_dir = self.install_dir / "v10"
        self.v10_dir.mkdir(parents=True, exist_ok=True)
        self.config = ConfigStore(self.install_dir)
        self.app_state = AppState(self.v10_dir / "app_state.json")
        self.auth = Auth(self.app_state)
        self.reader = StateReader(self.config)
        self.arr = ArrClient(self.config, self.v10_dir / "cache" / "posters")
        self.arr.debug_log_path = self.v10_dir / "poster-debug.log"
        self.actions = Actions(self.config, self.reader, self.arr, self.app_state)
        self.reader.closed_records_provider = self.actions.closed_records
        # Patch 11: compliance probing yields while the encoder
        # has pending work (probing starved the scan Dec 8).
        self.compliance = ComplianceRunner(
            self.config, self.app_state, reader=self.reader, arr=self.arr,
            encoder_busy_fn=self._encoder_busy_for_compliance)
        self.ombi = OmbiReceiver(self.app_state, log_action=self.actions.log_action)
        # Patch 9 one-time reset (Dec 2026): bring
        # First-Run Setup back to the sidebar so the new Dashboard
        # compliance progress bar can be tested against a fresh
        # Run All. Fires once, logged; completion hides it again.
        if not self.app_state.get("setup_reset_patch9"):
            self.app_state.set("setup_completed", False)
            self.app_state.set("setup_reset_patch9", "10.6.0")
            self.actions.log_action(
                "Patch 9: First-Run Setup visibility reset for testing "
                "(setup_completed cleared once; completing setup hides "
                "it from the sidebar again).")
        # Patch 10 one-time reset (Dec 2026): same
        # retest reset so the new progress-bar timer can be
        # watched against a fresh Run All. Fires once, logged.
        if not self.app_state.get("setup_reset_patch10"):
            self.app_state.set("setup_completed", False)
            self.app_state.set("setup_reset_patch10", "10.7.0")
            self.actions.log_action(
                "Patch 10: First-Run Setup visibility reset for testing "
                "(setup_completed cleared once; completing setup hides "
                "it from the sidebar again).")
        # Patch 11 one-time reset (Dec 2026): same retest reset
        # so the probe fix + check explanations can be watched
        # against a fresh Run All. Fires once, logged.
        if not self.app_state.get("setup_reset_patch11"):
            self.app_state.set("setup_completed", False)
            self.app_state.set("setup_reset_patch11", "10.8.0")
            self.actions.log_action(
                "Patch 11: First-Run Setup visibility reset for testing "
                "(setup_completed cleared once; completing setup hides "
                "it from the sidebar again).")
        # Patch 14 one-time reset (Dec 2026):
        # Needs Attention starts fresh on install. Compliance
        # results (findings + census aggregates) and ignored
        # findings clear so the checks regenerate from
        # scratch; the derived holds (below-gate,
        # replace-blocked, import-blocked) are dismissed as
        # of now and re-surface once the encoder's next scan
        # lands a queue snapshot newer than the reset — the
        # files stay exactly as they are, nothing is deleted
        # or unmonitored by the reset. The encoder clears its
        # own records (flagged entries, pending language
        # questions) at its startup. First-Run Setup returns
        # to the sidebar so the user can re-run setup cleanly.
        # Fires once, logged.
        if not self.app_state.get("attention_reset_patch14"):
            dismissed = {"at": _now_iso(), "below_gate": [],
                         "replace_blocked": [], "queue_blocked": []}
            try:
                dismissed["below_gate"] = [
                    p["original_path"] for p in self.reader.below_gate_pairs()]
            except Exception:
                pass
            try:
                dismissed["replace_blocked"] = [
                    r["original_path"] for r in self.reader.replace_blocked()]
            except Exception:
                pass
            try:
                dismissed["queue_blocked"] = [
                    self._queue_blocked_key(b) for b in self.arr.queue_blocked()]
            except Exception:
                pass
            self.app_state.set("attention_reset_dismissed_patch14", dismissed)
            cleared_checks = self.compliance.reset_results()
            self.app_state.set("compliance_ignored", {})
            self.app_state.set("setup_completed", False)
            self.app_state.set("attention_reset_patch14", "10.11.0")
            self.actions.log_action(
                "Patch 14: Needs Attention reset — compliance results "
                f"cleared ({cleared_checks} check(s)), "
                f"{len(dismissed['below_gate'])} below-gate hold(s), "
                f"{len(dismissed['replace_blocked'])} replace hold(s) and "
                f"{len(dismissed['queue_blocked'])} import-blocked item(s) "
                "dismissed until the next encoder scan re-derives them. "
                "No files deleted, nothing unmonitored; placements and "
                "processed history untouched. First-Run Setup is back "
                "in the sidebar.")
        self.supervisor = supervisor or EncoderSupervisor(self.install_dir)
        self.httpd: ThreadingHTTPServer | None = None
        # Patch 6 power actions: tests inject hooks so a restart /
        # shutdown can be proven without exiting the test process.
        self.power_relaunch_hook = None   # callable(cmd, cwd) | None
        self.power_exit_hook = None       # callable() | None
        self._power_lock = threading.Lock()
        self._sweep_stale_temps()

    def _sweep_stale_temps(self) -> None:
        """App-start cleanup: drop *.encoding.tmp residue from dead encodes."""
        try:
            keep: set[str] = set()
            now_enc = self.reader.now_encoding()
            if now_enc and now_enc.get("path"):
                keep.add(f"{Path(str(now_enc['path'])).stem}.encoding.tmp")
            removed = sweep_stale_encode_temps(
                self.config.path_for("LocalTempFolder"), self._started_at, keep)
            if removed:
                self.actions.log_action(
                    f"Startup cleanup: removed {len(removed)} stale encode temp file(s): "
                    + ", ".join(sorted(removed)))
        except Exception:
            pass  # cleanup must never block startup

    # -- appearance --------------------------------------------------------
    def appearance(self) -> dict:
        stored = dict(self.app_state.get("appearance") or {})
        stored.setdefault("font", "System Default")
        stored.setdefault("opendyslexic", False)
        stored.setdefault("port", 6969)
        stored.setdefault("instance_name", "Convertarr")
        return stored

    def _encoder_busy_for_compliance(self) -> bool:
        """Patch 11: True while the encoder has pending work —
        encoding now or files queued. Compliance probing pauses
        while this holds; the encoder's core function wins.
        Gated on the supervisor actually running the encoder, so
        a stale progress file or queue snapshot can never pause
        probing forever."""
        try:
            if not self.supervisor.status().get("running"):
                return False
            if self.reader.now_encoding():
                return True
            return bool(self.reader.up_next())
        except Exception:
            return False

    @staticmethod
    def _queue_blocked_key(entry: dict) -> str:
        return (f"{entry.get('series_id')}|{entry.get('episode_id')}|"
                f"{entry.get('title') or ''}")

    def _attention_reset_dismissed(self) -> dict:
        """Patch 14 reset dismissals still in force.

        The reset dismissed the derived holds that existed at
        install. They re-surface once the encoder lands a
        queue snapshot newer than the reset (its next scan
        re-derives whatever still applies); at that point
        the dismissals expire for good. Items that appear
        after the reset were never dismissed and show
        immediately."""
        dismissed = self.app_state.get("attention_reset_dismissed_patch14")
        if not isinstance(dismissed, dict) or not dismissed.get("at"):
            return {}
        try:
            from datetime import datetime, timezone
            reset_at = datetime.fromisoformat(str(dismissed["at"]))
            if reset_at.tzinfo is None:
                reset_at = reset_at.replace(tzinfo=timezone.utc)
            snap = self.reader.queue_snapshot()
            updated_raw = str((snap or {}).get("UpdatedAt") or "")
            if updated_raw:
                updated = datetime.fromisoformat(updated_raw)
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if updated > reset_at:
                    self.app_state.set(
                        "attention_reset_dismissed_patch14", {})
                    return {}
        except Exception:
            pass
        return dismissed

    def _filtered_replace_blocked(self) -> list[dict]:
        dismissed = set(
            self._attention_reset_dismissed().get("replace_blocked") or [])
        return [r for r in self.reader.replace_blocked()
                if r.get("original_path") not in dismissed]

    def _filtered_queue_blocked(self) -> list[dict]:
        dismissed = set(
            self._attention_reset_dismissed().get("queue_blocked") or [])
        return [b for b in self.arr.queue_blocked()
                if self._queue_blocked_key(b) not in dismissed]

    def _below_actionable(self) -> list[dict]:
        """Below-gate pairs that actually render as Needs
        Attention rows: re-converting pairs excluded (Patch 6)
        and the user's ignored/session-skipped holds excluded — the
        same filter attention_data applies. Patch 11: status()
        counts from this list too, so the header number can
        never again disagree with the rows under it (Dec 8:
        "172 files" over an "All clear" body)."""
        ignored = set((self.app_state.get("belowgate_ignored") or {}).keys())
        session_skips = set((self.app_state.get("belowgate_session_skips") or {}).keys())
        # Patch 14: holds dismissed by the install reset stay
        # hidden until the next encoder scan re-derives them.
        reset_dismissed = set(
            self._attention_reset_dismissed().get("below_gate") or [])
        return [p for p in self.reader.below_gate_pairs()
                if not p.get("output_missing") and not p.get("original_replaced")
                and p["original_path"] not in ignored
                and p["original_path"] not in session_skips
                and p["original_path"] not in reset_dismissed]

    def status(self) -> dict:
        st = self.reader.status_summary(self.supervisor.status())
        st["setup_completed"] = bool(self.app_state.get("setup_completed"))
        # One honest attention number everywhere: language + flagged +
        # below-gate/manual-cleanup + replace-blocked (from the
        # reader) plus compliance findings and import-blocked rows.
        # Patch 11: below-gate counts use _below_actionable (the
        # rows attention_data renders), not the reader's raw
        # actionable list — ignored holds inflated the header.
        compliance_n = len(self.compliance_findings())
        queue_n = len(self._filtered_queue_blocked())
        below_n = len(self._below_actionable())
        # Patch 14: replace-blocked counts use the same
        # reset-filtered rows attention_data renders.
        blocked_n = len(self._filtered_replace_blocked())
        st["counts"]["compliance"] = compliance_n
        st["counts"]["queue_blocked"] = queue_n
        st["counts"]["below_gate"] = below_n
        st["counts"]["replace_blocked"] = blocked_n
        st["counts"]["needs_attention"] = (
            st["counts"].get("pending_retag", 0) + st["counts"].get("flagged", 0)
            + below_n + blocked_n
            + compliance_n + queue_n)
        if st.get("now_encoding"):
            st["now_encoding"] = self._enrich_poster(
                st["now_encoding"], str(st["now_encoding"].get("path") or ""))
        # Patch 7 live payload: Up Next rows (poster-enriched) and
        # compliance progress ride the same 5s poll as Now Encoding.
        # Patch 9: the snapshot names the running check and resets
        # per check, so the Dashboard bar is always live.
        st["up_next"] = self._enrich_list(st.get("up_next") or [])
        st["compliance"] = self.compliance.progress_snapshot()
        return st

    def reset_setup(self) -> dict:
        """Re-run First-Run Setup (Patch 9): clear
        setup_completed so First-Run Setup returns to the sidebar.
        Completing setup again hides it. Results and findings are
        untouched — this only restores the sidebar entry."""
        self.app_state.set("setup_completed", False)
        self.app_state.set("setup_reset_at", time.strftime("%Y-%m-%d %H:%M"))
        self.actions.log_action(
            "First-Run Setup reset requested from Config → Compliance: "
            "setup_completed cleared; First-Run Setup is back in the sidebar.")
        return {"ok": True, "message": (
            "First-Run Setup is back in the sidebar. Open it to re-run "
            "the setup checks; completing setup hides it again.")}

    def compliance_findings(self) -> list[dict]:
        ignored = set((self.app_state.get("compliance_ignored") or {}).keys())
        return [f for f in self.compliance.findings() if f.get("id") not in ignored]

    def _badge_requested(self, item: dict, path: str = "") -> dict:
        out = dict(item)
        try:
            if self.ombi.is_requested(title=str(out.get("title") or ""),
                                      path=path or str(out.get("path") or out.get("original_path") or "")):
                out["requested"] = True
        except Exception:
            pass
        return out

    def _enrich_poster(self, item: dict, path: str) -> dict:
        """Attach Sonarr/Radarr identity for poster thumbnails.

        State records carry IDs for placements; rows without them (queue,
        pending, flagged) resolve by library path. Resolution is cached
        in ArrClient, so this never re-walks the catalogs per render.
        """
        out = dict(item)
        kind = str(out.get("arr_kind") or out.get("kind") or "")
        item_id = out.get("series_id") or out.get("movie_id")
        if kind and item_id:
            out["arr_kind"] = kind
            return out
        if path:
            try:
                resolved = self.arr.resolve_by_path(path)
            except Exception:
                resolved = {}
            if resolved.get("kind"):
                out["arr_kind"] = resolved["kind"]
                out["series_id"] = resolved.get("series_id")
                out["movie_id"] = resolved.get("movie_id")
        return out

    def _enrich_list(self, items: list[dict], path_key: str = "path") -> list[dict]:
        return [self._badge_requested(
                    self._enrich_poster(it, str(it.get(path_key) or it.get("original_path") or "")),
                    str(it.get(path_key) or it.get("original_path") or ""))
                for it in items]

    def attention_data(self) -> dict:
        # Patch 6: re-converting (output-missing) pairs leave
        # Needs Attention entirely — no rows here, on the
        # Dashboard preview, or in any count. The Queue page
        # lists them with their re-conversion state instead.
        # Patch 11: one shared filter (_below_actionable) feeds
        # both these rows and the status counts.
        below = self._below_actionable()
        pending = []
        for e in self.reader.pending_retag():
            p = str(e.get("Path") or "")
            pending.append(self._badge_requested(self._enrich_poster(e, p), p))
        flagged = []
        for f in self.reader.flagged():
            p = str(f.get("Path") or "")
            flagged.append(self._badge_requested(self._enrich_poster(f, p), p))
        blocked = [self._badge_requested(self._enrich_poster(r, r.get("original_path") or ""), r.get("original_path") or "")
                   for r in self._filtered_replace_blocked()]
        below = [self._badge_requested(self._enrich_poster(p, p.get("original_path") or ""), p.get("original_path") or "")
                 for p in below]
        queue_blocked = []
        for b in self._filtered_queue_blocked():
            entry = dict(b)
            if entry.get("series_id"):
                entry["arr_kind"] = "Sonarr"
            queue_blocked.append(self._badge_requested(entry, str(entry.get("title") or "")))
        return {
            "pending": pending,
            "flagged": flagged,
            "below_gate": below,
            "replace_blocked": blocked,
            "queue_blocked": queue_blocked,
            "compliance": self.compliance_findings(),
        }

    def audit_data(self) -> dict:
        items = []
        for p in self.reader.below_gate_pairs():
            if p.get("output_missing"):
                # Converted file vanished (re-grabbed?): pipeline
                # work, not a hold (Patch 5).
                bucket = "Pending — re-conversion queued"
                why = ("Converted file missing (re-grabbed?); the original is back "
                       "and re-queued for conversion. It settles itself — no call needed.")
            elif p.get("original_replaced"):
                bucket = "Pending — re-conversion queued"
                why = ("Original replaced by a newer download; re-conversion is "
                       "queued and the hold settles itself — no call needed.")
            elif p.get("manual_cleanup"):
                bucket = "Expected hold"
                why = "Placed next to the original in Place mode; cleanup is manual. Settle per file in Needs Attention."
            else:
                bucket = "Expected hold"
                why = f"Below-gate placement ({p['source_quality'] or 'under cutoff'}); original kept on purpose. Settle per file in Needs Attention."
            items.append({
                "title": Path(p["original_path"]).name,
                "app": p["arr_kind"] or "Sonarr",
                "bucket": bucket,
                "why": why,
            })
        for e in self.reader.pending_retag():
            items.append({
                "title": Path(str(e.get("Path"))).name, "app": "Sonarr", "bucket": "Pending",
                "why": "Untagged audio awaiting your Y/A/N/Q decision in Needs Attention.",
            })
        for f in self.reader.flagged():
            items.append({
                "title": Path(str(f.get("Path"))).name, "app": "Sonarr/Radarr", "bucket": "Pending",
                "why": str(f.get("Reason") or "Flagged; waiting on your Needs Attention decision."),
            })
        health = self.arr.health()
        reachable = [k for k, v in health.items() if v.get("ok")]
        summary = (f"State-derived audit · *arr reachable: {', '.join(reachable) if reachable else 'none (showing state-derived rows only)'}"
                   f" · {len(items)} item(s) to review")
        return {"items": items, "summary": summary, "health": health}

    def dry_run_preview(self) -> str:
        up = self.reader.up_next(limit=1)
        settings = self.config.settings()
        if not up:
            return "Dry-run preview: the queue is empty — nothing to preview."
        f = up[0]
        return (f"Dry-run preview (sample): for the next queued file, Convertarr would run the profile recipe below and stop before encoding.\n\n"
                f"{self.config.resolve_tool('HandBrakeCLI')} -i \"{f['path']}\" --format av_mp4 --encoder x264 "
                f"--encoder-preset {settings.get('VideoPreset')} --encoder-profile {settings.get('VideoProfile')} "
                f"--quality {settings.get('VideoQuality')} --audio-lang-list {settings.get('AudioLanguage')} --all-audio "
                f"--aencoder av_aac --mixdown stereo --native-language {settings.get('AudioLanguage')}"
                + (" (+ English surround kept when the source has one)" if settings.get("KeepSurroundTrack") else "")
                + "\n\nDepth: Convert → Place → Unmonitor → Replace (gate permitting). No file is touched by a dry run.")

    # -- Forgot-password email reset (Patch 7 amendment) -------------------
    def smtp_configured(self) -> bool:
        """Email reset exists only when SMTP is configured in Config."""
        settings = self.config.settings()
        return bool(str(settings.get("SmtpServer") or "").strip()
                    and str(settings.get("EmailTo") or "").strip())

    def _smtp_send(self, message) -> None:
        """Send one EmailMessage via the configured SMTP server."""
        import smtplib
        settings = self.config.settings()
        server = str(settings.get("SmtpServer") or "").strip()
        port = int(settings.get("SmtpPort") or 587)
        with smtplib.SMTP(server, port, timeout=15) as smtp:
            if settings.get("SmtpUseSsl"):
                smtp.starttls()
            user = str(settings.get("SmtpUser") or "").strip()
            password = self.config.secret("SmtpPassword")
            if user and password:
                smtp.login(user, password)
            smtp.send_message(message)

    def send_password_reset_email(self, base_url: str, token: str) -> bool:
        """Email the admin a single-use reset link. False when SMTP
        is not configured or sending fails — callers answer the
        requester identically either way (no enumeration)."""
        if not self.smtp_configured():
            return False
        from email.message import EmailMessage
        settings = self.config.settings()
        link = f"{base_url.rstrip('/')}/forgot/reset?token={token}"
        message = EmailMessage()
        message["Subject"] = "Convertarr — reset your admin password"
        message["From"] = str(settings.get("EmailFrom") or settings.get("SmtpUser") or "")
        message["To"] = str(settings.get("EmailTo") or "")
        message.set_content(
            "Someone asked to reset the Convertarr admin password.\n\n"
            f"Reset link (single use, expires in 30 minutes):\n{link}\n\n"
            "If this wasn't you, ignore this email — your password "
            "has not changed. You can also reset from the tray menu "
            "on the Convertarr PC (Reset admin password).")
        try:
            self._smtp_send(message)
            return True
        except Exception:
            return False

    # -- Restart / Shutdown (Patch 6) ---------------------------------------
    def build_relaunch_command(self) -> tuple[list[str], str]:
        """Command + cwd that relaunches this app (same install/port)."""
        if getattr(sys, "frozen", False):
            return [sys.executable, *sys.argv[1:]], str(Path(sys.executable).resolve().parent)
        port = 6969
        if self.httpd is not None:
            try:
                port = int(self.httpd.server_address[1])
            except Exception:
                pass
        else:
            try:
                port = int(self.appearance().get("port") or 6969)
            except Exception:
                pass
        cmd = [sys.executable, "-m", "convertarr_app",
               "--install-dir", str(self.install_dir), "--port", str(port)]
        return cmd, str(Path(__file__).resolve().parent.parent)

    def _schedule_relaunch(self, cmd: list[str], cwd: str) -> None:
        """Spawn a detached waiter that relaunches the app after exit."""
        waiter = (
            "import json, subprocess, sys, time\n"
            "time.sleep(2)\n"
            "subprocess.Popen(json.loads(sys.argv[1]), cwd=sys.argv[2])\n"
        )
        kwargs: dict = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS)
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen([sys.executable, "-c", waiter, json.dumps(cmd), cwd],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, **kwargs)

    def _exit_process(self) -> None:
        try:
            if self.httpd is not None:
                self.httpd.shutdown()
        except Exception:
            pass
        os._exit(0)

    def power_action(self, action: str) -> dict:
        """Execute a confirmed Config → Restart/Shutdown action.

        Restart encoder: supervisor tree-restart. Restart
        Convertarr: stop the encoder tree, schedule an app
        relaunch, exit. Shut down: stop the encoder tree, exit.
        Every action is written to app-actions.log with the
        mid-encode cost at decision time. Exiting actions return
        exiting=True; the exit itself is deferred briefly so the
        HTTP response reaches the browser first.
        """
        labels = {"restart-encoder": "Restart encoder",
                  "restart-convertarr": "Restart Convertarr",
                  "shutdown-convertarr": "Shut down Convertarr"}
        if action not in labels:
            return {"ok": False, "message": "Unknown power action.", "exiting": False}
        with self._power_lock:
            cost = self.reader.encode_cost()
            cost_text = templates.encode_cost_text(cost)
            self.actions.log_action(
                f"{labels[action]} requested from Config → Restart/Shutdown. {cost_text}")
            if action == "restart-encoder":
                result = self.supervisor.restart()
                self.actions.log_action(f"Restart encoder: {result['message']}")
                return {"ok": bool(result.get("ok")),
                        "message": f"Encoder restarted. {cost_text}",
                        "exiting": False}
            stop_result = self.supervisor.stop()
            self.actions.log_action(
                f"{labels[action]}: encoder stop — {stop_result['message']}")
            if action == "restart-convertarr":
                cmd, cwd = self.build_relaunch_command()
                if self.power_relaunch_hook is not None:
                    self.power_relaunch_hook(cmd, cwd)
                else:
                    self._schedule_relaunch(cmd, cwd)
                self.actions.log_action("Restart Convertarr: relaunch scheduled; app exiting.")
                message = ("Convertarr is restarting — the encoder was stopped cleanly "
                           "and the app relaunches in a few seconds. "
                           "Reload this page once it is back.")
            else:
                self.actions.log_action("Shut down Convertarr: app exiting.")
                message = ("Convertarr has shut down — the encoder was stopped cleanly. "
                           "Start Convertarr again from the Start Menu or tray to bring it back.")
            if self.power_exit_hook is not None:
                self.power_exit_hook()
            else:
                threading.Timer(0.6, self._exit_process).start()
            return {"ok": True, "message": message, "exiting": True}


def make_handler(app: ConvertarrApp):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Convertarr/10.12.1"

        def log_message(self, fmt, *args):  # keep console quiet; app logs live in files
            pass

        # -- helpers -----------------------------------------------------
        def _cookies(self) -> dict:
            jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
            return {k: v.value for k, v in jar.items()}

        def _session(self) -> str | None:
            return self._cookies().get(SESSION_COOKIE)

        def _authed(self) -> bool:
            return app.auth.session_valid(self._session())

        def _user(self) -> dict | None:
            return app.auth.session_user(self._session())

        def _readonly(self) -> bool:
            user = self._user()
            return bool(user and user.get("role") == "readonly")

        def _forbidden_readonly(self):
            # Patch 7 viewer accounts: every mutating endpoint
            # stops here for read-only sessions — server-side,
            # regardless of what the UI showed.
            return self._html(
                "Demo Mode — view only: this account can look, but only "
                "the admin can change things. Nothing was changed.", 403)

        def _send(self, code: int, body: bytes, content_type: str = "text/html; charset=utf-8",
                  headers: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _html(self, text: str, code: int = 200, headers: dict | None = None):
            self._send(code, text.encode("utf-8"), headers=headers)

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

        def _redirect(self, location: str, headers: dict | None = None):
            self._send(303, b"", headers={"Location": location, **(headers or {})})

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _form(self, raw: bytes | None = None) -> dict:
            if raw is None:
                raw = self._read_body()
            parsed = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
            return {k: v[-1] for k, v in parsed.items()}

        @staticmethod
        def _form_values(raw: bytes, name: str) -> list[str]:
            parsed = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
            return list(parsed.get(name) or [])

        def _csrf_ok(self, form: dict) -> bool:
            return app.auth.csrf_valid(self._session(), form.get("csrf"))

        def _page(self, title: str, body: str, active: str, flash: str = "", flash_err: bool = False):
            status = app.status()
            self._html(templates.shell(title, body, active=active, status=status,
                                       appearance=app.appearance(), flash=flash,
                                       flash_err=flash_err,
                                       csrf=app.auth.csrf_token(self._session() or ""),
                                       user=self._user()))

        def _flash_redirect(self, location: str, message: str, err: bool = False):
            # Flash via query string is avoided; use a short-lived app-state slot per session.
            token = self._session() or "anon"
            flashes = dict(app.app_state.get("flashes") or {})
            flashes[token] = {"message": message, "err": err}
            app.app_state.set("flashes", flashes)
            self._redirect(location)

        def _take_flash(self) -> tuple[str, bool]:
            token = self._session() or "anon"
            flashes = dict(app.app_state.get("flashes") or {})
            entry = flashes.pop(token, None)
            if entry:
                app.app_state.set("flashes", flashes)
                return str(entry.get("message") or ""), bool(entry.get("err"))
            return "", False

        def _require_auth(self) -> bool:
            if not app.auth.has_admin:
                self._redirect("/setup")
                return False
            if not self._authed():
                self._redirect("/login")
                return False
            return True

        # -- GET -----------------------------------------------------------
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
                return self._static("apple-touch-icon.png")
            if path == "/manifest.webmanifest":
                return self._static("manifest.webmanifest")
            if path == "/login":
                if not app.auth.has_admin:
                    return self._redirect("/setup")
                if self._authed():
                    return self._redirect("/")
                return self._html(templates.login_page(
                    demo_enabled=app.auth.demo_creation_enabled))
            if path == "/demo":
                # Patch 8: self-service Demo account creation.
                # Production (toggle off) removes the page too.
                if self._authed():
                    return self._redirect("/")
                if not app.auth.demo_creation_enabled:
                    return self._redirect("/login")
                return self._html(templates.demo_create_page())
            if path == "/setup" and not app.auth.has_admin:
                return self._html(templates.login_page(setup=True))
            if path == "/forgot":
                if self._authed():
                    return self._redirect("/")
                return self._html(templates.forgot_page())
            if path == "/forgot/reset":
                token = (query.get("token") or [""])[0]
                if app.auth.reset_token_valid(token):
                    return self._html(templates.forgot_reset_page(token))
                return self._html(templates.forgot_page(
                    "That reset link didn't work — it may have expired "
                    "or already been used. Request a fresh one, or use "
                    "a tray recovery code below."), 400)
            if path.startswith("/poster/"):
                if not self._require_auth():
                    return
                return self._poster(path)
            if path == "/api/status":
                if not self._authed():
                    return self._json({"error": "unauthorized"}, 401)
                payload = app.status()
                payload["user"] = self._user()
                return self._json(payload)
            if path == "/api/attention":
                if not self._authed():
                    return self._json({"error": "unauthorized"}, 401)
                return self._json(app.attention_data())
            if path == "/api/logs":
                # Live Logs tail for every signed-in session —
                # Demo Mode viewers get the same live data as the
                # admin; view-only never means stale.
                if not self._authed():
                    return self._json({"error": "unauthorized"}, 401)
                return self._json({
                    "encoder": tail_lines(app.config.path_for("LogFile"), 250),
                    "handbrake": tail_lines(app.config.path_for("HandBrakeLog"), 100),
                    "actions": app.actions.action_log_lines(100),
                })
            if not self._require_auth():
                return
            flash, flash_err = self._take_flash()
            csrf = app.auth.csrf_token(self._session() or "")
            if path == "/":
                body = templates.dashboard_page(app.status(), app.attention_data(),
                                                app._enrich_list(app.reader.up_next()),
                                                app._enrich_list(app.reader.recently_converted()), csrf,
                                                up_overflow=app.reader.up_next_overflow(),
                                                readonly=self._readonly())
                return self._page("Dashboard", body, "dashboard", flash, flash_err)
            if path == "/attention":
                return self._page("Needs Attention",
                                  templates.attention_page(app.attention_data(), csrf,
                                                           readonly=self._readonly()),
                                  "attention", flash, flash_err)
            if path == "/audit":
                return self._page("Arr Audit", templates.audit_page(app.audit_data(), csrf),
                                  "audit", flash, flash_err)
            if path == "/compliance":
                # Compliance lives inside Config now (Dec 2026).
                return self._redirect("/config?section=Compliance")
            if path == "/queue":
                # Queue / History carries no poster thumbnails (Dec 2026) — badge the Requested tag only, no poster
                # identity resolution on this page.
                queue_rows = [app._badge_requested(u, str(u.get("path") or ""))
                              for u in app.reader.up_next()]
                return self._page("Queue / History",
                                  templates.queue_page(queue_rows, app.reader.history(), csrf,
                                                       app.reader.queue_snapshot_info(),
                                                       reconverting=app.reader.reconverting(),
                                                       up_overflow=app.reader.up_next_overflow()),
                                  "queue", flash, flash_err)
            if path == "/logs":
                log_lines = tail_lines(app.config.path_for("LogFile"), 250)
                hb_lines = tail_lines(app.config.path_for("HandBrakeLog"), 100)
                return self._page("Logs", templates.logs_page(
                    log_lines, hb_lines, app.dry_run_preview(),
                    app.actions.action_log_lines(100)),
                    "logs", flash, flash_err)
            if path == "/config":
                section = (query.get("section") or ["General"])[0]
                readonly = self._readonly()
                body = templates.config_page(
                    app.config.settings(),
                    {name: app.config.secret_is_set(name) for name in SECRET_NAMES},
                    app.appearance(), app.arr.health(), csrf, section,
                    compliance_results=app.compliance.results(),
                    compliance_running=app.compliance.running,
                    compliance_progress=dict(app.compliance.progress or {}),
                    # The Ombi token is a credential: viewer
                    # sessions never receive it.
                    ombi={"enabled": app.ombi.enabled,
                          "token": "" if readonly else app.ombi.token,
                          "events": app.ombi.events()[-10:]},
                    power_cost=app.reader.encode_cost(),
                    readonly=readonly,
                    users=[] if readonly else app.auth.list_users(),
                    admin_username=app.auth.admin_username,
                    demo_creation_enabled=app.auth.demo_creation_enabled,
                    demo_invite_set=app.auth.demo_invite_set,
                    demo_invites=[] if readonly else app.auth.list_invite_codes())
                return self._page("Config", body, "config", flash, flash_err)
            if path == "/setup":
                if self._readonly():
                    return self._forbidden_readonly()
                body = templates.setup_page(app.status(), app.arr.health(), app.config.settings(), csrf,
                                            app.compliance.results(),
                                            users=app.auth.list_users(),
                                            foreign_findings=[f for f in app.compliance_findings()
                                                              if str(f.get("id") or "").startswith("foreign-review:")],
                                            compliance_running=app.compliance.running,
                                            tools_status=app.config.tools_status())
                return self._page("First-Run Setup", body, "setup", flash, flash_err)
            return self._html("<h1>404</h1><p>Not found.</p>", 404)

        def _static(self, rel: str):
            target = (STATIC_DIR / rel).resolve()
            if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
                return self._html("Forbidden", 403)
            if not target.exists() or not target.is_file():
                # convertarr.png lives beside the app data dir on first run
                if rel == "convertarr.png":
                    alt = app.v10_dir / "convertarr.png"
                    if alt.exists():
                        target = alt
                    else:
                        return self._html("Not found", 404)
                else:
                    return self._html("Not found", 404)
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if target.suffix == ".webmanifest":
                ctype = "application/manifest+json"
            self._send(200, target.read_bytes(), ctype,
                       {"Cache-Control": "public, max-age=3600"})

        def _poster(self, path: str):
            m = re.match(r"/poster/(sonarr|radarr)/(\d+)", path)
            if not m:
                return self._html("Not found", 404)
            kind = "Sonarr" if m.group(1) == "sonarr" else "Radarr"
            cached = app.arr.poster_path(kind, int(m.group(2)))
            if cached:
                data = cached.read_bytes()
                return self._send(200, data, app.arr.image_content_type(data),
                                  {"Cache-Control": "public, max-age=86400"})
            # Poster still fetching (or *arr slow/down): placeholder now,
            # real poster fills the cache in the background for next time.
            # placeholder_bytes() always returns JPEG bytes, so a valid
            # poster request never falls through to the initials fallback.
            return self._send(200, app.arr.placeholder_bytes(), "image/jpeg",
                              {"Cache-Control": "public, max-age=60"})

        # -- POST ------------------------------------------------------------
        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            raw_body = self._read_body()
            # Ombi webhook: token-authenticated, no session/CSRF. Ombi
            # POSTs JSON (form-encoded tolerated).
            if path == "/webhook/ombi":
                payload = {}
                text = raw_body.decode("utf-8", "replace").strip()
                if text:
                    try:
                        payload = json.loads(text)
                    except Exception:
                        payload = self._form(raw_body)
                query = urllib.parse.parse_qs(parsed.query)
                code, body = app.ombi.handle(self.headers, query, payload)
                return self._json(body, code)
            form = self._form(raw_body)
            if path == "/setup" and not app.auth.has_admin:
                username = (form.get("username") or "").strip()
                password = form.get("password") or ""
                if not username or len(password) < 8:
                    return self._html(templates.login_page(
                        "Choose a username and a password of at least 8 characters.", setup=True), 400)
                if password != (form.get("confirm") or ""):
                    return self._html(templates.login_page("Passwords do not match.", setup=True), 400)
                app.auth.create_admin(username, password)
                token = app.auth.create_session(remember=True, username=username,
                                                role="admin")
                return self._redirect("/setup", {"Set-Cookie": self._cookie(token, REMEMBER_TTL)})
            if path == "/login":
                username = (form.get("username") or "").strip()
                throttle_key = f"{username.lower()}|{self.client_address[0]}"
                remaining = app.auth.lockout_remaining(throttle_key)
                if remaining > 0:
                    return self._html(templates.login_page(
                        f"Sign-in temporarily locked after repeated failures. Try again in {remaining // 60 + 1} minute(s).",
                        demo_enabled=app.auth.demo_creation_enabled), 429)
                signed_in = app.auth.verify_user(username, form.get("password") or "",
                                                 throttle_key)
                if signed_in is not None:
                    remember = form.get("remember") == "1"
                    token = app.auth.create_session(
                        remember=remember, username=signed_in["username"],
                        role=signed_in["role"])
                    ttl = REMEMBER_TTL if remember else SESSION_TTL
                    return self._redirect("/", {"Set-Cookie": self._cookie(token, ttl)})
                return self._html(templates.login_page(
                    "Sign-in failed. Check the username and password and try again.",
                    demo_enabled=app.auth.demo_creation_enabled), 401)
            # -- Create a Demo account (public, invite-gated) ----------
            if path == "/demo/create":
                if not app.auth.demo_creation_enabled:
                    return self._redirect("/login")
                throttle_key = f"invite|{self.client_address[0]}"
                if app.auth.lockout_remaining(throttle_key) > 0:
                    app.actions.log_action(
                        "Demo account creation refused: invite rate limit active.")
                    return self._html(templates.demo_create_page(
                        "Too many failed attempts. Wait a few minutes and try again."), 429)
                invite = app.auth.verify_invite_code(
                    form.get("invite_code") or "", throttle_key)
                if not invite:
                    app.actions.log_action(
                        "Demo account creation refused: invite code did not match.")
                    return self._html(templates.demo_create_page(
                        "That invite code didn't work. Check the code the admin sent you and try again."), 401)
                username = (form.get("username") or "").strip()
                password = form.get("password") or ""
                if password != (form.get("confirm_password") or ""):
                    return self._html(templates.demo_create_page(
                        "Demo account not created: the passwords do not match."), 400)
                ok, message = app.auth.create_user(
                    username, password,
                    invite_label=str(invite.get("label") or ""))
                if not ok:
                    return self._html(templates.demo_create_page(message), 400)
                # Patch 12: codes are one-time. Consume only now
                # that the account exists — a failed signup above
                # never burns a code.
                redeemed = app.auth.redeem_invite_code(
                    form.get("invite_code") or "", username)
                label = str((redeemed or invite or {}).get("label") or "Invite")
                app.actions.log_action(
                    f"Demo Mode viewer account created with invite code "
                    f"\"{label}\": {username}")
                return self._html(templates.login_page(
                    demo_enabled=app.auth.demo_creation_enabled,
                    notice="Demo account created. Sign in with your new username and password."))
            # -- Forgot your password? (public, enumeration-safe) --------
            if path == "/forgot/request":
                username = (form.get("username") or "").strip()
                sent = False
                is_admin = bool(app.auth.admin_username) and \
                    username.lower() == app.auth.admin_username.lower()
                if is_admin and app.smtp_configured() and \
                        app.auth.note_reset_email_request(self.client_address[0]):
                    host = self.headers.get("Host") or "127.0.0.1:6969"
                    token = app.auth.create_reset_token()
                    sent = app.send_password_reset_email(f"http://{host}", token)
                app.actions.log_action(
                    f"Forgot-password email requested for '{username}' "
                    f"(email sent: {'yes' if sent else 'no'}).")
                # Identical answer for admin, viewer, and unknown
                # usernames: the response never reveals which exist.
                return self._html(templates.forgot_page(
                    "If that username belongs to the admin account and "
                    "email reset is set up in Config, a single-use reset "
                    "link is on its way to the admin's email. Demo Mode "
                    "viewers: ask the admin to reset your password in "
                    "Config → Security. Admin without email: generate a "
                    "recovery code from the tray menu (Reset admin "
                    "password) and enter it below."))
            if path == "/forgot/redeem":
                throttle_key = f"recovery|{self.client_address[0]}"
                generic = ("That didn't work. Check the username and "
                           "recovery code, make sure the code hasn't "
                           "expired (15 minutes), and try again — or "
                           "generate a fresh code from the tray menu.")
                if app.auth.lockout_remaining(throttle_key) > 0:
                    app.actions.log_action(
                        "Forgot-password recovery attempt refused: "
                        "recovery rate limit active.")
                    return self._html(templates.forgot_page(generic), 429)
                username = (form.get("username") or "").strip()
                new_password = form.get("new_password") or ""
                ok = new_password == (form.get("confirm_password") or "") and \
                    app.auth.redeem_recovery_code(
                        username, form.get("code") or "", new_password)
                if ok:
                    app.auth._clear_failures(throttle_key)
                    app.actions.log_action(
                        "Admin password reset with a tray recovery code. "
                        "All sessions signed out.")
                    return self._html(templates.login_page(
                        "Password reset. Sign in with your new password.",
                        demo_enabled=app.auth.demo_creation_enabled))
                app.auth._record_failure(throttle_key)
                app.actions.log_action(
                    f"Forgot-password recovery attempt failed for '{username}'.")
                return self._html(templates.forgot_page(generic), 401)
            if path == "/forgot/reset":
                token = form.get("token") or ""
                new_password = form.get("new_password") or ""
                ok = new_password == (form.get("confirm_password") or "") and \
                    app.auth.redeem_reset_token(token, new_password)
                if ok:
                    app.actions.log_action(
                        "Admin password reset with an emailed reset link. "
                        "All sessions signed out.")
                    return self._html(templates.login_page(
                        "Password reset. Sign in with your new password.",
                        demo_enabled=app.auth.demo_creation_enabled))
                app.actions.log_action(
                    "Forgot-password reset-link attempt failed.")
                return self._html(templates.forgot_page(
                    "That reset link didn't work — it may have expired "
                    "or already been used. Request a fresh one, or use "
                    "a tray recovery code below."), 400)
            if not self._authed():
                return self._redirect("/login")
            # Demo Mode viewer accounts: the only POST a viewer
            # session may make is signing out. Every mutating
            # endpoint below is admin-only, enforced here before
            # any handler runs.
            if self._readonly() and path != "/logout":
                return self._forbidden_readonly()
            if not self._csrf_ok(form):
                return self._html("CSRF check failed.", 403)
            if path == "/logout":
                app.auth.destroy_session(self._session())
                return self._redirect("/login", {"Set-Cookie": f"{SESSION_COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"})
            if path == "/encoder/pause":
                r = app.supervisor.pause()
                app.actions.log_action(f"Pause requested: {r['message']}")
                return self._flash_redirect("/", r["message"], not r["ok"])
            if path == "/encoder/resume":
                r = app.supervisor.resume()
                app.actions.log_action(f"Resume requested: {r['message']}")
                return self._flash_redirect("/", r["message"], not r["ok"])
            if path == "/encoder/start":
                r = app.supervisor.start()
                app.actions.log_action(f"Encoder start requested: {r['message']}")
                return self._flash_redirect("/", r["message"], not r["ok"])
            if path == "/encoder/restart":
                r = app.supervisor.restart()
                return self._flash_redirect("/", r["message"], not r["ok"])
            if path == "/encoder/diagnostic":
                r = app.supervisor.open_diagnostic()
                return self._flash_redirect("/", r["message"], not r["ok"])
            if path == "/config/power/confirm":
                # Step 1 of the power confirm: show the mid-encode
                # cost, execute nothing (CSRF already verified).
                action = form.get("action") or ""
                if action not in ("restart-encoder", "restart-convertarr",
                                  "shutdown-convertarr"):
                    return self._flash_redirect(
                        "/config?section=Restart%2FShutdown",
                        "Unknown power action.", True)
                return self._page(
                    "Confirm — Restart/Shutdown",
                    templates.power_confirm_page(
                        action, app.reader.encode_cost(),
                        app.auth.csrf_token(self._session() or "")),
                    "config")
            if path == "/config/power/execute":
                # Step 2: the confirm page's POST (CSRF + explicit
                # confirm field) is the only path that executes.
                if form.get("confirm") != "yes":
                    return self._flash_redirect(
                        "/config?section=Restart%2FShutdown",
                        "Power action not confirmed — nothing was done.", True)
                r = app.power_action(form.get("action") or "")
                if r.get("exiting"):
                    return self._page(
                        "Restart/Shutdown",
                        templates.power_done_page(r["message"]),
                        "config")
                return self._flash_redirect(
                    "/config?section=Restart%2FShutdown",
                    r["message"], not r["ok"])
            if path == "/attention/retag":
                r = app.actions.retag_decide(form.get("path") or "", form.get("answer") or "")
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/attention/retag-all":
                r = app.actions.retag_decide_all()
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/setup/create-demo-login":
                # First interaction "Create login": the only login
                # this path can create is a Demo Mode (read-only)
                # account — never another admin. Same provisioning
                # code path as Config → Security; setup completion
                # is untouched (Run All Setup Checks owns it).
                username = (form.get("username") or "").strip()
                password = form.get("password") or ""
                if password != (form.get("confirm_password") or ""):
                    return self._flash_redirect(
                        "/setup", "Demo Mode login not created: the passwords do not match.", True)
                ok, message = app.auth.create_user(username, password)
                if ok:
                    app.actions.log_action(
                        f"Demo Mode viewer account created in First-Run Setup: {username}")
                return self._flash_redirect("/setup", message, not ok)
            if path == "/setup/run-checks":
                r = app.compliance.run_all()
                if r.get("ok"):
                    app.app_state.set("setup_completed", True)
                    app.app_state.set("setup_completed_at",
                                      __import__("time").strftime("%Y-%m-%d %H:%M"))
                return self._flash_redirect("/setup", r["message"], not r["ok"])
            if path == "/setup/foreign-review":
                # Opt-in First-Run step (Dec 2026): review-only.
                # Runs the foreign-file check; queues nothing and
                # does not touch setup completion.
                r = app.compliance.run_check("foreign-review")
                app.actions.log_action(
                    f"First-Run foreign-file review requested: {r['message']}")
                return self._flash_redirect("/setup", r["message"], not r["ok"])
            if path == "/setup/foreign-queue":
                # the user's explicit click queues re-encodes: one
                # finding, or every listed foreign-review finding
                # with scope=all. Review alone never queues.
                if form.get("scope") == "all":
                    targets = [f for f in app.compliance_findings()
                               if str(f.get("id") or "").startswith("foreign-review:")
                               and f.get("fix") == "requeue"]
                else:
                    targets = [f for f in app.compliance_findings()
                               if f.get("id") == (form.get("finding") or "")]
                if not targets:
                    return self._flash_redirect(
                        "/setup", "Nothing queued — that finding is no longer on record. Re-run the review.", True)
                queued = 0
                for f in targets:
                    r = app.actions.compliance_fix(str(f.get("id") or ""))
                    if r.get("ok"):
                        queued += 1
                app.actions.log_action(
                    f"First-Run foreign-file review: queued {queued} file(s) for re-encode")
                return self._flash_redirect(
                    "/setup",
                    f"Queued {queued} file(s) for re-encode. Convertarr replaces each with a file it made end to end.",
                    queued == 0)
            if path == "/attention/flagged-convert":
                r = app.actions.flagged_convert_anyway(form.get("path") or "")
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/attention/stall-retry":
                r = app.actions.stall_retry(form.get("path") or "")
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/attention/stall-ignore":
                r = app.actions.stall_ignore(form.get("path") or "")
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/attention/belowgate-close":
                r = app.actions.below_gate_close(form.get("path") or None)
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/attention/belowgate-close-all":
                r = app.actions.below_gate_close(None)
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/attention/belowgate-preview":
                r = app.actions.below_gate_close(None, dry_run=True)
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/attention/belowgate-ignore":
                r = app.actions.below_gate_ignore(form.get("path") or "",
                                                  until_next_scan=form.get("until_next_scan") == "1")
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/attention/compliance-ignore":
                r = app.actions.compliance_ignore(form.get("finding") or "")
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/attention/compliance-fix":
                r = app.actions.compliance_fix(form.get("finding") or "")
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/attention/apply-selected":
                selected = self._form_values(raw_body, "selected")
                fixes = app.actions.selected_fixes(selected)
                return self._page("Apply Selected Fixes",
                                  templates.selected_fixes_page(
                                      fixes, selected,
                                      app.auth.csrf_token(self._session() or "")),
                                  "attention")
            if path == "/attention/apply-selected-execute":
                selected = self._form_values(raw_body, "selected")
                r = app.actions.apply_selected(selected)
                return self._flash_redirect("/attention", r["message"], not r["ok"])
            if path == "/config/ombi":
                op = form.get("op") or ""
                if op == "enable":
                    r = app.ombi.enable()
                elif op == "regenerate":
                    r = app.ombi.regenerate()
                elif op == "disable":
                    r = app.ombi.disable()
                else:
                    r = {"ok": False, "message": "Unknown Ombi action."}
                return self._flash_redirect("/config?section=Connections", r["message"], not r["ok"])
            if path == "/compliance/reset-setup":
                r = app.reset_setup()
                return self._flash_redirect("/config?section=Compliance", r["message"], not r["ok"])
            if path == "/compliance/run":
                check_id = form.get("check") or ""
                if check_id == "run-all":
                    r = app.compliance.run_all()
                    app.actions.log_action(f"Compliance Run All requested: {r['message']}")
                    return self._flash_redirect("/config?section=Compliance", r["message"], not r["ok"])
                r = app.compliance.run_check(check_id)
                app.actions.log_action(f"Compliance check '{check_id}' requested: {r['message']}")
                if check_id == "arr-audit" and r.get("ok"):
                    return self._flash_redirect("/audit", r["message"])
                return self._flash_redirect("/config?section=Compliance", r["message"], not r["ok"])
            if path == "/config/save":
                new_settings = {}
                settings = app.config.settings()
                section_name = form.get("section") or ""
                group = next((g for g in templates.CONFIG_GROUPS if g[0] == section_name), None)
                allowed = set(group[1]) if group else set()
                # The Mode dropdown (General) carries its Output Folder field
                # with it, so General may save OutputFolder too.
                if "Mode" in allowed:
                    allowed.add("OutputFolder")
                for name in SETTING_NAMES:
                    if name not in allowed:
                        continue
                    field = f"s_{name}"
                    default = settings.get(name)
                    if isinstance(default, bool):
                        new_settings[name] = form.get(field) == "1"
                    elif field in form:
                        new_settings[name] = form[field]
                # Mode validation: only the encoder's three modes are valid,
                # and Convert only ("Converted") requires an output folder.
                section_url = "/config?section=" + urllib.parse.quote(section_name or "General")
                if "Mode" in new_settings:
                    mode_value = str(new_settings["Mode"]).strip()
                    if mode_value not in ("Replace", "Place", "Converted"):
                        return self._flash_redirect(
                            section_url,
                            "Mode not saved: choose Replace, Place, or Convert only.", True)
                    new_settings["Mode"] = mode_value
                effective_mode = str(new_settings.get("Mode", settings.get("Mode") or "Replace"))
                effective_output = str(new_settings.get(
                    "OutputFolder", settings.get("OutputFolder") or "")).strip()
                if effective_mode == "Converted" and not effective_output:
                    return self._flash_redirect(
                        section_url,
                        "Convert only needs an Output Folder — set one and save again. "
                        "Nothing was saved.", True)
                if "OutputFolder" in new_settings and not effective_output:
                    return self._flash_redirect(
                        section_url,
                        "Output Folder can't be blank — Convert only writes there, and "
                        "Replace/Place use it as the placement fallback. Nothing was saved.", True)
                if "OutputFolder" in new_settings:
                    new_settings["OutputFolder"] = effective_output
                new_secrets = {}
                for name in SECRET_NAMES:
                    value = form.get(f"secret_{name}")
                    if value:
                        new_secrets[name] = value
                try:
                    summary = app.config.save(new_settings, new_secrets)
                    app.actions.log_action(
                        f"Config saved ({section_name or 'General'}): "
                        f"{len(summary['changed'])} setting(s) changed"
                        + (f", {len(summary['secrets_changed'])} secret(s) updated" if summary["secrets_changed"] else "")
                        + ".")
                    msg = (f"Config saved ({len(summary['changed'])} setting(s) changed"
                           + (f", {len(summary['secrets_changed'])} secret(s) updated" if summary["secrets_changed"] else "")
                           + "). Restart the encoder for settings to take effect.")
                    return self._flash_redirect(section_url, msg)
                except Exception as exc:  # noqa: BLE001
                    return self._flash_redirect(section_url, f"Config save failed: {exc}", True)
            if path == "/config/appearance":
                appearance = app.appearance()
                appearance["font"] = form.get("font") or "System Default"
                appearance["opendyslexic"] = form.get("opendyslexic") == "1"
                try:
                    appearance["port"] = int(form.get("port") or 6969)
                except Exception:
                    appearance["port"] = 6969
                appearance["instance_name"] = (form.get("instance_name") or "Convertarr").strip() or "Convertarr"
                app.app_state.set("appearance", appearance)
                return self._flash_redirect("/config?section=Appearance",
                                            "Appearance saved. Port changes apply on the next app restart.")
            if path == "/config/password":
                new = form.get("new_password") or ""
                if len(new) < 8 or new != (form.get("confirm_password") or ""):
                    return self._flash_redirect("/config?section=Security",
                                                "Password not changed: use at least 8 characters and match the confirmation.", True)
                app.auth.change_password(new)
                return self._redirect("/login", {"Set-Cookie": f"{SESSION_COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"})
            # Demo Mode viewer management (Config → Security, admin
            # only — viewer sessions never reach here). Passwords
            # are never logged; only the account name and action.
            if path == "/config/security/demo-invite":
                # Patch 14: codes are auto-generated; any
                # posted code is ignored. The generated code
                # rides in the flash message, shown once.
                ok, message = app.auth.set_invite_code()
                if ok:
                    app.actions.log_action(
                        "Demo account Shared invite code generated.")
                return self._flash_redirect("/config?section=Security",
                                            message, not ok)
            if path == "/config/security/demo-invite-delete":
                ok, message = app.auth.delete_invite_record(
                    form.get("invite_id") or "")
                if ok:
                    app.actions.log_action(
                        "Demo invite record deleted.")
                return self._flash_redirect("/config?section=Security",
                                            message, not ok)
            if path == "/config/security/demo-invite-add":
                ok, message, generated = app.auth.add_invite_code(
                    form.get("label") or "")
                if ok:
                    app.actions.log_action(
                        f"Demo invite code created for "
                        f"{(form.get('label') or 'Invite').strip()[:60]}.")
                    if generated:
                        # Shown exactly once, in this flash; the
                        # code itself is never logged or stored.
                        message += f" The code is: {generated} — copy it now; it will not be shown again."
                return self._flash_redirect("/config?section=Security",
                                            message, not ok)
            if path == "/config/security/demo-invite-revoke":
                ok, message = app.auth.revoke_invite_code(
                    form.get("invite_id") or "")
                if ok:
                    app.actions.log_action("Demo invite code revoked.")
                return self._flash_redirect("/config?section=Security",
                                            message, not ok)
            if path == "/config/security/demo-toggle":
                enabled = form.get("enabled") == "1"
                app.auth.set_demo_creation_enabled(enabled)
                app.actions.log_action(
                    f"Demo account creation turned {'on' if enabled else 'off'}.")
                return self._flash_redirect(
                    "/config?section=Security",
                    "Demo account creation is on: the sign-in screen offers "
                    "Create a Demo account (invite code required)."
                    if enabled else
                    "Demo account creation is off: the sign-in screen no "
                    "longer offers it and creation is refused (Production).")
            if path == "/config/users/create":
                username = (form.get("username") or "").strip()
                password = form.get("password") or ""
                if password != (form.get("confirm_password") or ""):
                    return self._flash_redirect(
                        "/config?section=Security",
                        "Viewer not created: the passwords do not match.", True)
                ok, message = app.auth.create_user(username, password)
                if ok:
                    app.actions.log_action(
                        f"Demo Mode viewer account created: {username}")
                return self._flash_redirect("/config?section=Security",
                                            message, not ok)
            if path == "/config/users/toggle":
                username = (form.get("username") or "").strip()
                enable = form.get("op") == "enable"
                ok, message = app.auth.set_user_enabled(username, enable)
                if ok:
                    app.actions.log_action(
                        f"Demo Mode viewer account {'enabled' if enable else 'disabled'}: {username}")
                return self._flash_redirect("/config?section=Security",
                                            message, not ok)
            if path == "/config/users/reset":
                username = (form.get("username") or "").strip()
                password = form.get("new_password") or ""
                if password != (form.get("confirm_password") or ""):
                    return self._flash_redirect(
                        "/config?section=Security",
                        "Password not reset: the passwords do not match.", True)
                ok, message = app.auth.reset_user_password(username, password)
                if ok:
                    app.actions.log_action(
                        f"Demo Mode viewer password reset: {username}")
                return self._flash_redirect("/config?section=Security",
                                            message, not ok)
            if path == "/config/users/delete":
                username = (form.get("username") or "").strip()
                ok, message = app.auth.delete_user(username)
                if ok:
                    app.actions.log_action(
                        f"Demo Mode viewer account deleted: {username}")
                return self._flash_redirect("/config?section=Security",
                                            message, not ok)
            return self._html("Not found", 404)

        def _cookie(self, token: str, ttl: int) -> str:
            return (f"{SESSION_COOKIE}={token}; Max-Age={ttl}; Path=/; HttpOnly; SameSite=Lax")

    return Handler


def serve(app: ConvertarrApp, host: str = "0.0.0.0", port: int = 6969) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    app.httpd = httpd
    return httpd
