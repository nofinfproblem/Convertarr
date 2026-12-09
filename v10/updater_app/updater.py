"""Convertarr Setup EXE core (Convertarr-Setup-10.12.1).

What the user double-clicks when an update is available — from
anywhere: Downloads, the desktop, a USB stick. One run:
  0. Locate the install without assuming cwd or the exe's own
     folder: registry InstallLocation first, then known paths,
     then a first-install default (C:\\EncodeAutomation).
  1. Detect the installed version (encoder script + config stamp).
     A first install (nothing located) creates the directories and
     places the payload's encoder script + app instead.
  2. Stop the Convertarr app + encoder process tree cleanly
     (a mid-encode stop is safe: the file restarts next batch).
  3. Apply the encoder patch-in-place (same anchors as
     Update-to-v10.12.1.ps1, PowerShell PARSE check, exactly one
     rollback backup .bak-v10120).
  4. Swap the app source files from the payload.
  5. Place the prebuilt Convertarr.exe + Convertarr-Uninstall.exe
     from the payload (built by Build-SetupExe.ps1 — the real
     update UX: no build step on the user's machine at update time).
  5b. Place the bundled tools (HandBrakeCLI, ffmpeg, ffprobe +
     license texts) into <install>\tools (10.12.1, the one-exe
     release). Rule: a missing tool is placed; a tool Convertarr
     placed earlier (marker file + hash match) is refreshed when
     the bundled version differs; a user-supplied or modified
     tool is left alone.
  6. Refresh the Programs-and-Features registration (DisplayVersion).
  7. Restart the app and verify startup (HTTP 200 on
     http://127.0.0.1:6969/login; the "Convertarr version: 10.12.0"
     log line is reported when seen). A Smart App Control block
     (WinError 4551) on the restart launch never rolls back by
     itself: the updater retries through the Windows shell,
     then asks for a manual double-click start and verifies for
     up to ~2 minutes; rollback happens only if that manual
     start still does not verify.
  8. Clean up staging/temp files; report success or failure with
     the rollback path.

Exit codes: 0 updated (or already current), 1 failed and rolled
back, 2 failed before anything changed / rollback incomplete.

All process/HTTP operations go through an Ops object so the logic
is unit-tested with stubs (tests/test_updater.py,
tests/test_patch6_updater.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from registry import load_winreg, read_install_location, write_registration  # noqa: E402

TO_VERSION = "10.12.1"
FROM_VERSION = "10.12.0"
ENCODER_BACKUP_NAME = "Encode-Automation.ps1.bak-v10120"
EXE_BACKUP_NAME = "Convertarr.exe.bak-prev"
VERIFY_URL = "http://127.0.0.1:6969/login"
PAYLOAD_ENCODER_NAME = "Encode-Automation.ps1"

# Bundled tools (10.12.1): the Setup exe carries HandBrakeCLI,
# ffmpeg and ffprobe in payload/tools so one exe delivers
# everything - no separate tool hunt before the first encode.
# tools-manifest.json (written by Build-SetupExe.ps1) records
# each tool's version + SHA-256. Placement rule:
#   * missing tool            -> placed from the payload
#   * Convertarr-placed tool  -> refreshed when the bundled
#     (marker entry + hash match)   version differs
#   * user-supplied/modified  -> left alone (no marker entry,
#     tool                            or hash differs)
# The marker (.convertarr-tools.json in <install>/tools) is
# written only for tools Convertarr itself placed, so a user's
# own tools are never overwritten by an update.
TOOLS_DIRNAME = "tools"
TOOL_FILES = ("HandBrakeCLI.exe", "ffmpeg.exe", "ffprobe.exe")
TOOLS_MANIFEST_NAME = "tools-manifest.json"
TOOLS_MARKER_NAME = ".convertarr-tools.json"
TOOLS_LICENSES_DIRNAME = "licenses"

# Locate-from-anywhere (Patch 6): the update exe is expected to be
# run from Downloads or wherever the user saved it, so the install
# is found, never assumed from cwd or the exe's own folder.
DEFAULT_INSTALL_DIR = Path(r"C:\EncodeAutomation")
KNOWN_INSTALL_PATHS = (
    Path(r"C:\EncodeAutomation"),
    Path(r"C:\EncodeAutomation\v10"),
)


@dataclass(frozen=True)
class LocateResult:
    """Where the install lives (encoder dir: holds
    Encode-Automation.ps1 + config.json, with v10\\ under it)."""

    install_dir: Path
    source: str  # "explicit" | "registry" | "known-path" | "default-first-install"
    is_first_install: bool = False


def _normalize_candidate(raw, exists) -> Path | None:
    """Validate a candidate install path; return the encoder dir.

    A candidate may name the encoder dir (Encode-Automation.ps1
    present, or v10\\Convertarr.exe under it) or the v10 app dir
    itself (Convertarr.exe present). Anything else — a stale
    registry entry pointing at a deleted or unrelated folder —
    reads as invalid so the caller falls through."""
    if raw is None or not str(raw).strip():
        return None
    candidate = Path(str(raw).strip())
    if exists(candidate / "Encode-Automation.ps1"):
        return candidate
    if exists(candidate / "v10" / "Convertarr.exe"):
        return candidate
    if exists(candidate / "Convertarr.exe"):
        if candidate.name.lower() == "v10":
            return candidate.parent
        return candidate
    return None


def _default_registry_reader():
    return read_install_location()


def locate_install(registry_reader=None, exists=None,
                   known_paths=KNOWN_INSTALL_PATHS,
                   default_dir=DEFAULT_INSTALL_DIR, log=print) -> LocateResult:
    """Find the Convertarr install, in order:

    1. Registry InstallLocation (HKCU Uninstall\\Convertarr),
       validated — a stale/empty entry falls through.
    2. Known-path fallbacks, validated the same way.
    3. First install: the default dir, prompt-free; the caller
       creates it and proceeds as a fresh install.

    registry_reader() -> str | None and exists(Path) -> bool are
    injectable so the logic unit-tests off Windows. cwd and the
    exe's own folder are never consulted."""
    registry_reader = registry_reader or _default_registry_reader
    exists = exists or Path.exists
    try:
        registered = registry_reader()
    except Exception:  # noqa: BLE001 - a broken registry read never blocks the update
        registered = None
    if registered:
        located = _normalize_candidate(registered, exists)
        if located is not None:
            log(f"  install located via registry: {located}")
            return LocateResult(located, "registry")
        log(f"  registry InstallLocation {registered!r} does not look "
            "like a Convertarr install; falling through to known paths")
    for known in known_paths:
        located = _normalize_candidate(known, exists)
        if located is not None:
            log(f"  install located at known path: {located}")
            return LocateResult(located, "known-path")
    default = Path(default_dir)
    log(f"  no existing Convertarr install found; defaulting to "
        f"{default} (first install)")
    return LocateResult(default, "default-first-install", is_first_install=True)


