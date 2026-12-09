# Build-ConvertarrExe.ps1 - build Convertarr.exe on Windows
# PyInstaller cannot cross-compile, so the exe builds here, on Windows.
# Result: C:\EncodeAutomation\v10\Convertarr.exe - a windowed onefile build
# whose name + version info make Windows label the tray entry "Convertarr".
#
# Before running: shut Convertarr down from the tray (a running exe is locked).
# Run:  powershell -ExecutionPolicy Bypass -File C:\EncodeAutomation\v10\Build-ConvertarrExe.ps1
# Then: powershell -ExecutionPolicy Bypass -File C:\EncodeAutomation\v10\Set-ConvertarrAutoStart.ps1
# Rollback: delete Convertarr.exe; auto-start falls back to pythonw.

$ErrorActionPreference = "Stop"
$AppDir = $PSScriptRoot
if (-not $AppDir) { $AppDir = "C:\EncodeAutomation\v10" }
Set-Location $AppDir

# 1. Python + PyInstaller ------------------------------------------------------
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Host "python not found on PATH. Install Python 3.15 (per-user, 'Add python.exe to PATH'), then re-run."
    exit 1
}
Write-Host "Python: $(python --version)"

$prevEAP = $ErrorActionPreference
$ErrorActionPreference = "Continue"
python -m PyInstaller --version *> $null
$pyiMissing = ($LASTEXITCODE -ne 0)
$ErrorActionPreference = $prevEAP
if ($pyiMissing) {
    Write-Host "Installing PyInstaller..."
    python -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) { Write-Host "PyInstaller install failed."; exit 1 }
}
Write-Host "PyInstaller: $(python -m PyInstaller --version)"

# 2. Icon ----------------------------------------------------------------------
$IconPath = Join-Path $AppDir "icon.ico"
if (-not (Test-Path -LiteralPath $IconPath)) {
    Write-Host "icon.ico missing; generating it from the app icon module..."
    python -c "from convertarr_app.icon import write_icons; from pathlib import Path; p, i = write_icons(Path('.')); i.replace(Path('icon.ico'))"
    if (-not (Test-Path -LiteralPath $IconPath)) { Write-Host "Icon generation failed."; exit 1 }
}
Write-Host "Icon: $IconPath"

# 3. Build ---------------------------------------------------------------------
Write-Host "Building Convertarr.exe (onefile, windowed)..."
python -m PyInstaller convertarr.spec --noconfirm --clean
if ($LASTEXITCODE -ne 0) { Write-Host "PyInstaller build failed. See build\convertarr\warn-convertarr.txt"; exit 1 }

$Built = Join-Path $AppDir "dist\Convertarr.exe"
if (-not (Test-Path -LiteralPath $Built)) { Write-Host "dist\Convertarr.exe not found after build."; exit 1 }

# 4. Install + report ------------------------------------------------------------
$Target = Join-Path $AppDir "Convertarr.exe"
try {
    Copy-Item -LiteralPath $Built -Destination $Target -Force -ErrorAction Stop
} catch {
    Write-Host "Copy failed (is Convertarr still running? Shut it down from the tray, then re-run): $($_.Exception.Message)"
    exit 1
}
$info = Get-Item -LiteralPath $Target
$hash = (Get-FileHash -LiteralPath $Target -Algorithm SHA256).Hash
Write-Host ""
Write-Host "Built: $Target"
Write-Host ("Size:  {0:N1} MB" -f ($info.Length / 1MB))
Write-Host "SHA256: $hash"
Write-Host ""
Write-Host "Next: point auto-start at the exe:"
Write-Host "  powershell -ExecutionPolicy Bypass -File $AppDir\Set-ConvertarrAutoStart.ps1"
Write-Host "Then reboot: the tray icon appears on its own and Windows labels it Convertarr."
