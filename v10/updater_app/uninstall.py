"""Convertarr uninstaller (Convertarr-Uninstall.exe).

Registered in Control Panel > Programs and Features. One run:
  1. Stops the Convertarr app + encoder process tree.
  2. Removes the "Convertarr v10" logon scheduled task.
  3. Removes the Start Menu shortcut.
  4. Removes program files (Convertarr.exe, app source, the tools
     Convertarr installed, poster cache, build files).
  5. Removes the Programs-and-Features registry entry.
  6. ASKS whether to keep user data (default: keep) — config.json,
     state, logs, decisions, and the encoder script with its
     rollback backup. Media library files are NEVER touched under
     any option: every removal target is asserted to live inside
     the install directory (or the one Start Menu shortcut).

A running exe cannot delete itself on Windows, so when launched
from the install directory the uninstaller copies itself to %TEMP%
and relaunches from there; the temp copy removes the original and
schedules its own deletion.

Exit codes: 0 done, 1 partial (failures listed), 2 aborted.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from registry import load_winreg, remove_registration  # noqa: E402
from updater import Ops, resolve_install, stop_all  # noqa: E402

TASK_NAME = "Convertarr v10"

# User data in the install root: kept unless the user chooses remove.
DATA_FILES = (
    "config.json", "state.json", "queue.json", "pending-retag.json",
    "retag-decisions.json", "encode-automation.log",
    "handbrake-last-run.log",
)
# The encoder script follows the same keep/remove choice (default
# keep — it carries the automation history).
SCRIPT_FILES = ("Encode-Automation.ps1",)


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def plan_uninstall(install_dir: Path, keep_data: bool,
                   start_menu_dir: Path | None = None) -> list[dict]:
    """The full removal plan. Every file/dir target is inside the
    install directory (media safety invariant, asserted in tests)."""
    v10 = install_dir / "v10"
    plan: list[dict] = [
        {"action": "stop_processes"},
        {"action": "remove_task", "task": TASK_NAME},
    ]
    if start_menu_dir is not None:
        plan.append({"action": "remove_file",
                     "path": start_menu_dir / "Convertarr.lnk",
                     "outside_install_ok": True})
    # Program files: always removed.
    for name in ("Convertarr.exe", "Convertarr-Uninstall.exe",
                 "Convertarr.exe.bak-prev", "version.txt",
                 "convertarr.spec", "convertarr_entry.py", "icon.ico",
                 "Build-ConvertarrExe.ps1", "Build-UpdateExe.ps1",
                 "Set-ConvertarrAutoStart.ps1"):
        plan.append({"action": "remove_file", "path": v10 / name})
    for name in ("convertarr_app", "cache", "dist", "build",
                 "updater_app", ".update-staging"):
        plan.append({"action": "remove_dir", "path": v10 / name})
    plan.append({"action": "remove_dir", "path": install_dir / "tools"})
    # App logs/state JSON inside v10 follow the data choice.
    if v10.exists():
        for entry in sorted(v10.iterdir()):
            if entry.is_file() and entry.suffix.lower() in (".log", ".json"):
                plan.append({"action": "remove_file" if not keep_data else "keep",
                             "path": entry})
    # Install-root data + encoder script follow the data choice.
    for name in DATA_FILES + SCRIPT_FILES:
        plan.append({"action": "remove_file" if not keep_data else "keep",
                     "path": install_dir / name})
    for backup in sorted(install_dir.glob("Encode-Automation.ps1.bak-*")):
        plan.append({"action": "remove_file" if not keep_data else "keep",
                     "path": backup})
    plan.append({"action": "remove_registry"})
    if not keep_data:
        plan.append({"action": "remove_dir_if_empty", "path": v10})
        plan.append({"action": "remove_dir_if_empty", "path": install_dir})
    return plan


def execute_plan(plan: list[dict], install_dir: Path, ops: Ops | None = None,
                 reg=None, log=print) -> dict:
    ops = ops or Ops()
    removed, kept, failures = [], [], []
    for step in plan:
        action = step["action"]
        try:
            if action == "stop_processes":
                stop_all(ops, log)
            elif action == "remove_task":
                rc, _ = ops.run(["schtasks", "/Delete", "/TN", step["task"], "/F"],
                                timeout=30)
                (removed if rc == 0 else failures).append(
                    f"scheduled task '{step['task']}'" if rc == 0
                    else f"scheduled task '{step['task']}' (schtasks rc={rc})")
            elif action == "remove_registry":
                reg = reg or load_winreg()
                if remove_registration(reg):
                    removed.append("Programs and Features entry")
                else:
                    kept.append("Programs and Features entry (was not present)")
            elif action == "keep":
                if step["path"].exists():
                    kept.append(str(step["path"]))
            elif action in ("remove_file", "remove_dir", "remove_dir_if_empty"):
                path = step["path"]
                if not step.get("outside_install_ok") and not _under(path, install_dir):
                    raise RuntimeError(f"refusing to touch path outside install dir: {path}")
                if not path.exists():
                    continue
                if action == "remove_file":
                    path.unlink()
                elif action == "remove_dir":
                    shutil.rmtree(path)
                else:
                    try:
                        path.rmdir()
                    except OSError:
                        kept.append(f"{path} (not empty)")
                        continue
                removed.append(str(path))
        except Exception as exc:  # noqa: BLE001 - collect, keep going
            failures.append(f"{step.get('path', action)}: {exc}")
    return {"removed": removed, "kept": kept, "failures": failures}


def run_uninstall(install_dir: Path, keep_data: bool = True,
                  ops: Ops | None = None, reg=None, log=print,
                  start_menu_dir: Path | None = None) -> int:
    if start_menu_dir is None and os.environ.get("APPDATA"):
        start_menu_dir = (Path(os.environ["APPDATA"]) / "Microsoft" / "Windows"
                          / "Start Menu" / "Programs")
    log("Uninstalling Convertarr...")
    log(f"  user data: {'KEPT (settings, state, logs, encoder script)' if keep_data else 'REMOVED'}")
    log("  media library files are never touched.")
    plan = plan_uninstall(install_dir, keep_data, start_menu_dir)
    result = execute_plan(plan, install_dir, ops, reg, log)
    log("\nRemoved:")
    for item in result["removed"]:
        log(f"  - {item}")
    if result["kept"]:
        log("\nKept:")
        for item in result["kept"]:
            log(f"  - {item}")
    if result["failures"]:
        log("\nCould not remove:")
        for item in result["failures"]:
            log(f"  - {item}")
        return 1
    log("\nConvertarr uninstalled.")
    return 0


def _relaunch_from_temp(install_dir: Path, argv: list[str]) -> bool:
    """Copy self to %TEMP% and relaunch so the original can be deleted.

    Returns True when a relaunch happened (caller exits)."""
    if not getattr(sys, "frozen", False):
        return False
    exe = Path(sys.executable)
    if not _under(exe, install_dir):
        return False
    temp_exe = Path(os.environ.get("TEMP", ".")) / "Convertarr-Uninstall-temp.exe"
    shutil.copy2(exe, temp_exe)
    subprocess.Popen([str(temp_exe), "--from-temp",
                      "--install-dir", str(install_dir), *argv])
    return True


def _schedule_self_delete():
    if not getattr(sys, "frozen", False):
        return
    exe = Path(sys.executable)
    subprocess.Popen(
        ["cmd", "/c", f'timeout /t 2 /nobreak >nul & del /f /q "{exe}"'],
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Same locate-from-anywhere as the updater (Patch 6): registry
    # InstallLocation, known paths, then the default — the
    # uninstaller is launched from Programs and Features, not from
    # the install folder.
    install_dir = resolve_install(argv).install_dir
    passthrough = [a for a in argv if a in ("--keep-data", "--remove-data", "--yes")]
    if "--from-temp" not in argv and _relaunch_from_temp(install_dir, passthrough):
        return 0

    if "--remove-data" in argv:
        keep_data = False
    elif "--keep-data" in argv:
        keep_data = True
    elif "--yes" in argv:
        keep_data = True
    else:
        answer = input("Remove Convertarr? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted. Nothing changed.")
            return 2
        answer = input("Keep your Convertarr data (settings, state, logs, "
                       "encoder script)? [Y/n] ").strip().lower()
        keep_data = answer not in ("n", "no")

    code = run_uninstall(install_dir, keep_data=keep_data)
    if "--from-temp" in argv:
        _schedule_self_delete()
    if sys.stdin and sys.stdin.isatty():
        input("\nPress Enter to close...")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