def resolve_install(argv, registry_reader=None, exists=None,
                    known_paths=KNOWN_INSTALL_PATHS,
                    default_dir=DEFAULT_INSTALL_DIR, log=print) -> LocateResult:
    """--install-dir wins when given (explicit user choice); an
    explicit dir with no install markers is a first install there.
    Otherwise locate_install decides."""
    argv = list(argv)
    if "--install-dir" in argv:
        explicit = Path(argv[argv.index("--install-dir") + 1])
        exists_fn = exists or Path.exists
        located = _normalize_candidate(explicit, exists_fn)
        if located is not None:
            log(f"  install located via --install-dir: {located}")
            return LocateResult(located, "explicit")
        log(f"  --install-dir {explicit} has no existing install; "
            "treating as first install there")
        return LocateResult(explicit, "explicit", is_first_install=True)
    return locate_install(registry_reader, exists, known_paths,
                          default_dir, log)


class PatchError(RuntimeError):
    pass


# Smart App Control (Dec 8 live failure): a programmatic launch of
# the new unsigned Convertarr.exe can be blocked with WinError
# 4551 even after the same exe was launched by hand once. A 4551
# at restart is NOT a patch failure — the patched files are good;
# only the automatic start was refused. Rolling back for it
# loops forever (rollback restores the old exe, the next attempt
# blocks again). So on 4551 the updater keeps the patched state,
# asks the user to start Convertarr by hand, and verifies.
SAC_WINERROR = 4551
SAC_MANUAL_LAUNCH_TEXT = (
    "Smart App Control blocked the automatic restart. "
    "Double-click Convertarr.exe (or the Start Menu shortcut) "
    "to start Convertarr 10.12.1, then press Enter here"
)


