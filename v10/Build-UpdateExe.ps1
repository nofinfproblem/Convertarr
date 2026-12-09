# Build-UpdateExe.ps1 - build Convertarr-Update-10.12.0.exe on Windows
# (Dec 7, 2026). PyInstaller cannot cross-compile, so the update exe
# builds here, on Windows, like Convertarr.exe does.
#
# What it builds, in order:
#   1. Convertarr.exe            (from the new app source, to dist\)
#   2. Convertarr-Uninstall.exe  (updater_app\uninstall.py)
#   3. payload\                  (both exes + app source (incl. static) +
#                                 version.txt + patches.json +
#                                 Encode-Automation.ps1 (10.12.0 master,
#                                 for first installs))
#   4. Convertarr-Update-10.12.0.exe (updater_app\updater.py, payload
#      bundled inside) -> copied to v10\Convertarr-Update-10.12.0.exe
#
# The update exe carries a PREBUILT Convertarr.exe in its payload:
# at update time nothing builds on the user's machine - the updater
# stops Convertarr, patches the encoder, swaps files, places the
# prebuilt exe, registers in Programs and Features, restarts, and
# verifies. That is the real update experience.
#
# Convertarr does NOT need to be stopped for this build (nothing here
# overwrites the running exe). Stop it only when you RUN the update.
#
# Run:  powershell -ExecutionPolicy Bypass -File C:\EncodeAutomation\v10\Build-UpdateExe.ps1
# Then double-click Convertarr-Update-10.12.0.exe - from anywhere:
# it locates the install via the registry, known paths, or a
# first-install default at C:\EncodeAutomation (Patch 6).
# Smart App Control: each new unsigned exe hash can be blocked once;
# launch it directly a second time to clear it. (Turning SAC off is
# one-way and not recommended.)

$ErrorActionPreference = "Stop"
$AppDir = $PSScriptRoot
if (-not $AppDir) { $AppDir = "C:\EncodeAutomation\v10" }
Set-Location $AppDir
$UpdaterDir = Join-Path $AppDir "updater_app"
$PayloadDir = Join-Path $UpdaterDir "payload"

# 1. Python + PyInstaller ------------------------------------------------------
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Host "python not found on PATH. Install Python (per-user, 'Add python.exe to PATH'), then re-run."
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

# 3. Build Convertarr.exe from the new app source (dist only, no install) -----
Write-Host "Building Convertarr.exe (payload)..."
python -m PyInstaller convertarr.spec --noconfirm --clean
if ($LASTEXITCODE -ne 0) { Write-Host "Convertarr.exe build failed. See build\convertarr\warn-convertarr.txt"; exit 1 }
$BuiltApp = Join-Path $AppDir "dist\Convertarr.exe"
if (-not (Test-Path -LiteralPath $BuiltApp)) { Write-Host "dist\Convertarr.exe not found after build."; exit 1 }

# 4. Build the uninstaller -----------------------------------------------------
Write-Host "Building Convertarr-Uninstall.exe..."
python -m PyInstaller --onefile --console --name Convertarr-Uninstall --version-file version.txt --icon $IconPath --paths $UpdaterDir --noconfirm --clean (Join-Path $UpdaterDir "uninstall.py")
if ($LASTEXITCODE -ne 0) { Write-Host "Uninstaller build failed."; exit 1 }
$BuiltUninstall = Join-Path $AppDir "dist\Convertarr-Uninstall.exe"
if (-not (Test-Path -LiteralPath $BuiltUninstall)) { Write-Host "dist\Convertarr-Uninstall.exe not found after build."; exit 1 }

