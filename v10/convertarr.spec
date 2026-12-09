# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Convertarr.exe (onefile, windowed).

Build on Windows (PyInstaller cannot cross-compile):
  python -m PyInstaller convertarr.spec --noconfirm --clean
or just run Build-ConvertarrExe.ps1.

The exe name + version.txt resource are what make the Windows tray and
Settings list read "Convertarr" instead of "Python".
"""
import importlib.util
import os

SPEC_DIR = os.path.dirname(os.path.abspath(SPEC))
APP_DIR = os.path.join(SPEC_DIR, "convertarr_app")

datas = [
    (os.path.join(APP_DIR, "static"), os.path.join("convertarr_app", "static")),
    (os.path.join(APP_DIR, "licenses"), os.path.join("convertarr_app", "licenses")),
]


def _found(module):
    try:
        return importlib.util.find_spec(module) is not None
    except Exception:
        return False


# pystray loads its Windows backend dynamically; name it explicitly so the
# frozen exe carries it. Guarded so non-Windows dry builds stay quiet.
hiddenimports = [m for m in ("pystray._win32", "pystray._util.win32") if _found(m)]
hiddenimports += ["PIL.Image", "PIL.ImageDraw"]

a = Analysis(
    [os.path.join(SPEC_DIR, "convertarr_entry.py")],
    pathex=[SPEC_DIR],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="Convertarr",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(SPEC_DIR, "icon.ico"),
    version=os.path.join(SPEC_DIR, "version.txt"),
)