def is_sac_block(exc: BaseException) -> bool:
    """True when exc is the WinError 4551 Application Control block."""
    if getattr(exc, "winerror", None) == SAC_WINERROR:
        return True
    if getattr(exc, "errno", None) == SAC_WINERROR:
        return True
    return str(SAC_WINERROR) in str(exc)


class Ops:
    """Real process/HTTP operations (stubbed in tests)."""

    def run(self, argv, timeout=60):
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")

    def http_status(self, url, timeout=5):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return resp.status
        except Exception:
            return None

    def start_app(self, exe: Path):
        subprocess.Popen([str(exe)], cwd=str(exe.parent),
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))

    def start_app_shell(self, exe: Path):
        """Launch through the Windows shell (ShellExecute via
        os.startfile, explorer.exe fallback) instead of a direct
        CreateProcess — the shell path is what a double-click
        uses and can clear where a programmatic launch is
        refused."""
        startfile = getattr(os, "startfile", None)
        if startfile is not None:
            startfile(str(exe))
            return
        subprocess.Popen(["explorer.exe", str(exe)],
                         cwd=str(exe.parent))

    def prompt_enter(self, message: str):
        input(message)

    def sleep(self, seconds):
        time.sleep(seconds)


# -- detection ---------------------------------------------------------------

def detect_encoder_version(script_text: str) -> str | None:
    m = re.search(r'\$ScriptVersion\s*=\s*"([^"]+)"', script_text)
    return m.group(1) if m else None


def detect_installed(install_dir: Path) -> dict:
    script = install_dir / "Encode-Automation.ps1"
    version = None
    if script.exists():
        version = detect_encoder_version(
            script.read_text(encoding="utf-8-sig", errors="replace"))
    stamp = None
    config = install_dir / "config.json"
    if config.exists():
        try:
            stamp = (json.loads(config.read_text(encoding="utf-8"))
                     .get("Settings", {}).get("ModeMigration"))
        except Exception:
            stamp = None
    return {
        "encoder_version": version,
        "mode_stamp": stamp,
        "script_exists": script.exists(),
        "config_exists": config.exists(),
        "exe_exists": (install_dir / "v10" / "Convertarr.exe").exists(),
    }


# -- process control -----------------------------------------------------------

def stop_all(ops: Ops, log=print) -> bool:
    """Stop app tree, stray encoder, orphan HandBrake — in that order.

    The app supervisor owns the encoder child, so killing the
    Convertarr.exe tree takes the encoder with it; the stray-encoder
    sweep covers an encoder started by hand; HandBrakeCLI orphans
    are swept last so no encode keeps a file locked.
    """
    steps = [
        ("Convertarr app", ["taskkill", "/IM", "Convertarr.exe", "/T", "/F"]),
        ("encoder (stray)", ["powershell", "-NoProfile", "-Command",
                             "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
                             "Where-Object { $_.CommandLine -like '*Encode-Automation.ps1*' } | "
                             "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"]),
        ("HandBrakeCLI orphans", ["taskkill", "/IM", "HandBrakeCLI.exe", "/F"]),
    ]
    for label, argv in steps:
        rc, _out = ops.run(argv, timeout=30)
        log(f"  stop {label}: {'done' if rc == 0 else 'nothing running'}")
    for _ in range(10):
        rc, out = ops.run(["tasklist", "/FI", "IMAGENAME eq Convertarr.exe"], timeout=15)
        if "Convertarr.exe" not in (out or ""):
            return True
        ops.sleep(1)
    log("  WARNING: Convertarr.exe still listed after stop attempts")
    return False


# -- encoder patch -------------------------------------------------------------

def apply_patches(text: str, patches: list[dict]) -> str:
    """Exact-match patch application; every anchor must occur once."""
    for patch in patches:
        old, new = patch["old"], patch["new"]
        count = text.count(old)
        if count != 1:
            raise PatchError(
                f"{patch['name']}: anchor found {count} times (expected 1)")
        text = text.replace(old, new)
    return text


def parse_check(ops: Ops, script_path: Path) -> bool:
    cmd = ("$e=$null; [void][System.Management.Automation.Language.Parser]"
           f"::ParseFile('{script_path}', [ref]$null, [ref]$e); "
           "if ($e -and $e.Count -gt 0) { $e | ForEach-Object { $_.Message }; exit 1 }")
    rc, _out = ops.run(["powershell", "-NoProfile", "-Command", cmd], timeout=60)
    return rc == 0


