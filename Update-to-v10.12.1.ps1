<#
.SYNOPSIS
    Update-to-v10.12.1.ps1 - patches Convertarr encoder 10.12.0 to
    10.12.1 in place. (Fallback for the Convertarr-Setup-10.12.1
    installer EXE; both apply the same patch list, generated from
    updater_app\patches.json by updater_app\make_patches.py.)

.DESCRIPTION
    Convertarr 10.12.1 (Dec 9, 2026) - the one-exe bundled
    release. Encoder changes are described in the patch list
    below (generated from the 10.12.0 -> 10.12.1 master diff):
    bare tool names in config resolve to the bundled tools
    folder beside the encoder first (HandBrakeCLI/ffmpeg/
    ffprobe ship inside the Setup exe), then PATH. This
    fallback patches the encoder only; the bundled tools
    themselves are placed by Convertarr-Setup-10.12.1.exe.

    LOCATE-FROM-ANYWHERE. This script finds the install the same
    way the update EXE does, without assuming the current folder
    or the script's own folder (run it from Downloads):
      1. Registry: HKCU\Software\Microsoft\Windows\CurrentVersion\
         Uninstall\Convertarr -> InstallLocation, validated (the
         encoder script or v10\Convertarr.exe must be there; a
         stale entry falls through).
      2. Known paths: C:\EncodeAutomation, C:\EncodeAutomation\v10.
      3. Default: C:\EncodeAutomation. With no existing install
         there this fallback stops - a first install needs the
         full payload in Convertarr-Setup-10.12.1.exe.
    -Target / -InstallDir override the search when given.

    Version stamp: ScriptVersion is "10.12.1"; the startup line
    reads "Convertarr version: 10.12.1". Configs stamped by
    v9.0.13 / 10.1.0 / 10.2.0 / 10.4.0 / 10.7.0 stay migrated; new stamps carry
    "10.12.1".

    This updater patches code only; config.json is untouched.
    Backups first (script .bak-v10120); exact-match patches;
    parse check; backup restored on any verify failure. Exactly
    one rollback backup survives cleanup. Programs-and-Features
    registration is refreshed by the update EXE; this fallback
    leaves the registry alone (encoder-only, like 10.12.0).

.NOTES
    Install with the encoder STOPPED:
    powershell -ExecutionPolicy Bypass -File <wherever>\Update-to-v10.12.1.ps1
    Expect: patches applied, PARSE OK, version 10.12.1.
    Then start the encoder; startup should read
    "Convertarr version: 10.12.1". On Windows this fallback also
    restarts Convertarr and verifies the login page; a Smart
    App Control block (WinError 4551) on that restart does NOT
    roll back - it asks for a manual double-click start, then
    verifies for up to ~2 minutes (rollback only if that still
    fails, cause named).
    Rollback: restore Encode-Automation.ps1.bak-v10120.

    PAYLOAD STATE: while $PayloadState below reads
    "placeholder-pending-encoder-master" this script refuses to
    run (only the mechanical version patches exist). Regenerate
    from the masters:
      python updater_app\make_patches.py Encode-Automation-v10.12.0.ps1 Encode-Automation-v10.12.1.ps1 --ps-fallback Update-to-v10.12.1.ps1
#>
[CmdletBinding()]
param(
    [string]$Target = "",
    [string]$InstallDir = "",
    [switch]$SkipMutexCheck
)

$ErrorActionPreference = "Stop"

# --- Locate the install (Patch 6: runnable from anywhere) -------------------

function Test-ConvertarrInstall {
    # Validates a candidate and returns the encoder dir, or $null.
    # The candidate may name the encoder dir (Encode-Automation.ps1
    # present, or v10\Convertarr.exe under it) or the v10 app dir.
    param([string]$Candidate)
    if ([string]::IsNullOrWhiteSpace($Candidate)) { return $null }
    if (Test-Path -LiteralPath (Join-Path $Candidate "Encode-Automation.ps1")) {
        return $Candidate
    }
    if (Test-Path -LiteralPath (Join-Path $Candidate "v10\Convertarr.exe")) {
        return $Candidate
    }
    if (Test-Path -LiteralPath (Join-Path $Candidate "Convertarr.exe")) {
        if ((Split-Path -Leaf $Candidate) -ieq "v10") {
            return (Split-Path -Parent $Candidate)
        }
        return $Candidate
    }
    return $null
}

