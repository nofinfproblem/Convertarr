"""PyInstaller entry point for Convertarr.exe (see convertarr.spec).

Kept outside the package so PyInstaller can run it as a top-level script
while the package's relative imports keep working. Running from source is
unchanged: python -m convertarr_app
"""
from convertarr_app.app import main

if __name__ == "__main__":
    raise SystemExit(main())