# -- payload swap ----------------------------------------------------------------

# static/ rides inside convertarr_app (convertarr_app/static).
APP_PAYLOAD_DIRS = ("convertarr_app",)
APP_PAYLOAD_FILES = ("version.txt",)


def _clear_staging(staging: Path) -> None:
    """Clear the updater's own staging folder (Patch 14).

    A crashed/interrupted update used to leave
    .update-staging/app-backup behind, and the next run's
    copytree died on it (WinError 183: file already
    exists). The staging folder is the updater's own
    scratch space, so every run starts by clearing it.
    """
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)


def swap_app_files(payload_dir: Path, v10_dir: Path, staging: Path) -> None:
    """Back up current app files into staging, then swap in payload."""
    backup = staging / "app-backup"
    backup.mkdir(parents=True, exist_ok=True)
    for name in APP_PAYLOAD_DIRS:
        current = v10_dir / name
        if current.exists():
            # Belt and braces (Patch 14): never copytree onto
            # an existing backup dir, even if staging was
            # not cleared first.
            shutil.rmtree(backup / name, ignore_errors=True)
            shutil.copytree(current, backup / name)
        src = payload_dir / name
        if src.exists():
            if current.exists():
                shutil.rmtree(current)
            shutil.copytree(src, current)
    for name in APP_PAYLOAD_FILES:
        current = v10_dir / name
        if current.exists():
            shutil.copy2(current, backup / name)
        src = payload_dir / name
        if src.exists():
            shutil.copy2(src, current)


def restore_app_files(v10_dir: Path, staging: Path) -> None:
    backup = staging / "app-backup"
    for name in APP_PAYLOAD_DIRS:
        saved = backup / name
        if saved.exists():
            current = v10_dir / name
            if current.exists():
                shutil.rmtree(current)
            shutil.copytree(saved, current)
    for name in APP_PAYLOAD_FILES:
        saved = backup / name
        if saved.exists():
            shutil.copy2(saved, v10_dir / name)


def prune_backups(install_dir: Path, keep_name: str) -> list[str]:
    """Cleanup rule: exactly one encoder rollback backup survives."""
    removed = []
    for old in install_dir.glob("Encode-Automation.ps1.bak-*"):
        if old.name != keep_name:
            old.unlink(missing_ok=True)
            removed.append(old.name)
    return removed


# -- bundled tools -----------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_tools_manifest(payload_dir: Path) -> dict | None:
    """Bundled-tools manifest from the payload, or None when the
    payload carries no tools (a build defect - Build-SetupExe.ps1
    refuses to build that way; the runtime still copes)."""
    manifest_file = payload_dir / TOOLS_DIRNAME / TOOLS_MANIFEST_NAME
    if not manifest_file.exists():
        return None
    try:
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    tools = data.get("tools") if isinstance(data, dict) else None
    return tools if isinstance(tools, dict) else None


def payload_tools_complete(payload_dir: Path) -> bool:
    """True when the payload carries every bundled tool + manifest."""
    if load_tools_manifest(payload_dir) is None:
        return False
    tools_dir = payload_dir / TOOLS_DIRNAME
    return all((tools_dir / name).exists() for name in TOOL_FILES)


def _read_tools_marker(tools_dir: Path) -> dict:
    marker_file = tools_dir / TOOLS_MARKER_NAME
    if not marker_file.exists():
        return {}
    try:
        data = json.loads(marker_file.read_text(encoding="utf-8"))
        tools = data.get("tools") if isinstance(data, dict) else None
        return tools if isinstance(tools, dict) else {}
    except Exception:
        return {}


