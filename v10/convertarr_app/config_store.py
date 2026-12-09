"""Convertarr config.json access (ConfigVersion 1).

The encoder (Encode-Automation.ps1 v9.0.11) owns the schema:
  {"ConfigVersion": 1, "Settings": {66 ordinary settings}, "Secrets": {5 DPAPI values}}

Working-file settings are stored as leaf names and resolved against the
install folder. Secrets are Windows DPAPI (per-user) ciphertext produced by
PowerShell ConvertTo/ConvertFrom-SecureString with no key. This module never
logs secret values.
"""
from __future__ import annotations

import base64
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

SETTING_NAMES = [
    "WatchFolders", "OutputFolder", "LocalTempFolder", "Mode",
    "LoopIntervalSeconds", "StartupDriveWaitMinutes", "StabilityMinutes",
    "MaxRetries", "HandBrakeTimeoutHours", "DigestHour", "DigestMinute",
    "StatusHour", "StatusMinute", "BaselineLibraryOnFirstRun",
    "BaselineAgeDays", "EnableDecodeCheck", "DurationToleranceSeconds",
    "MinOutputSizeRatio", "MinOutputSizeMB", "MediaExtensions",
    "HandBrakeCLI", "FFprobe", "FFmpeg", "LogFile", "StateFile",
    "HandBrakeLog", "LogMaxSizeMB", "PendingReTagFile",
    "DeclinedReTagFile", "RetagDecisionsFile", "ReTagHelperLock",
    "ReTagHelperScript", "PromptWindowEnabled", "EnableArrUnmonitor", "SonarrUrl", "RadarrUrl",
    "ArrApiTimeoutSeconds", "RecentEpisodePriorityDays",
    "EnableReplaceDeletes", "DeleteRetryIntervalMinutes",
    "DeleteRetryWindowHours", "EmbyUrl", "AllowDeleteWithoutEmbyCheck",
    "SabnzbdUrl", "IgnoreListFile", "SmtpServer", "SmtpPort",
    "SmtpUseSsl", "SmtpUser", "EmailFrom", "EmailTo", "NotifyOnIdle",
    "NotifyNeedsAttentionDigest", "AttentionHour", "AttentionMinute",
    "NotifyFlagImmediate", "NotifyRetagImmediate", "NotifyDailyStatus",
    "NotifyCompliantDigest", "NotifyFlagDigest", "ArrAuditInDigest",
    "VideoQuality", "VideoPreset", "VideoProfile", "AudioLanguage",
    "SubtitleLanguage", "KeepSurroundTrack",
]
SECRET_NAMES = ["SonarrApiKey", "RadarrApiKey", "EmbyApiKey", "SabnzbdApiKey", "SmtpPassword"]
LEAF_PATH_NAMES = {
    "LocalTempFolder", "LogFile", "StateFile", "HandBrakeLog", "PendingReTagFile",
    "DeclinedReTagFile", "RetagDecisionsFile", "ReTagHelperLock", "ReTagHelperScript",
    "IgnoreListFile",
}