function Find-ConvertarrInstall {
    # 1. Registry InstallLocation (validated; stale falls through).
    $registered = $null
    try {
        $registered = (Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Convertarr" -ErrorAction Stop).InstallLocation
    } catch { $registered = $null }
    if (-not [string]::IsNullOrWhiteSpace([string]$registered)) {
        $located = Test-ConvertarrInstall -Candidate ([string]$registered)
        if ($null -ne $located) {
            Write-Host "Install located via registry: $located"
            return $located
        }
        Write-Host "Registry InstallLocation '$registered' does not look like a Convertarr install; falling through to known paths."
    }
    # 2. Known paths.
    foreach ($known in @("C:\EncodeAutomation", "C:\EncodeAutomation\v10")) {
        $located = Test-ConvertarrInstall -Candidate $known
        if ($null -ne $located) {
            Write-Host "Install located at known path: $located"
            return $located
        }
    }
    # 3. First-install default.
    Write-Host "No existing Convertarr install found; defaulting to C:\EncodeAutomation (first install)."
    return "C:\EncodeAutomation"
}

if ($Target) {
    # Explicit encoder path wins.
} elseif ($InstallDir) {
    $locatedDir = Test-ConvertarrInstall -Candidate $InstallDir
    if ($null -eq $locatedDir) { $locatedDir = $InstallDir }
    $Target = Join-Path $locatedDir "Encode-Automation.ps1"
} else {
    $Target = Join-Path (Find-ConvertarrInstall) "Encode-Automation.ps1"
}

if (-not (Test-Path -LiteralPath $Target)) {
    Write-Host "ERROR: encoder script not found: $Target" -ForegroundColor Red
    Write-Host "If this is a first install, use Convertarr-Setup-10.12.1.exe - it carries the full encoder + app + tools payload. This fallback only patches an existing install." -ForegroundColor Red
    exit 1
}

# Same-path guard (v9.0.10 lesson): never patch ourselves.
try {
    if ((Resolve-Path -LiteralPath $PSCommandPath).Path -eq (Resolve-Path -LiteralPath $Target).Path) {
        Write-Host "ERROR: this updater is saved as the encoder script itself. Re-extract and run Update-to-v10.12.1.ps1. No changes written." -ForegroundColor Red
        exit 1
    }
} catch { }

# Refuse while the encoder is running (its mutex exists).
if (-not $SkipMutexCheck) {
    $running = $false
    try {
        $m = [System.Threading.Mutex]::OpenExisting("Global\VidCoderEncodeAutomation")
        $m.Dispose()
        $running = $true
    } catch { $running = $false }
    if ($running) {
        Write-Host "ERROR: the encoder is running. Stop it first, then re-run this updater. No changes written." -ForegroundColor Red
        exit 1
    }
}

$text = [System.IO.File]::ReadAllText($Target)
if ($text.Contains('$ScriptVersion = "10.12.1"')) {
    Write-Host "Already 10.12.1 - nothing to do." -ForegroundColor Green
    exit 0
}
if (-not $text.Contains('$ScriptVersion = "10.12.0"')) {
    Write-Host "ERROR: target is not 10.12.0 (version string not found). No changes written." -ForegroundColor Red
    exit 1
}

# === BEGIN GENERATED PATCHES (make_patches.py) ===
$PayloadState = "complete"
$patches = @(
    @{
        Name = 'P1 HandBrakeCLI and ffmpeg/ffprobe ship inside the Convertarr'
        Old  = @'
    Requires HandBrakeCLI and ffmpeg/ffprobe on PATH (or set full
    paths in config). Windows PowerShell 5.1 compatible.
'@
        New  = @'
    HandBrakeCLI and ffmpeg/ffprobe ship inside the Convertarr
    Setup exe and install into the tools folder beside this
    script (10.12.1); bare tool names in config resolve there
    first, then PATH. Windows PowerShell 5.1 compatible.
'@
    },
    @{
        Name = 'P2 $ScriptVersion = "10.12.1"'
        Old  = @'
$ScriptVersion = "10.12.0"
'@
        New  = @'
$ScriptVersion = "10.12.1"
'@
    },
    @{
        Name = 'P3 Tool locations. Bare names resolve to the bundled tools folder'
        Old  = @'
# Tool locations. Bare names rely on PATH; use full paths if needed, e.g.
# "C:\Program Files\HandBrake\HandBrakeCLI.exe".
'@
        New  = @'
# Tool locations. Bare names resolve to the bundled tools folder
# beside this script first (10.12.1 - the Setup exe installs
# HandBrakeCLI/ffmpeg/ffprobe there), then PATH. Full paths in
# config are used as-is, e.g. "C:\Program Files\HandBrake\HandBrakeCLI.exe".
'@
    },
    @{
        Name = 'P4 ModeMigration = "10.12.1"   # fresh configs are born with the cu'
        Old  = @'
        ModeMigration = "10.12.0"   # fresh configs are born with the current mode semantics
'@
        New  = @'
        ModeMigration = "10.12.1"   # fresh configs are born with the current mode semantics
'@
    },
    @{
        Name = 'P5 ([string]$Config.ModeMigration -in @("v9.0.13", "10.1.0", "10.2.'
        Old  = @'
               ([string]$Config.ModeMigration -in @("v9.0.13", "10.1.0", "10.2.0", "10.3.0", "10.4.0", "10.5.0", "10.5.1", "10.6.0", "10.7.0", "10.8.0", "10.9.0", "10.10.0", "10.11.0", "10.12.0"))
'@
        New  = @'
               ([string]$Config.ModeMigration -in @("v9.0.13", "10.1.0", "10.2.0", "10.3.0", "10.4.0", "10.5.0", "10.5.1", "10.6.0", "10.7.0", "10.8.0", "10.9.0", "10.10.0", "10.11.0", "10.12.0", "10.12.1"))
'@
    },
    @{
        Name = 'P6 $Config | Add-Member -NotePropertyName ModeMigration -NoteProper'
        Old  = @'
            $Config | Add-Member -NotePropertyName ModeMigration -NotePropertyValue "10.12.0"
        } else {
            $Config.ModeMigration = "10.12.0"
'@
        New  = @'
            $Config | Add-Member -NotePropertyName ModeMigration -NotePropertyValue "10.12.1"
        } else {
            $Config.ModeMigration = "10.12.1"
'@
    },
    @{
        Name = 'P7 Bundled tools (10.12.1): the Setup exe installs HandBrakeCLI,'
        Old  = @'

Load-ConvertarrConfig
'@
        New  = @'

Load-ConvertarrConfig

# Bundled tools (10.12.1): the Setup exe installs HandBrakeCLI,
# ffmpeg and ffprobe into the tools folder beside this script.
# A bare tool name in config ("HandBrakeCLI", "ffprobe",
# "ffmpeg") resolves to that folder first, so a fresh install
# encodes with no manual tool step; PATH stays the fallback,
# and a config value carrying a directory part is the user's
# explicit choice, used as-is.
function Resolve-ToolPath {
    param([string]$Value, [string]$Root = $PSScriptRoot)
    if ([string]::IsNullOrWhiteSpace($Value)) { return $Value }
    if ([System.IO.Path]::IsPathRooted($Value)) { return $Value }
    if ($Value.Contains("\") -or $Value.Contains("/")) { return $Value }
    $leaf = $Value
    if (-not $leaf.EndsWith(".exe", [System.StringComparison]::OrdinalIgnoreCase)) { $leaf = "$leaf.exe" }
    $bundled = Join-Path $Root (Join-Path "tools" $leaf)
    if (Test-Path -LiteralPath $bundled) { return $bundled }
    return $Value
}
$HandBrakeCLI = Resolve-ToolPath $HandBrakeCLI
$FFprobe      = Resolve-ToolPath $FFprobe
$FFmpeg       = Resolve-ToolPath $FFmpeg
'@
    },
    @{
        Name = 'P8 Write-Log "Required tool not found: $tool. The bundled tools liv'
        Old  = @'
            Write-Log "Required tool not found: $tool. Install it (see the README) and restart the task." "ERROR"
'@
        New  = @'
            Write-Log "Required tool not found: $tool. The bundled tools live in the tools folder beside this script - re-run the Convertarr Setup exe to restore them, or set a full tool path in Config. Then restart the task." "ERROR"
'@
    }
)
# === END GENERATED PATCHES ===

if ($PayloadState -ne "complete") {
    Write-Host "ERROR: patch payload is incomplete (PayloadState='$PayloadState'). No changes written." -ForegroundColor Red
    Write-Host "Regenerate from the encoder masters:" -ForegroundColor Red
    Write-Host "  python updater_app\make_patches.py Encode-Automation-v10.10.0.ps1 Encode-Automation-v10.12.0.ps1 --ps-fallback Update-to-v10.12.0.ps1" -ForegroundColor Red
    exit 1
}

$backup = "$Target.bak-v10120"
Copy-Item -LiteralPath $Target -Destination $backup -Force
Write-Host "Backup written: $backup"

foreach ($p in $patches) {
    $count = ([regex]::Matches($text, [regex]::Escape($p.Old))).Count
    if ($count -ne 1) {
        Write-Host ("ERROR: patch '{0}' matched {1} times (expected exactly 1). Restoring backup; no changes kept." -f $p.Name, $count) -ForegroundColor Red
        Copy-Item -LiteralPath $backup -Destination $Target -Force
        exit 1
    }
    $text = $text.Replace($p.Old, $p.New)
    Write-Host ("Applied: {0}" -f $p.Name)
}

[System.IO.File]::WriteAllText($Target, $text, (New-Object System.Text.UTF8Encoding($false)))

$tokens = $null; $errors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($Target, [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) {
    Write-Host "ERROR: patched script does not parse. Restoring backup." -ForegroundColor Red
    foreach ($e in $errors) { Write-Host ("  {0}" -f $e.Message) -ForegroundColor Red }
    Copy-Item -LiteralPath $backup -Destination $Target -Force
    exit 1
}
Write-Host "PARSE OK"

# --- Restart + verify (mirrors the update EXE, incl. Smart App Control) ---
# Dec 8 live failure: a programmatic restart launch blocked by
# Smart App Control (WinError 4551) rolled a good patch back,
# twice. A 4551 is not a patch failure: keep the patched state,
# retry through the shell (Start-Process), then ask for a manual
# double-click start and verify for up to ~2 minutes. Roll back
# only when verification still fails after that manual attempt,
# with the 4551 cause named. Windows-only; skipped elsewhere.
function Test-ConvertarrLogin {
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:6969/login" -UseBasicParsing -TimeoutSec 5
        return ($resp.StatusCode -eq 200)
    } catch { return $false }
}

function Wait-ConvertarrLogin {
    param([int]$Attempts = 30)
    for ($i = 0; $i -lt $Attempts; $i++) {
        if (Test-ConvertarrLogin) { return $true }
        Start-Sleep -Seconds 1
    }
    return $false
}

if ($env:OS -eq "Windows_NT") {
    $appExe = Join-Path (Split-Path -Parent $Target) "v10\Convertarr.exe"
    $appRunning = $null -ne (Get-Process -Name "Convertarr" -ErrorAction SilentlyContinue)
    if ((Test-Path -LiteralPath $appExe) -and -not $appRunning) {
        Write-Host "Restarting Convertarr..."
        $sacBlocked = $false
        try {
            Start-Process -FilePath $appExe -WorkingDirectory (Split-Path -Parent $appExe) -ErrorAction Stop
        } catch {
            if ($_.Exception.Message -match "4551|Application Control") {
                $sacBlocked = $true
            } else {
                Write-Host ("ERROR: restart launch failed: {0}. Restoring backup." -f $_.Exception.Message) -ForegroundColor Red
                Copy-Item -LiteralPath $backup -Destination $Target -Force
                exit 1
            }
        }
        if ($sacBlocked) {
            Write-Host "Smart App Control blocked the automatic restart. Double-click Convertarr.exe (or the Start Menu shortcut) to start Convertarr 10.12.1, then press Enter here" -ForegroundColor Yellow
            [void](Read-Host "Smart App Control blocked the automatic restart. Double-click Convertarr.exe (or the Start Menu shortcut) to start Convertarr 10.12.1, then press Enter here")
            if (Wait-ConvertarrLogin -Attempts 120) {
                Write-Host "Manual start verified (http://127.0.0.1:6969/login answers 200); continuing."
            } else {
                Write-Host "ERROR: startup verification failed after the manual start (automatic restart was blocked by Smart App Control, WinError 4551). Restoring backup." -ForegroundColor Red
                Copy-Item -LiteralPath $backup -Destination $Target -Force
                exit 1
            }
        } elseif (-not (Wait-ConvertarrLogin -Attempts 30)) {
            Write-Host "ERROR: startup verification failed. Restoring backup." -ForegroundColor Red
            Copy-Item -LiteralPath $backup -Destination $Target -Force
            exit 1
        } else {
            Write-Host "Verify: http://127.0.0.1:6969/login answers 200"
        }
    }
}

# --- Cleanup (Dec 2026): every update cleans up after itself. ---
# Runs ONLY after a successful apply + parse-verify. Keeps exactly
# ONE rollback backup (the newest .bak-*); older script backups are
# removed. config.json / state.json / logs / user data are never
# touched here.
$targetDir = Split-Path -Parent $Target
$targetLeaf = Split-Path -Leaf $Target
# Keep the backup just written: Copy-Item preserves the source timestamp,
# so sorting by mtime could delete the NEW backup and keep an older one.
$backupLeaf = Split-Path -Leaf $backup
foreach ($old in @(Get-ChildItem -LiteralPath $targetDir -Filter "$targetLeaf.bak-*" -File -ErrorAction SilentlyContinue)) {
    if ($old.Name -ne $backupLeaf) {
        Remove-Item -LiteralPath $old.FullName -Force -ErrorAction SilentlyContinue
        Write-Host "Cleanup: removed older rollback backup $($old.Name)"
    }
}
Write-Host "Cleanup: rollback backup kept: $backupLeaf"
Write-Host ("Updated to 10.10.0 ({0} patches). Start the encoder; startup should read Convertarr version: 10.10.0." -f $patches.Count) -ForegroundColor Green