def place_tools(install_dir: Path, payload_dir: Path, staging: Path,
                log=print, refresh: bool = True) -> dict:
    """Place/refresh the bundled tools per the marker rule.

    Records every change under staging (tools-backup/ +
    tools-record.json) so _rollback can restore the exact prior
    state. refresh=False places only missing tools (the
    already-current repair path, where the app is left running).
    Raises PatchError when a copy or its hash verification fails.
    """
    manifest = load_tools_manifest(payload_dir)
    record = {"placed": [], "refreshed": [], "left_alone": [],
              "marker_existed": False}
    if manifest is None:
        log("  WARNING: payload carries no bundled tools; "
            "tool placement skipped")
        return record
    src_dir = payload_dir / TOOLS_DIRNAME
    tools_dir = install_dir / TOOLS_DIRNAME
    tools_dir.mkdir(parents=True, exist_ok=True)
    backup_dir = staging / "tools-backup"
    marker = _read_tools_marker(tools_dir)
    record["marker_existed"] = (tools_dir / TOOLS_MARKER_NAME).exists()
    new_marker = {}
    for name in TOOL_FILES:
        info = manifest.get(name) or {}
        bundled_version = str(info.get("version") or "")
        bundled_sha = str(info.get("sha256") or "")
        src = src_dir / name
        dest = tools_dir / name
        if not src.exists():
            log(f"  WARNING: bundled {name} missing from payload; skipped")
            continue
        if not dest.exists():
            shutil.copy2(src, dest)
            if bundled_sha and _sha256_file(dest) != bundled_sha:
                raise PatchError(f"bundled {name} failed hash verification after copy")
            record["placed"].append(name)
            new_marker[name] = {"version": bundled_version, "sha256": bundled_sha}
            log(f"  tools: placed {name} {bundled_version}".rstrip())
            continue
        placed_entry = marker.get(name)
        convertarr_placed = (
            isinstance(placed_entry, dict)
            and str(placed_entry.get("sha256") or "") == _sha256_file(dest))
        if not convertarr_placed:
            record["left_alone"].append(name)
            log(f"  tools: leaving your {name} in place (not placed by Convertarr)")
            continue
        if str(placed_entry.get("version") or "") == bundled_version or not refresh:
            new_marker[name] = {"version": bundled_version,
                                "sha256": str(placed_entry.get("sha256") or "")}
            log(f"  tools: {name} {bundled_version} already current".rstrip())
            continue
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dest, backup_dir / name)
        shutil.copy2(src, dest)
        if bundled_sha and _sha256_file(dest) != bundled_sha:
            raise PatchError(f"bundled {name} failed hash verification after copy")
        record["refreshed"].append(name)
        new_marker[name] = {"version": bundled_version, "sha256": bundled_sha}
        log(f"  tools: refreshed {name} to {bundled_version}".rstrip())
    # License texts ride with the tools and always refresh.
    src_licenses = src_dir / TOOLS_LICENSES_DIRNAME
    if src_licenses.is_dir():
        dest_licenses = tools_dir / TOOLS_LICENSES_DIRNAME
        dest_licenses.mkdir(parents=True, exist_ok=True)
        for lic in sorted(src_licenses.iterdir()):
            if lic.is_file():
                shutil.copy2(lic, dest_licenses / lic.name)
    if record["marker_existed"]:
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(tools_dir / TOOLS_MARKER_NAME,
                     backup_dir / TOOLS_MARKER_NAME)
    (tools_dir / TOOLS_MARKER_NAME).write_text(
        json.dumps({"placed_by": f"Convertarr {TO_VERSION}",
                    "tools": new_marker}, indent=2) + "\n",
        encoding="utf-8")
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "tools-record.json").write_text(
        json.dumps(record), encoding="utf-8")
    return record


def restore_tools(install_dir: Path, staging: Path, log=print) -> None:
    """Undo place_tools: refreshed tools come back from backup,
    newly placed tools are removed, the prior marker (or its
    absence) is restored."""
    record_file = staging / "tools-record.json"
    if not record_file.exists():
        return
    try:
        record = json.loads(record_file.read_text(encoding="utf-8"))
    except Exception:
        return
    tools_dir = install_dir / TOOLS_DIRNAME
    backup_dir = staging / "tools-backup"
    for name in record.get("refreshed", []):
        saved = backup_dir / name
        if saved.exists():
            shutil.copy2(saved, tools_dir / name)
            log(f"  rollback: restored {name}")
    for name in record.get("placed", []):
        (tools_dir / name).unlink(missing_ok=True)
        log(f"  rollback: removed placed {name}")
    marker_file = tools_dir / TOOLS_MARKER_NAME
    saved_marker = backup_dir / TOOLS_MARKER_NAME
    if record.get("marker_existed") and saved_marker.exists():
        shutil.copy2(saved_marker, marker_file)
    elif not record.get("marker_existed"):
        marker_file.unlink(missing_ok=True)


# -- verification ------------------------------------------------------------------