# 5. Assemble the payload --------------------------------------------------------
Write-Host "Assembling payload..."
if (Test-Path -LiteralPath $PayloadDir) { Remove-Item -LiteralPath $PayloadDir -Recurse -Force }
New-Item -ItemType Directory -Path $PayloadDir | Out-Null
Copy-Item -LiteralPath $BuiltApp -Destination (Join-Path $PayloadDir "Convertarr.exe")
Copy-Item -LiteralPath $BuiltUninstall -Destination (Join-Path $PayloadDir "Convertarr-Uninstall.exe")
Copy-Item -LiteralPath (Join-Path $AppDir "convertarr_app") -Destination $PayloadDir -Recurse
Copy-Item -LiteralPath (Join-Path $AppDir "version.txt") -Destination $PayloadDir
Copy-Item -LiteralPath (Join-Path $UpdaterDir "patches.json") -Destination $PayloadDir
# Patch payload must be complete: a placeholder payload (version
# patches only) would stamp 10.12.0 onto an unpatched encoder.
$payloadState = (Get-Content -LiteralPath (Join-Path $UpdaterDir "patches.json") -Raw | ConvertFrom-Json).payload_state
if ($payloadState -ne "complete") {
    Write-Host "patches.json payload_state is '$payloadState', not 'complete'. Regenerate it from the encoder masters first:"
    Write-Host "  python updater_app\make_patches.py ..\Encode-Automation-v10.11.0.ps1 ..\Encode-Automation-v10.12.0.ps1 --ps-fallback ..\Update-to-v10.12.0.ps1"
    exit 1
}
# Fresh-install payload: the full 10.12.0 encoder script, so the
# update exe can install from scratch when no install is located
# (Patch 6 locate-from-anywhere). Look beside the v10 folder,
# then inside it; verify the version before bundling.
$EncoderMaster = $null
foreach ($candidate in @((Join-Path (Split-Path -Parent $AppDir) "Encode-Automation-v10.12.0.ps1"), (Join-Path $AppDir "Encode-Automation-v10.12.0.ps1"))) {
    if (Test-Path -LiteralPath $candidate) { $EncoderMaster = $candidate; break }
}
if ($EncoderMaster) {
    $masterText = [System.IO.File]::ReadAllText($EncoderMaster)
    if (-not $masterText.Contains('$ScriptVersion = "10.12.0"')) {
        Write-Host "Encoder master $EncoderMaster is not 10.12.0. Refusing to bundle it."
        exit 1
    }
    Copy-Item -LiteralPath $EncoderMaster -Destination (Join-Path $PayloadDir "Encode-Automation.ps1")
    Write-Host "Bundled fresh-install encoder: $EncoderMaster"
} else {
    # Patch 7: first-install is part of the product now - refuse
    # to build an update-only exe (the Patch 6 warning path).
    Write-Host "Encode-Automation-v10.12.0.ps1 not found beside/inside v10 - refusing to build an update exe that cannot do a first install. The Patch 15 zip carries the master inside v10; re-extract it and build again."
    exit 1
}
# No bytecode or test residue in the payload.
Get-ChildItem -LiteralPath $PayloadDir -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force

# 6. Build the update exe --------------------------------------------------------
Write-Host "Building Convertarr-Update-10.12.0.exe..."
python -m PyInstaller --onefile --console --name Convertarr-Update-10.12.0 --version-file version.txt --icon $IconPath --paths $UpdaterDir --add-data "$PayloadDir;payload" --noconfirm --clean (Join-Path $UpdaterDir "updater.py")
if ($LASTEXITCODE -ne 0) { Write-Host "Update exe build failed."; exit 1 }
$BuiltUpdate = Join-Path $AppDir "dist\Convertarr-Update-10.12.0.exe"
if (-not (Test-Path -LiteralPath $BuiltUpdate)) { Write-Host "dist\Convertarr-Update-10.12.0.exe not found after build."; exit 1 }
$Target = Join-Path $AppDir "Convertarr-Update-10.12.0.exe"
Copy-Item -LiteralPath $BuiltUpdate -Destination $Target -Force

# 7. Cleanup (every build cleans up after itself) --------------------------------
Remove-Item -LiteralPath $PayloadDir -Recurse -Force
Remove-Item -LiteralPath (Join-Path $AppDir "build") -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath (Join-Path $AppDir "dist") -Recurse -Force -ErrorAction SilentlyContinue
foreach ($spec in @("Convertarr-Uninstall.spec", "Convertarr-Update-10.12.0.spec", "Convertarr-Update-10.11.0.spec", "Convertarr-Update-10.10.0.spec", "Convertarr-Update-10.7.0.spec", "Convertarr-Update-10.5.0.spec", "Convertarr-Update-10.4.0.spec")) {
    $specPath = Join-Path $AppDir $spec
    if (Test-Path -LiteralPath $specPath) { Remove-Item -LiteralPath $specPath -Force }
}

# 8. Report ------------------------------------------------------------------------
$info = Get-Item -LiteralPath $Target
$hash = (Get-FileHash -LiteralPath $Target -Algorithm SHA256).Hash
Write-Host ""
Write-Host "Built: $Target"
Write-Host ("Size:  {0:N1} MB" -f ($info.Length / 1MB))
Write-Host "SHA256: $hash"
Write-Host ""
Write-Host "Next: double-click Convertarr-Update-10.12.0.exe."
Write-Host "It stops Convertarr, patches the encoder to 10.12.0, swaps the app,"
Write-Host "registers Convertarr in Programs and Features, restarts, and verifies."
Write-Host "If Smart App Control blocks the first launch, launch it again."
