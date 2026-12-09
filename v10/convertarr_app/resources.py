"""Resource paths that work both from source and frozen (PyInstaller onefile).

Frozen layout: PyInstaller unpacks bundled data under sys._MEIPASS, and the
spec places assets at ``convertarr_app/static`` and ``convertarr_app/licenses``
inside that bundle, mirroring the source tree. From source, assets live beside
this file. Either way callers just ask here.
"""
from __future__ import annotations

import sys
from pathlib import Path

_PACKAGE_DIR = Path(__file__).resolve().parent


def resource_path(*parts: str) -> Path:
    """Path to a bundled resource, e.g. resource_path('static', 'app.css')."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass) / "convertarr_app" / Path(*parts)
    return _PACKAGE_DIR / Path(*parts)


def static_dir() -> Path:
    return resource_path("static")


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def default_install_dir() -> Path:
    """Folder holding Encode-Automation.ps1 / config.json.

    Frozen: the exe lives in <install>\\v10\\Convertarr.exe, so the install
    dir is the exe's parent folder. From source: two levels up from the
    package (convertarr_app -> v10 -> install dir). If the exe sits directly
    in the install dir, that folder wins.
    """
    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "Encode-Automation.ps1").exists() or (exe_dir / "config.json").exists():
            return exe_dir
        return exe_dir.parent
    return _PACKAGE_DIR.parent.parent