def verify_startup(ops: Ops, install_dir: Path, log=print,
                   attempts=30) -> bool:
    """HTTP 200 on the login page is the hard gate; the encoder's
    version line in the log is reported when seen."""
    for _ in range(attempts):
        if ops.http_status(VERIFY_URL) == 200:
            log("  verify: http://127.0.0.1:6969/login answers 200")
            log_file = install_dir / "encode-automation.log"
            if log_file.exists():
                tail = log_file.read_text(encoding="utf-8", errors="replace")[-20000:]
                if f"Convertarr version: {TO_VERSION}" in tail:
                    log(f"  verify: encoder startup line reads {TO_VERSION}")
                else:
                    log("  verify: encoder version line not in log yet "
                        "(encoder starts with the app; check the log)")
            return True
        ops.sleep(1)
    log("  verify: app did not answer on 127.0.0.1:6969")
    return False


def start_and_verify(ops: Ops, exe: Path, install_dir: Path,
                     log=print) -> bool:
    """Start the app and verify startup, Smart-App-Control aware.

    Direct launch first. On WinError 4551 (Application Control
    blocked the file) retry through the Windows shell. If the
    shell launch is blocked too, do NOT fail: keep the patched
    state, print the manual-launch instructions, wait for Enter,
    then poll verification for up to ~2 minutes. Only a failed
    verification after that manual attempt raises PatchError
    (with the 4551 cause named) and lets the caller roll back.
    A non-4551 launch error propagates unchanged."""
    try:
        ops.start_app(exe)
    except OSError as exc:
        if not is_sac_block(exc):
            raise
        log(f"  automatic restart blocked (WinError {SAC_WINERROR}: "
            "An Application Control policy has blocked this file); "
            "retrying through the Windows shell...")
        try:
            ops.start_app_shell(exe)
        except OSError as shell_exc:
            if not is_sac_block(shell_exc):
                raise
            log(f"  {SAC_MANUAL_LAUNCH_TEXT}")
            ops.prompt_enter(
                f"  {SAC_MANUAL_LAUNCH_TEXT} ")
            if verify_startup(ops, install_dir, log, attempts=120):
                log("  manual start verified; continuing the update")
                return True
            raise PatchError(
                f"startup verification failed after the manual start "
                f"(automatic restart was blocked by Smart App "
                f"Control, WinError {SAC_WINERROR})")
        log("  shell launch accepted; verifying startup...")
    if not verify_startup(ops, install_dir, log):
        raise PatchError("startup verification failed")
    return True


# -- orchestration -------------------------------------------------------------------

def _load_patches(payload_dir: Path, log) -> list[dict] | None:
    """The encoder patch list from the payload, or None (with the
    reason logged) when the payload is missing or still carries
    the placeholder payload state — an incomplete payload must
    never stamp a new version onto an unpatched encoder."""
    patches_file = payload_dir / "patches.json"
    if not patches_file.exists():
        log(f"  ERROR: patch payload missing: {patches_file}. Nothing changed.")
        return None
    data = json.loads(patches_file.read_text(encoding="utf-8"))
    if data.get("payload_state") != "complete":
        log("  ERROR: patch payload is incomplete "
            f"(payload_state={data.get('payload_state')!r}). Nothing changed.")
        log("  Regenerate it from the encoder masters: "
            "python updater_app/make_patches.py "
            "Encode-Automation-v10.12.0.ps1 Encode-Automation-v10.12.1.ps1")
        return None
    return data["patches"]


