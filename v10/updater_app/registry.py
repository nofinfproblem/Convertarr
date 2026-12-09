"""Windows Programs-and-Features registration for Convertarr.

Per-user registration under HKCU (no admin needed):
  HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Convertarr

Written by the update/install EXE on every install/update so
DisplayVersion always matches the installed build. Removed by the
uninstaller. The winreg module is injectable so the logic is
unit-tested off Windows with a fake registry.
"""
from __future__ import annotations

import time
from pathlib import Path

UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Convertarr"


def registration_values(install_dir: Path, version: str,
                        uninstall_exe: Path, exe: Path,
                        estimated_kb: int | None = None) -> dict:
    """The exact value set written to the Uninstall key."""
    values = {
        "DisplayName": ("Convertarr", "REG_SZ"),
        "DisplayVersion": (version, "REG_SZ"),
        "Publisher": ("Convertarr", "REG_SZ"),
        "DisplayIcon": (f"{exe},0", "REG_SZ"),
        "InstallLocation": (str(install_dir), "REG_SZ"),
        "UninstallString": (f'"{uninstall_exe}"', "REG_SZ"),
        "NoModify": (1, "REG_DWORD"),
        "NoRepair": (1, "REG_DWORD"),
        "InstallDate": (time.strftime("%Y%m%d"), "REG_SZ"),
    }
    if estimated_kb:
        values["EstimatedSize"] = (int(estimated_kb), "REG_DWORD")
    return values


def _reg_type(reg, name: str):
    return getattr(reg, name)


def write_registration(reg, install_dir: Path, version: str,
                       uninstall_exe: Path, exe: Path,
                       estimated_kb: int | None = None) -> dict:
    """Create/refresh the Uninstall key. Returns the values written."""
    values = registration_values(install_dir, version, uninstall_exe, exe,
                                 estimated_kb)
    key = reg.CreateKey(reg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    try:
        for name, (value, type_name) in values.items():
            reg.SetValueEx(key, name, 0, _reg_type(reg, type_name), value)
    finally:
        reg.CloseKey(key)
    return values


def read_registration(reg) -> dict | None:
    """Current registration as {name: value}, or None when absent."""
    try:
        key = reg.OpenKey(reg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except OSError:
        return None
    out = {}
    try:
        index = 0
        while True:
            try:
                name, value, _type = reg.EnumValue(key, index)
            except OSError:
                break
            out[name] = value
            index += 1
    finally:
        reg.CloseKey(key)
    return out


def read_install_location(reg=None) -> str | None:
    """InstallLocation from the Uninstall key, or None.

    Graceful on every failure path: no registry module (non-Windows),
    missing key, missing/blank value all read as None so callers can
    fall through to known-path detection."""
    if reg is None:
        try:
            reg = load_winreg()
        except Exception:  # noqa: BLE001 - non-Windows: no registry
            return None
    values = read_registration(reg)
    if not values:
        return None
    location = values.get("InstallLocation")
    if location is None or not str(location).strip():
        return None
    return str(location).strip()


def remove_registration(reg) -> bool:
    """Delete the Uninstall key. True when a key was removed."""
    try:
        reg.DeleteKey(reg.HKEY_CURRENT_USER, UNINSTALL_KEY)
        return True
    except OSError:
        return False


def load_winreg():
    """The real winreg module (Windows only)."""
    import winreg  # noqa: PLC0415 - Windows-only import, deferred on purpose
    return winreg