# Defaults mirror the v9.0.11 settings block (used only when config.json is absent).
DEFAULTS = {
    "WatchFolders": [r"M:\Movies", r"M:\TV"],
    "OutputFolder": r"M:\Converted", "LocalTempFolder": "temp", "Mode": "Replace",
    "LoopIntervalSeconds": 90, "StartupDriveWaitMinutes": 10, "StabilityMinutes": 1,
    "MaxRetries": 3, "HandBrakeTimeoutHours": 8, "DigestHour": 6, "DigestMinute": 30,
    "StatusHour": 7, "StatusMinute": 0, "BaselineLibraryOnFirstRun": True,
    "BaselineAgeDays": 0, "EnableDecodeCheck": False, "DurationToleranceSeconds": 5,
    "MinOutputSizeRatio": 0.01, "MinOutputSizeMB": 1,
    "MediaExtensions": [".mkv", ".mp4", ".m4v", ".avi", ".divx", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts", ".vob"],
    "HandBrakeCLI": "HandBrakeCLI", "FFprobe": "ffprobe", "FFmpeg": "ffmpeg",
    "LogFile": "encode-automation.log", "StateFile": "state.json",
    "HandBrakeLog": "handbrake-last-run.log", "LogMaxSizeMB": 10,
    "PendingReTagFile": "pending-retag.json", "DeclinedReTagFile": "declined-retag.json",
    "RetagDecisionsFile": "retag-decisions.json", "ReTagHelperLock": "retag-helper.lock",
    "ReTagHelperScript": "Confirm-ReTag.ps1",
    # Fresh v10 installs: the GUI replaces the console prompt, so off.
    # Pre-existing configs without the key keep the encoder's standalone
    # default (on) until the user flips it — see FALLBACK_OVERRIDES.
    "PromptWindowEnabled": False, "EnableArrUnmonitor": False,
    "SonarrUrl": "http://localhost:8989", "RadarrUrl": "http://localhost:7878",
    "ArrApiTimeoutSeconds": 30, "RecentEpisodePriorityDays": 7,
    "EnableReplaceDeletes": True, "DeleteRetryIntervalMinutes": 10,
    "DeleteRetryWindowHours": 3, "EmbyUrl": "http://localhost:8096",
    "AllowDeleteWithoutEmbyCheck": False, "SabnzbdUrl": "http://localhost:8080",
    "IgnoreListFile": "ignore-list.json", "SmtpServer": "smtp.example.com",
    "SmtpPort": 587, "SmtpUseSsl": True, "SmtpUser": "you@example.com",
    "EmailFrom": "you@example.com", "EmailTo": "you@example.com",
    "NotifyOnIdle": False, "NotifyNeedsAttentionDigest": True,
    "AttentionHour": 6, "AttentionMinute": 15, "NotifyFlagImmediate": True,
    "NotifyRetagImmediate": True, "NotifyDailyStatus": False,
    "NotifyCompliantDigest": False, "NotifyFlagDigest": False,
    "ArrAuditInDigest": True, "VideoQuality": 25, "VideoPreset": "fast",
    "VideoProfile": "main", "AudioLanguage": "eng", "SubtitleLanguage": "eng",
    "KeepSurroundTrack": True,
}

STUB_PREFIX = "STUB-DPAPI:"

# Test/CI seam: when set to "1", protect_secret uses the reversible
# stub below even on Windows. GitHub's Windows runners do not
# reliably provide a loaded per-user DPAPI profile, so CI sets
# this for the bulk of the suite; tests/test_dpapi.py still
# exercises the real DPAPI round-trip (skipping cleanly only
# when the environment genuinely cannot do DPAPI). Production
# never sets this variable, so shipped behavior is unchanged.
STUB_ENV_VAR = "CONVERTARR_TEST_DPAPI_STUB"

# Display fallback for keys absent from a pre-existing config.json. The
# encoder's standalone default for the console prompt is ON; the app must
# not silently flip an existing install's behavior, so an absent key
# reads as True here until the user toggles it in Config.
FALLBACK_OVERRIDES = {"PromptWindowEnabled": True}


def _powershell_dpapi(plain_or_cipher: str, protect: bool) -> str:
    """DPAPI via PowerShell SecureString (Windows only).

    The value travels over stdin as UTF-8 bytes (never on the
    command line). Primary path is ConvertTo/From-SecureString —
    the exact format the encoder writes. If the SecureString
    cmdlets fail (seen on CI runners without a fully loaded user
    profile), fall back to ProtectedData with CurrentUser scope
    over the UTF-16LE bytes: that is the same DPAPI blob the
    SecureString cmdlets produce/consume, so values stay
    interchangeable with the encoder either way.
    """
    read_stdin = (
        "$ErrorActionPreference='Stop';"
        "$ms=New-Object System.IO.MemoryStream;"
        "[Console]::OpenStandardInput().CopyTo($ms);"
        "$v=[System.Text.Encoding]::UTF8.GetString($ms.ToArray());"
    )
    if protect:
        script = read_stdin + (
            "try{$s=ConvertTo-SecureString $v -AsPlainText -Force;"
            "ConvertFrom-SecureString $s}"
            "catch{Add-Type -AssemblyName System.Security;"
            "$b=[System.Text.Encoding]::Unicode.GetBytes($v);"
            "$p=[System.Security.Cryptography.ProtectedData]::Protect("
            "$b,$null,[System.Security.Cryptography.DataProtectionScope]::CurrentUser);"
            "-join ($p|ForEach-Object{$_.ToString('x2')})}"
        )
    else:
        script = read_stdin + (
            "$v=$v.Trim();"
            "try{$s=ConvertTo-SecureString $v;"
            "(New-Object System.Net.NetworkCredential('',$s)).Password}"
            "catch{Add-Type -AssemblyName System.Security;"
            "$b=New-Object byte[] ($v.Length/2);"
            "for($i=0;$i -lt $b.Length;$i++)"
            "{$b[$i]=[Convert]::ToByte($v.Substring($i*2,2),16)};"
            "$p=[System.Security.Cryptography.ProtectedData]::Unprotect("
            "$b,$null,[System.Security.Cryptography.DataProtectionScope]::CurrentUser);"
            "[System.Text.Encoding]::Unicode.GetString($p)}"
        )
    last_error: Exception | None = None
    for exe in ("powershell", "pwsh"):
        try:
            proc = subprocess.run(
                [exe, "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-Command", script],
                input=plain_or_cipher.encode("utf-8"), capture_output=True,
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except FileNotFoundError as exc:  # powershell missing: try pwsh
            last_error = exc
            continue
        if proc.returncode != 0:
            # stderr carries the PowerShell error, never the secret
            # (the value only ever travels over stdin).
            detail = proc.stderr.decode("utf-8", "replace").strip()[:500]
            raise RuntimeError(
                f"DPAPI operation failed ({exe} exit {proc.returncode}): {detail}")
        out = proc.stdout.decode("utf-8", "replace")
        return out.strip() if protect else out.rstrip("\r\n")
    raise RuntimeError(f"DPAPI operation failed: no PowerShell found ({last_error})")


def _stub_enabled() -> bool:
    return os.environ.get(STUB_ENV_VAR) == "1"


def protect_secret(plain: str) -> str:
    if not plain:
        return ""
    if sys.platform == "win32" and not _stub_enabled():
        return _powershell_dpapi(plain, protect=True)
    # Non-Windows seam (and CI via STUB_ENV_VAR): reversible stub,
    # clearly marked. Never used on a production Windows install.
    return STUB_PREFIX + base64.b64encode(plain.encode("utf-8")).decode("ascii")


def unprotect_secret(cipher: str) -> str:
    if not cipher:
        return ""
    if cipher.startswith(STUB_PREFIX):
        return base64.b64decode(cipher[len(STUB_PREFIX):]).decode("utf-8")
    if sys.platform == "win32":
        return _powershell_dpapi(cipher, protect=False)
    raise RuntimeError("DPAPI ciphertext cannot be decrypted on this platform")


class ConfigStore:
    def __init__(self, install_dir: Path):
        self.install_dir = Path(install_dir)
        self.path = self.install_dir / "config.json"
        self._lock = threading.RLock()
        self._secret_cache: dict[str, str] = {}
        self._cfg_cache: tuple | None = None  # ((mtime_ns, size), cfg)

    def _cfg_sig(self):
        try:
            st = os.stat(self.path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    # -- paths ---------------------------------------------------------
    def resolve(self, name: str, value):
        if name in LEAF_PATH_NAMES and isinstance(value, str) and value:
            p = Path(value)
            if not p.is_absolute():
                return str(self.install_dir / value)
            return value
        return value

    def to_leaf(self, name: str, value):
        if name in LEAF_PATH_NAMES and isinstance(value, str) and value:
            p = Path(value)
            try:
                if p.is_absolute() and p.parent == self.install_dir:
                    return p.name
            except Exception:
                pass
        return value

    # -- load / save ---------------------------------------------------
    def load_raw(self) -> dict:
        with self._lock:
            sig = self._cfg_sig()
            if sig is not None and self._cfg_cache is not None and self._cfg_cache[0] == sig:
                return copy.deepcopy(self._cfg_cache[1])
            cfg = self._load_raw_uncached()
            self._cfg_cache = (self._cfg_sig(), copy.deepcopy(cfg))
            return cfg

    def _load_raw_uncached(self) -> dict:
        with self._lock:
            if not self.path.exists():
                cfg = {"ConfigVersion": 1,
                       "Settings": {k: DEFAULTS[k] for k in SETTING_NAMES},
                       "Secrets": {k: "" for k in SECRET_NAMES}}
                self._save_raw(cfg)
                return cfg
            try:
                cfg = json.loads(self.path.read_text(encoding="utf-8-sig"))
                if not isinstance(cfg, dict):
                    raise ValueError("config root is not an object")
            except Exception:
                aside = self.path.with_name(f"config.json.corrupt-{os.getpid()}")
                try:
                    shutil.move(str(self.path), str(aside))
                except Exception:
                    pass
                cfg = {"ConfigVersion": 1,
                       "Settings": {k: DEFAULTS[k] for k in SETTING_NAMES},
                       "Secrets": {k: "" for k in SECRET_NAMES}}
                self._save_raw(cfg)
            cfg.setdefault("ConfigVersion", 1)
            cfg.setdefault("Settings", {})
            cfg.setdefault("Secrets", {})
            return cfg

    def _save_raw(self, cfg: dict) -> None:
        self.install_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.install_dir), prefix="config.json.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        self._cfg_cache = (self._cfg_sig(), copy.deepcopy(cfg))

    def settings(self) -> dict:
        cfg = self.load_raw()
        out = {}
        stored = cfg.get("Settings") or {}
        for name in SETTING_NAMES:
            out[name] = stored.get(name, FALLBACK_OVERRIDES.get(name, DEFAULTS[name]))
        return out

    def resolved(self, name: str):
        return self.resolve(name, self.settings().get(name, DEFAULTS.get(name)))

    def path_for(self, name: str) -> Path:
        return Path(str(self.resolved(name)))

    # -- bundled tools (10.12.1) ------------------------------------
    # The Setup exe installs HandBrakeCLI/ffmpeg/ffprobe into
    # <install>/tools. A bare tool name in config resolves there
    # first (mirrors the encoder's Resolve-ToolPath), then PATH;
    # a value carrying a directory part is the user's explicit
    # choice and is used as-is.
    def resolve_tool(self, name: str) -> str:
        value = str(self.settings().get(name) or DEFAULTS.get(name) or "")
        if not value:
            return value
        if "/" in value or "\\" in value or Path(value).is_absolute():
            return value
        leaf = value if value.lower().endswith(".exe") else value + ".exe"
        bundled = self.install_dir / "tools" / leaf
        if bundled.exists():
            return str(bundled)
        return value

    def tools_status(self) -> dict:
        """Per-tool resolution facts for First-Run/Config display."""
        out = {}
        for name in ("HandBrakeCLI", "FFprobe", "FFmpeg"):
            resolved = self.resolve_tool(name)
            bundled = (self.install_dir / "tools" /
                       (Path(resolved).name if resolved else "")).exists() \
                and str(self.install_dir / "tools") in resolved
            found = Path(resolved).exists() or bool(shutil.which(resolved))
            out[name] = {"resolved": resolved, "bundled": bool(bundled),
                         "found": bool(found)}
        return out

    def secret(self, name: str) -> str:
        if name in self._secret_cache:
            return self._secret_cache[name]
        cfg = self.load_raw()
        cipher = str((cfg.get("Secrets") or {}).get(name) or "")
        if not cipher:
            return ""
        try:
            plain = unprotect_secret(cipher)
        except Exception:
            return ""
        self._secret_cache[name] = plain
        return plain

    def secret_is_set(self, name: str) -> bool:
        cfg = self.load_raw()
        return bool(str((cfg.get("Secrets") or {}).get(name) or ""))

    def save(self, new_settings: dict, new_secrets: dict | None = None) -> dict:
        """Validate + persist. new_secrets: name->plaintext (only changed ones). Returns summary."""
        with self._lock:
            cfg = self.load_raw()
            # backup before write (encoder migration pattern)
            if self.path.exists():
                import datetime
                stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
                try:
                    shutil.copy2(self.path, self.path.with_name(f"config.json.bak-gui-{stamp}"))
                except Exception:
                    pass
            stored = dict(cfg.get("Settings") or {})
            changed = []
            for name, value in (new_settings or {}).items():
                if name not in SETTING_NAMES:
                    continue
                coerced = self._coerce(name, value)
                leaf = self.to_leaf(name, coerced)
                if stored.get(name, DEFAULTS[name]) != leaf:
                    changed.append(name)
                stored[name] = leaf
            cfg["Settings"] = stored
            secrets = dict(cfg.get("Secrets") or {})
            secret_changed = []
            for name, plain in (new_secrets or {}).items():
                if name not in SECRET_NAMES:
                    continue
                if plain is None:
                    continue
                secrets[name] = protect_secret(str(plain))
                self._secret_cache[name] = str(plain)
                secret_changed.append(name)
            cfg["Secrets"] = secrets
            cfg["ConfigVersion"] = int(cfg.get("ConfigVersion") or 1)
            self._save_raw(cfg)
            return {"changed": changed, "secrets_changed": secret_changed}

    @staticmethod
    def _coerce(name: str, value):
        default = DEFAULTS[name]
        if isinstance(default, bool):
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if isinstance(default, int):
            return int(float(value)) if isinstance(value, str) and value.strip() else int(value)
        if isinstance(default, float):
            return float(value)
        if isinstance(default, list):
            if isinstance(value, str):
                parts = [p.strip() for p in value.replace("\r", "").split("\n") if p.strip()]
                return parts
            return list(value)
        return str(value)