def run_update(install_dir: Path, payload_dir: Path, ops: Ops | None = None,
               reg=None, log=print, first_install: bool = False) -> int:
    ops = ops or Ops()
    v10_dir = install_dir / "v10"
    script = install_dir / "Encode-Automation.ps1"
    exe = v10_dir / "Convertarr.exe"
    uninstall_exe = v10_dir / "Convertarr-Uninstall.exe"
    staging = v10_dir / ".update-staging"

    log(f"Convertarr Setup {TO_VERSION} (install / update)")
    if first_install:
        return _fresh_install(install_dir, payload_dir, ops, reg, log)
    info = detect_installed(install_dir)
    log(f"  installed encoder: {info['encoder_version'] or 'not found'}")
    if not info["script_exists"] or not info["config_exists"]:
        log(f"  ERROR: no Convertarr install found at {install_dir}")
        return 2
    if info["encoder_version"] == TO_VERSION and info["exe_exists"]:
        log(f"  already at {TO_VERSION} — refreshing registration "
            "and placing any missing bundled tools")
        try:
            _clear_staging(staging)
            place_tools(install_dir, payload_dir, staging, log,
                        refresh=False)
        except Exception as exc:  # noqa: BLE001 - repair must not break a working install
            log(f"  WARNING: tool repair skipped ({exc})")
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        _register(reg, install_dir, uninstall_exe, exe, log)
        return 0
    if info["encoder_version"] != FROM_VERSION:
        log(f"  ERROR: expected encoder {FROM_VERSION}, found "
            f"{info['encoder_version']!r}. Nothing changed.")
        log(f"  Use Update-to-v{TO_VERSION}.ps1 (fallback) or check the install.")
        return 2

    patches = _load_patches(payload_dir, log)
    if patches is None:
        return 2

    log("Stopping Convertarr (a mid-encode stop is safe; the file restarts)...")
    if not stop_all(ops, log):
        log("  ERROR: could not stop Convertarr. Nothing changed.")
        return 2

    encoder_backup = install_dir / ENCODER_BACKUP_NAME
    exe_backup = v10_dir / EXE_BACKUP_NAME
    staged = False
    try:
        _clear_staging(staging)
        staged = True
        shutil.copy2(script, encoder_backup)
        if exe.exists():
            shutil.copy2(exe, exe_backup)
        log(f"  rollback backup: {encoder_backup}")

        text = script.read_text(encoding="utf-8-sig")
        patched = apply_patches(text, patches)
        tmp_script = staging / "Encode-Automation.patched.ps1"
        tmp_script.write_text(patched, encoding="utf-8")
        if not parse_check(ops, tmp_script):
            raise PatchError("patched encoder failed the PowerShell parse check")
        shutil.copy2(tmp_script, script)
        log(f"  encoder patched to {TO_VERSION} (parse OK)")

        swap_app_files(payload_dir, v10_dir, staging)
        shutil.copy2(payload_dir / "Convertarr.exe", exe)
        shutil.copy2(payload_dir / "Convertarr-Uninstall.exe", uninstall_exe)
        log("  app files + Convertarr.exe updated")

        place_tools(install_dir, payload_dir, staging, log)

        _register(reg, install_dir, uninstall_exe, exe, log)

        log("Restarting Convertarr...")
        start_and_verify(ops, exe, install_dir, log)
    except Exception as exc:  # noqa: BLE001 - rollback path
        log(f"  ERROR: {exc}")
        ok = _rollback(install_dir, v10_dir, staging, encoder_backup,
                       exe_backup, ops, log)
        if staged:
            shutil.rmtree(staging, ignore_errors=True)
        return 1 if ok else 2

    removed = prune_backups(install_dir, ENCODER_BACKUP_NAME)
    for name in removed:
        log(f"  cleanup: removed older rollback backup {name}")
    shutil.rmtree(staging, ignore_errors=True)
    log(f"Updated to Convertarr {TO_VERSION}.")
    log(f"  rollback if needed: restore {encoder_backup} over "
        "Encode-Automation.ps1 and Convertarr.exe.bak-prev over "
        "v10\\Convertarr.exe, then restart Convertarr.")
    return 0


