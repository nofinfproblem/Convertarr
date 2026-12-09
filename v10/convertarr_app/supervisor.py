"""Encoder supervisor: starts/stops Encode-Automation.ps1 hidden; Diagnostic Mode shows it.

Windows: powershell -ExecutionPolicy Bypass -File <install>/Encode-Automation.ps1
  hidden  -> CREATE_NO_WINDOW
  visible -> new console window (diagnostic)
Stopping mid-encode is safe by encoder design (only the current file restarts).

Pause (10.4.0) is a true suspend, not a stop: the supervisor writes
encoder-pause.json beside state.json and the ENCODER suspends the
HandBrake process tree in place (NtSuspendProcess), freezing the
encode at its current percent. Resume clears the control file and
the same encode continues — a resume never restarts the encoder
(Dec 7 defect: Resume restarted the encoder and discarded an
in-flight encode at ~48%). Pausing while the encoder is stopped
records the paused state and inhibits auto-start until resume.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path


class EncoderSupervisor:
    def __init__(self, install_dir: Path, encoder_script: Path | None = None,
                 command_override: list[str] | None = None, autostart: bool = True):
        self.install_dir = Path(install_dir)
        self.encoder_script = Path(encoder_script) if encoder_script else self.install_dir / "Encode-Automation.ps1"
        self.command_override = command_override
        self.autostart = autostart
        self._proc: subprocess.Popen | None = None
        self._lock = threading.RLock()
        self.diagnostic = False
        self.paused = self._read_pause_control()
        self.last_started_at: float | None = None
        self.last_error = ""

    # -- pause control file (encoder-pause.json beside state.json) --
    @property
    def pause_control_path(self) -> Path:
        return self.install_dir / "encoder-pause.json"

    def _read_pause_control(self) -> bool:
        try:
            data = json.loads(self.pause_control_path.read_text(encoding="utf-8"))
            return bool(data.get("Paused"))
        except Exception:
            return False

    def _write_pause_control(self, paused: bool) -> None:
        payload = {
            "Paused": bool(paused),
            "RequestedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "RequestedBy": "Convertarr app",
        }
        tmp = self.pause_control_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, self.pause_control_path)

    def _command(self) -> list[str]:
        if self.command_override:
            return list(self.command_override)
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(self.encoder_script)]

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def status(self) -> dict:
        running = self.is_running()
        return {
            "running": running,
            # Paused is truthful whether or not the encoder process
            # is up: a running-but-suspended encode is Paused, and a
            # stopped encoder with the pause switch on stays Paused
            # until resumed (10.4.0 — the old "paused and not
            # running" read made a suspended encode look stopped).
            "paused": self.paused,
            "diagnostic": self.diagnostic,
            "pid": self._proc.pid if (self._proc and running) else None,
            "last_started_at": self.last_started_at,
            "last_error": self.last_error,
            "script": str(self.encoder_script),
            "script_exists": self.encoder_script.exists() or bool(self.command_override),
        }

    def start(self, diagnostic: bool = False) -> dict:
        with self._lock:
            if self.is_running():
                return {"ok": True, "message": "Encoder already running."}
            self.diagnostic = diagnostic
            self.paused = False
            try:
                self._write_pause_control(False)
            except Exception:
                pass
            kwargs: dict = {"cwd": str(self.install_dir)}
            if sys.platform == "win32":
                if diagnostic:
                    kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
                else:
                    kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                    kwargs["stdout"] = subprocess.DEVNULL
                    kwargs["stderr"] = subprocess.DEVNULL
                    kwargs["stdin"] = subprocess.DEVNULL
            else:
                kwargs["stdout"] = subprocess.DEVNULL
                kwargs["stderr"] = subprocess.DEVNULL
                kwargs["stdin"] = subprocess.DEVNULL
                kwargs["start_new_session"] = True
            try:
                self._proc = subprocess.Popen(self._command(), **kwargs)
                self.last_started_at = time.time()
                self.last_error = ""
                return {"ok": True, "message": "Encoder started" + (" (diagnostic window visible)." if diagnostic else " hidden.")}
            except Exception as exc:  # noqa: BLE001 - surfaced to UI
                self.last_error = str(exc)
                return {"ok": False, "message": f"Could not start encoder: {exc}"}

    @staticmethod
    def _tree_kill_command(pid: int, platform: str | None = None) -> list[str] | None:
        """Command that terminates a process AND its children (HandBrake).

        Windows: taskkill /T walks the tree while the parent still exists,
        so no encoder child can orphan. Non-Windows returns None — the
        caller kills the process group instead (start_new_session=True).
        """
        if (platform or sys.platform) == "win32":
            return ["taskkill", "/PID", str(int(pid)), "/T", "/F"]
        return None

    def _terminate_tree(self, proc: subprocess.Popen) -> None:
        cmd = self._tree_kill_command(proc.pid)
        if cmd is not None:
            try:
                subprocess.run(cmd, capture_output=True, timeout=15)
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
                return
            except Exception:
                pass
            proc.kill()
            proc.wait(timeout=5)
            return
        # POSIX: the encoder runs in its own session; signal the group.
        try:
            os.killpg(os.getpgid(proc.pid), 15)  # SIGTERM
        except Exception:
            proc.terminate()
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(os.getpgid(proc.pid), 9)  # SIGKILL
        except Exception:
            proc.kill()
        proc.wait(timeout=5)

    def stop(self, timeout: float = 15.0) -> dict:
        with self._lock:
            # A stop clears the pause switch: the next start must
            # not come up held by a stale pause (10.4.0).
            self.paused = False
            try:
                self._write_pause_control(False)
            except Exception:
                pass
            if not self.is_running():
                self._proc = None
                return {"ok": True, "message": "Encoder already stopped."}
            proc = self._proc
            try:
                # Kill the whole tree: terminate() alone orphans HandBrake
                # (Dec 7 incident). Encoder stops are safe by design — a
                # file mid-encode restarts on the next start.
                self._terminate_tree(proc)
                self._proc = None
                return {"ok": True, "message": "Encoder stopped. A file mid-encode restarts on next start; nothing else is lost."}
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                return {"ok": False, "message": f"Stop failed: {exc}"}

    def restart(self, diagnostic: bool | None = None) -> dict:
        diag = self.diagnostic if diagnostic is None else diagnostic
        self.stop()
        return self.start(diagnostic=diag)

    def open_diagnostic(self) -> dict:
        return self.restart(diagnostic=True)

    def pause(self) -> dict:
        """True pause (10.4.0): write the pause switch; the encoder
        suspends HandBrake in place within one poll (~5s). The
        encoder process is NOT stopped and the encode is NOT
        discarded."""
        with self._lock:
            try:
                self._write_pause_control(True)
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                return {"ok": False, "message": f"Could not write the pause switch: {exc}"}
            self.paused = True
            if self.is_running():
                return {"ok": True, "message": "Paused. The encode suspends in place — resume continues it where it left off."}
            return {"ok": True, "message": "Paused. The encoder stays off until you resume."}

    def resume(self) -> dict:
        """Resume in place (10.4.0): clear the pause switch. A
        running encoder resumes its suspended encode — it is
        never restarted for a resume. Only a stopped encoder is
        started."""
        with self._lock:
            try:
                self._write_pause_control(False)
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                return {"ok": False, "message": f"Could not clear the pause switch: {exc}"}
            self.paused = False
            if self.is_running():
                return {"ok": True, "message": "Resumed. The encode continues where it left off."}
            return self.start(diagnostic=self.diagnostic)