def _fresh_install(install_dir: Path, payload_dir: Path, ops: Ops,
                   reg, log) -> int:
    """First install at the located/defaulted dir: create the
    directories, place the payload encoder script (the encoder
    seeds config.json from its built-in defaults on first run),
    swap in the app, register, start, verify."""
    v10_dir = install_dir / "v10"
    script = install_dir / "Encode-Automation.ps1"
    exe = v10_dir / "Convertarr.exe"
    uninstall_exe = v10_dir / "Convertarr-Uninstall.exe"
    staging = v10_dir / ".update-staging"
    payload_encoder = payload_dir / PAYLOAD_ENCODER_NAME
    log(f"  first install at {install_dir}")
    if not payload_encoder.exists():
        log(f"  ERROR: payload carries no {PAYLOAD_ENCODER_NAME}; "
            "a first install needs the full encoder script. "
            "Rebuild the Setup exe with the 10.12.1 encoder master "
            "in the payload (Build-SetupExe.ps1). Nothing installed.")
        return 2
    patches = _load_patches(payload_dir, log)
    if patches is None:
        return 2
    if not payload_tools_complete(payload_dir):
        log("  ERROR: payload carries no complete bundled tools "
            "(HandBrakeCLI/ffmpeg/ffprobe). A first install needs "
            "them - one exe delivers all. Rebuild the Setup exe "
            "(Build-SetupExe.ps1). Nothing installed.")
        return 2
    try:
        install_dir.mkdir(parents=True, exist_ok=True)
        v10_dir.mkdir(parents=True, exist_ok=True)
        _clear_staging(staging)
        shutil.copy2(payload_encoder, script)
        if not parse_check(ops, script):
            raise PatchError("payload encoder failed the PowerShell parse check")
        version = detect_encoder_version(
            script.read_text(encoding="utf-8-sig", errors="replace"))
        if version != TO_VERSION:
            raise PatchError(
                f"payload encoder is {version!r}, expected {TO_VERSION}")
        log(f"  encoder {TO_VERSION} placed (parse OK; config.json "
            "seeds itself on first run)")
        swap_app_files(payload_dir, v10_dir, staging)
        shutil.copy2(payload_dir / "Convertarr.exe", exe)
        shutil.copy2(payload_dir / "Convertarr-Uninstall.exe", uninstall_exe)
        log("  app files + Convertarr.exe installed")
        place_tools(install_dir, payload_dir, staging, log)
        _register(reg, install_dir, uninstall_exe, exe, log)
        log("Starting Convertarr...")
        start_and_verify(ops, exe, install_dir, log)
    except Exception as exc:  # noqa: BLE001 - report, leave files for inspection
        log(f"  ERROR: {exc}")
        shutil.rmtree(staging, ignore_errors=True)
        log("  first install did not complete; the placed files were "
            f"left at {install_dir} for inspection (nothing pre-existing "
            "was overwritten).")
        return 1
    shutil.rmtree(staging, ignore_errors=True)
    log(f"Installed Convertarr {TO_VERSION} at {install_dir}.")
    return 0


def _register(reg, install_dir, uninstall_exe, exe, log):
    try:
        reg = reg or load_winreg()
        estimated = None
        if exe.exists():
            estimated = max(1, exe.stat().st_size // 1024)
        write_registration(reg, install_dir, TO_VERSION, uninstall_exe, exe,
                           estimated)
        log(f"  registered in Programs and Features (Convertarr {TO_VERSION})")
    except Exception as exc:  # noqa: BLE001 - warn, never fail the update
        log(f"  WARNING: Programs-and-Features registration failed: {exc}")


def _rollback(install_dir, v10_dir, staging, encoder_backup, exe_backup,
              ops, log) -> bool:
    try:
        log("Rolling back...")
        stop_all(ops, log)
        if encoder_backup.exists():
            shutil.copy2(encoder_backup, install_dir / "Encode-Automation.ps1")
        if exe_backup.exists():
            shutil.copy2(exe_backup, v10_dir / "Convertarr.exe")
        restore_app_files(v10_dir, staging)
        restore_tools(install_dir, staging, log)
        exe = v10_dir / "Convertarr.exe"
        if exe.exists():
            try:
                ops.start_app(exe)
            except OSError:
                # The restored exe is the previously-running one;
                # if a policy still refuses the direct launch,
                # the shell path is the same one a double-click
                # uses. Files are already restored either way —
                # a refused relaunch never makes the rollback
                # itself incomplete.
                try:
                    ops.start_app_shell(exe)
                except OSError:
                    log("  rollback files restored; start Convertarr "
                        "manually (double-click Convertarr.exe or "
                        "the Start Menu shortcut).")
        log(f"  rolled back. Backups kept: {encoder_backup}, {exe_backup}")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"  ROLLBACK INCOMPLETE: {exc}")
        log(f"  manual rollback: copy {encoder_backup} over "
            "Encode-Automation.ps1 and Convertarr.exe.bak-prev over "
            "v10\\Convertarr.exe, then start Convertarr.")
        return False


def payload_dir() -> Path:
    """Payload location: PyInstaller bundle, or beside this source."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass) / "payload"
    return Path(__file__).resolve().parent / "payload"


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    located = resolve_install(argv)
    code = run_update(located.install_dir, payload_dir(),
                      first_install=located.is_first_install)
    if sys.stdin and sys.stdin.isatty():
        input("\nPress Enter to close...")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
