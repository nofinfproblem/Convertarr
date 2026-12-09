<#
.SYNOPSIS
    Update-to-v10.12.0.ps1 - patches Convertarr encoder 10.11.0 to
    10.12.0 in place. (Fallback for the Convertarr-Update-10.12.0
    installer EXE; both apply the same patch list, generated from
    updater_app\patches.json by updater_app\make_patches.py.)

.DESCRIPTION
    Convertarr 10.12.0 (Patch 15, Dec 8-9 2026). Encoder changes are
    described in the patch list below (generated from the
    10.11.0 -> 10.12.0 master diff): code-error failures email
    immediately on first occurrence, join-time trust check so
    placed outputs never rejoin the queue, and video-quality
    capture for Needs Attention rows.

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
         full payload in Convertarr-Update-10.12.0.exe.
    -Target / -InstallDir override the search when given.

    Version stamp: ScriptVersion is "10.12.0"; the startup line
    reads "Convertarr version: 10.12.0". Configs stamped by
    v9.0.13 / 10.1.0 / 10.2.0 / 10.4.0 / 10.7.0 stay migrated; new stamps carry
    "10.12.0".

    This updater patches code only; config.json is untouched.
    Backups first (script .bak-v10110); exact-match patches;
    parse check; backup restored on any verify failure. Exactly
    one rollback backup survives cleanup. Programs-and-Features
    registration is refreshed by the update EXE; this fallback
    leaves the registry alone (encoder-only, like 10.11.0).

.NOTES
    Install with the encoder STOPPED:
    powershell -ExecutionPolicy Bypass -File <wherever>\Update-to-v10.12.0.ps1
    Expect: patches applied, PARSE OK, version 10.12.0.
    Then start the encoder; startup should read
    "Convertarr version: 10.12.0". On Windows this fallback also
    restarts Convertarr and verifies the login page; a Smart
    App Control block (WinError 4551) on that restart does NOT
    roll back - it asks for a manual double-click start, then
    verifies for up to ~2 minutes (rollback only if that still
    fails, cause named).
    Rollback: restore Encode-Automation.ps1.bak-v10110.

    PAYLOAD STATE: while $PayloadState below reads
    "placeholder-pending-encoder-master" this script refuses to
    run (only the mechanical version patches exist). Regenerate
    from the masters:
      python updater_app\make_patches.py Encode-Automation-v10.11.0.ps1 Encode-Automation-v10.12.0.ps1 --ps-fallback Update-to-v10.12.0.ps1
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
    Write-Host "If this is a first install, use Convertarr-Update-10.12.0.exe - it carries the full encoder + app payload. This fallback only patches an existing install." -ForegroundColor Red
    exit 1
}

# Same-path guard (v9.0.10 lesson): never patch ourselves.
try {
    if ((Resolve-Path -LiteralPath $PSCommandPath).Path -eq (Resolve-Path -LiteralPath $Target).Path) {
        Write-Host "ERROR: this updater is saved as the encoder script itself. Re-extract and run Update-to-v10.12.0.ps1. No changes written." -ForegroundColor Red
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
if ($text.Contains('$ScriptVersion = "10.12.0"')) {
    Write-Host "Already 10.12.0 - nothing to do." -ForegroundColor Green
    exit 0
}
if (-not $text.Contains('$ScriptVersion = "10.11.0"')) {
    Write-Host "ERROR: target is not 10.11.0 (version string not found). No changes written." -ForegroundColor Red
    exit 1
}

# === BEGIN GENERATED PATCHES (make_patches.py) ===
$PayloadState = "complete"
$patches = @(
    @{
        Name = 'P1 $ScriptVersion = "10.12.0"'
        Old  = @'
$ScriptVersion = "10.11.0"
'@
        New  = @'
$ScriptVersion = "10.12.0"
'@
    },
    @{
        Name = 'P2 ModeMigration = "10.12.0"   # fresh configs are born with the cu'
        Old  = @'
        ModeMigration = "10.11.0"   # fresh configs are born with the current mode semantics
'@
        New  = @'
        ModeMigration = "10.12.0"   # fresh configs are born with the current mode semantics
'@
    },
    @{
        Name = 'P3 ([string]$Config.ModeMigration -in @("v9.0.13", "10.1.0", "10.2.'
        Old  = @'
               ([string]$Config.ModeMigration -in @("v9.0.13", "10.1.0", "10.2.0", "10.3.0", "10.4.0", "10.5.0", "10.5.1", "10.6.0", "10.7.0", "10.8.0", "10.9.0", "10.10.0", "10.11.0"))
'@
        New  = @'
               ([string]$Config.ModeMigration -in @("v9.0.13", "10.1.0", "10.2.0", "10.3.0", "10.4.0", "10.5.0", "10.5.1", "10.6.0", "10.7.0", "10.8.0", "10.9.0", "10.10.0", "10.11.0", "10.12.0"))
'@
    },
    @{
        Name = 'P4 $Config | Add-Member -NotePropertyName ModeMigration -NoteProper'
        Old  = @'
            $Config | Add-Member -NotePropertyName ModeMigration -NotePropertyValue "10.11.0"
        } else {
            $Config.ModeMigration = "10.11.0"
'@
        New  = @'
            $Config | Add-Member -NotePropertyName ModeMigration -NotePropertyValue "10.12.0"
        } else {
            $Config.ModeMigration = "10.12.0"
'@
    },
    @{
        Name = 'P5 if (Test-TrustedOutputExcluded -State $Context.State -File $File'
        Old  = @'
    if ($Context.RetryCounts.ContainsKey($key) -and $Context.RetryCounts[$key] -ge $MaxRetries) { return $null }
    if (-not (Test-FileStable -File $File)) { return $null }
'@
        New  = @'
    if ($Context.RetryCounts.ContainsKey($key) -and $Context.RetryCounts[$key] -ge $MaxRetries) { return $null }
    if (Test-TrustedOutputExcluded -State $Context.State -File $File) { return $null }
    if (-not (Test-FileStable -File $File)) { return $null }
'@
    },
    @{
        Name = 'P6 param($State, [string]$Key, [string]$Path, [string]$Reason, [str'
        Old  = @'
    param($State, [string]$Key, [string]$Path, [string]$Reason)
'@
        New  = @'
    param($State, [string]$Key, [string]$Path, [string]$Reason, [string]$Quality = "")
'@
    },
    @{
        Name = 'P7 Quality   = $Quality   # probed video quality label (10.12.0); "'
        Old  = @'
        FlaggedAt = (Get-Date).ToString("o")
    }
'@
        New  = @'
        FlaggedAt = (Get-Date).ToString("o")
        Quality   = $Quality   # probed video quality label (10.12.0); "" = unknown, app shows nothing
    }
'@
    },
    @{
        Name = 'P8 }'
        Old  = @'
    return ($parts.Size -eq $File.Length)
}
'@
        New  = @'
    return ($parts.Size -eq $File.Length)
}

# Join-time trust exclusion (10.12.0): a
# Convertarr output that lands mid-batch must never rejoin
# the queue. On Dec 8 placed outputs (movies AND One Piece
# episodes - timing, not file type) rejoined because the
# batch's processed-key snapshot predated their placements,
# and only skipped at Processing time. Eligibility now
# evaluates trust at join/scan time: trusted outputs are
# excluded from the join scan, the full walk, the main scan
# and the PendingJoins drain, so finished files never show
# as pending work. The Processing-time SKIPPED (trusted
# Convertarr output) check stays as the safety net for the
# placement race window. A re-queued placement does not
# trust (Test-ConvertarrTrustedOutput honors RequeuedAt),
# so compliance re-conversions still queue normally. The
# exclusion logs once per path per run - join scans poll
# every minute and must not spam the log.
$script:TrustedJoinSkipsLogged = @{}

function Test-TrustedOutputExcluded {
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)][System.IO.FileInfo]$File
    )
    if (-not (Test-ConvertarrTrustedOutput -State $State -File $File)) { return $false }
    $pathKey = $File.FullName.ToLowerInvariant()
    if (-not $script:TrustedJoinSkipsLogged.ContainsKey($pathKey)) {
        $script:TrustedJoinSkipsLogged[$pathKey] = $true
        Write-Log ("Not queued (trusted Convertarr output, join-time trust check): {0}" -f $File.Name)
    }
    return $true
}
'@
    },
    @{
        Name = 'P9 Record a compliant skip for the daily digest. The file is alread'
        Old  = @'
# Record a compliant skip for the daily digest. The file is already
# marked processed by the caller, so this entry is only the report trail.
function Add-CompliantSkip {
    param($State, $Candidate)
    $file = $Candidate.File
    $State.CompliantSkips += [pscustomobject]@{
        Key       = $Candidate.Key
        Path      = $file.FullName
        SizeMB    = [math]::Round($file.Length / 1MB, 1)
        SkippedAt = (Get-Date).ToString("o")
    }
}


'@
        New  = @'

'@
    },
    @{
        Name = 'P10 param($State, [string]$OriginalPath, [string]$OutputPath, [strin'
        Old  = @'
    param($State, [string]$OriginalPath, [string]$OutputPath, [string]$OriginalKey, [string]$OutputKey, [bool]$IgnoreConvert, $SourceDurationSeconds = $null, [string]$SourceVideoCodec = "", [string]$SourceAudioLayout = "")
'@
        New  = @'
    param($State, [string]$OriginalPath, [string]$OutputPath, [string]$OriginalKey, [string]$OutputKey, [bool]$IgnoreConvert, $SourceDurationSeconds = $null, [string]$SourceVideoCodec = "", [string]$SourceAudioLayout = "", [string]$SourceResolution = "")
'@
    },
    @{
        Name = 'P11 SourceResolution = $SourceResolution   # probed quality label (1'
        Old  = @'
        SourceAudioLayout = $SourceAudioLayout
        ReplaceStatus    = "Pending"   # Pending|Blocked|Deleted|Done|AlreadyGone|Superseded|Missing|Failed|Flagged|NotApplicable|ReplacedInPlace
'@
        New  = @'
        SourceAudioLayout = $SourceAudioLayout
        SourceResolution = $SourceResolution   # probed quality label (10.12.0) for Needs Attention rows
        ReplaceStatus    = "Pending"   # Pending|Blocked|Deleted|Done|AlreadyGone|Superseded|Missing|Failed|Flagged|NotApplicable|ReplacedInPlace
'@
    },
    @{
        Name = 'P12 VideoWidth      = $null   # first real video stream (10.12.0: Ne'
        Old  = @'
        VideoCodec      = $null   # e.g. "h264" - used by the compliance check
        AudioTracks     = @()     # @{ Index; Codec; Channels; Language } - Index is 1-based in source audio order (HandBrake --audio numbering; dual-track selection)
'@
        New  = @'
        VideoCodec      = $null   # e.g. "h264" - used by the compliance check
        VideoWidth      = $null   # first real video stream (10.12.0: Needs Attention quality label)
        VideoHeight     = $null
        AudioTracks     = @()     # @{ Index; Codec; Channels; Language } - Index is 1-based in source audio order (HandBrake --audio numbering; dual-track selection)
'@
    },
    @{
        Name = 'P13 if ($null -eq $result.VideoWidth) {'
        Old  = @'
                    if ($null -eq $result.VideoCodec -and $null -ne $videoCodec) { $result.VideoCodec = $videoCodec }
                    $streamDuration = Get-JsonProperty $s 'duration'
'@
        New  = @'
                    if ($null -eq $result.VideoCodec -and $null -ne $videoCodec) { $result.VideoCodec = $videoCodec }
                    if ($null -eq $result.VideoWidth) {
                        $dimW = Get-JsonProperty $s 'width'
                        if ($null -eq $dimW) { $dimW = Get-JsonProperty $s 'coded_width' }
                        $dimH = Get-JsonProperty $s 'height'
                        if ($null -eq $dimH) { $dimH = Get-JsonProperty $s 'coded_height' }
                        if ($null -ne $dimW) { try { $result.VideoWidth = [int]$dimW } catch { } }
                        if ($null -ne $dimH) { try { $result.VideoHeight = [int]$dimH } catch { } }
                    }
                    $streamDuration = Get-JsonProperty $s 'duration'
'@
    },
    @{
        Name = 'P14 function Get-HandBrakeProgressPercent {'
        Old  = @'
function Get-HandBrakeProgressPercent {
    $progress = Get-HandBrakeProgress
    if ($null -eq $progress) { return $null }
    return $progress.Percent
}


'@
        New  = @'

'@
    },
    @{
        Name = 'P15 are frozen by design and excluded. The predicate is'
        Old  = @'
# are frozen by design and excluded.
function Test-EncodeStalled {
    param(
        [Parameter(Mandatory = $true)][datetime]$LastPercentAdvanceAt,
        [Parameter(Mandatory = $true)][datetime]$LastLogGrowthAt,
        [Parameter(Mandatory = $true)][datetime]$LastCpuActivityAt,
        [Parameter(Mandatory = $true)][datetime]$Now,
        [Parameter(Mandatory = $true)][double]$ThresholdSeconds,
        [bool]$Suspended = $false
    )
    if ($Suspended) { return $false }
    return ((($Now - $LastPercentAdvanceAt).TotalSeconds -ge $ThresholdSeconds) -and
            (($Now - $LastLogGrowthAt).TotalSeconds -ge $ThresholdSeconds) -and
            (($Now - $LastCpuActivityAt).TotalSeconds -ge $ThresholdSeconds))
}

function Get-HandBrakeLogStamp {
    # "length|mtimeTicks" for the HandBrake log, "" when absent.
    # Any change means HandBrake is alive and writing.
    try {
        $item = Get-Item -LiteralPath $HandBrakeLog -ErrorAction Stop
        return ("{0}|{1}" -f $item.Length, $item.LastWriteTimeUtc.Ticks)
    } catch {
        return ""
    }
}
'@
        New  = @'
# are frozen by design and excluded. The predicate is
# implemented inline in the transport runspace below
# (the $allDead check), where the three signal timestamps
# live.
'@
    },
    @{
        Name = 'P16 if (Test-TrustedOutputExcluded -State $State -File $file) { cont'
        Old  = @'
            if ($RetryCounts.ContainsKey($key) -and $RetryCounts[$key] -ge $MaxRetries) { continue }
            if (-not (Test-FileStable -File $file)) { continue }
'@
        New  = @'
            if ($RetryCounts.ContainsKey($key) -and $RetryCounts[$key] -ge $MaxRetries) { continue }
            if (Test-TrustedOutputExcluded -State $State -File $file) { continue }
            if (-not (Test-FileStable -File $file)) { continue }
'@
    },
    @{
        Name = 'P17 Code-error paging (10.12.0): an encode failure'
        Old  = @'
function Record-Failure {
    param($State, $Candidate, [string]$Reason, [string]$TempPath)
'@
        New  = @'
# Code-error paging (10.12.0): an encode failure
# caused by Convertarr's own code - an unexpected exception
# (the Dec 8 'Stalled' crash shape), a progress-transport
# failure, a HandBrake start failure, an unknown Mode - is
# not a bad file, and waiting for the final-attempt flag
# alert means an overnight repeat burns silently until
# morning. Code errors email immediately on first
# occurrence: one email per distinct error signature per
# run, so the same defect hitting ten files pages once and
# the rest ride the normal retry/flag path. Ordinary file
# failures (unreadable source, HandBrake exit code,
# verification, timeout, placement moves) never page early.
$script:CodeErrorEmailedSignatures = @{}

function Get-CodeErrorSignature {
    param([string]$Reason, [string]$Path)
    $sig = [string]$Reason
    if (-not [string]::IsNullOrWhiteSpace($Path)) {
        $sig = $sig.Replace($Path, "<file>")
        $name = [System.IO.Path]::GetFileName($Path)
        if (-not [string]::IsNullOrWhiteSpace($name)) { $sig = $sig.Replace($name, "<file>") }
    }
    $sig = $sig -replace '\d+', '#'
    $sig = ($sig -replace '\s+', ' ').Trim().ToLowerInvariant()
    if ($sig.Length -gt 240) { $sig = $sig.Substring(0, 240) }
    return $sig
}

function Send-CodeErrorEmail {
    param($Candidate, [string]$Reason, [int]$Attempt)
    # First occurrence only, per distinct signature. The
    # signature is stamped BEFORE the send (the error-email
    # pattern), so a send failure cannot re-page on every
    # retry; the failure itself stays in the log either way.
    try {
        $path = [string]$Candidate.File.FullName
        $sig = Get-CodeErrorSignature -Reason $Reason -Path $path
        if ($script:CodeErrorEmailedSignatures.ContainsKey($sig)) {
            Write-Log ("Code error (already emailed this run - not paging again): {0} - {1}" -f $path, $Reason) "ERROR"
            return $false
        }
        $script:CodeErrorEmailedSignatures[$sig] = (Get-Date).ToString("o")
        $lines = @()
        $lines += ("Convertarr hit a CODE error while processing a file - this is a Convertarr defect, not a bad source file. It is emailed immediately (attempt {0} of {1}) instead of waiting for the final attempt." -f $Attempt, $MaxRetries)
        $lines += ""
        $lines += ("File: {0}" -f $path)
        $lines += ("Error: {0}" -f $Reason)
        $lines += ("Log: {0}" -f $LogFile)
        $lines += ""
        $lines += "The file keeps its normal retries. If the same code error repeats, Convertarr will not page again this run - the final-attempt flag alert still follows if the file flags. A code error overnight usually means every encode is failing the same way: check the log before assuming the queue is healthy."
        Send-NotificationEmail -Subject ("Encode automation: CODE ERROR - {0}" -f $Candidate.File.Name) -Body ($lines -join "`n")
        Write-Log ("Code error emailed immediately (first occurrence): {0} - {1}" -f $path, $Reason) "ERROR"
        return $true
    } catch {
        Write-Log "Code-error email path failed (the encode failure itself is already recorded): $_" "ERROR"
        return $false
    }
}

# Video quality label (10.12.0): Needs Attention
# rows show the file's video quality so a prompt can be
# judged without opening Sonarr/Radarr (the NCIS NY 720p
# untagged prompt). Built from the probe the encoder already
# ran - no extra probing anywhere. "" when the probe carried
# no dimensions: the app then shows nothing, never a guess.
function Get-VideoQualityLabel {
    param($MediaInfo)
    try {
        if ($null -eq $MediaInfo) { return "" }
        $w = 0; $h = 0
        if ($null -ne $MediaInfo.VideoWidth) { $w = [int]$MediaInfo.VideoWidth }
        if ($null -ne $MediaInfo.VideoHeight) { $h = [int]$MediaInfo.VideoHeight }
        if ($w -le 0 -and $h -le 0) { return "" }
        $class = ""
        if ($h -ge 2000 -or $w -ge 3800) { $class = "2160p" }
        elseif ($h -ge 1000 -or $w -ge 1900) { $class = "1080p" }
        elseif ($h -ge 700 -or $w -ge 1260) { $class = "720p" }
        elseif ($h -ge 460 -or $w -ge 840) { $class = "480p" }
        elseif ($h -ge 340 -or $w -ge 620) { $class = "360p" }
        elseif ($h -gt 0) { $class = ("{0}p" -f $h) }
        else { $class = ("{0}w" -f $w) }
        $parts = @($class)
        if ($w -gt 0 -and $h -gt 0) { $parts += ("{0}x{1}" -f $w, $h) }
        $codec = [string]$MediaInfo.VideoCodec
        if (-not [string]::IsNullOrWhiteSpace($codec)) { $parts += $codec }
        return ($parts -join " - ")
    } catch {
        return ""
    }
}

function Record-Failure {
    param($State, $Candidate, [string]$Reason, [string]$TempPath, [switch]$CodeError, [string]$Quality = "")
'@
    },
    @{
        Name = 'P18 -Reason "Failed $count times: $Reason" -Quality $Quality'
        Old  = @'
            -Reason "Failed $count times: $Reason"
'@
        New  = @'
            -Reason "Failed $count times: $Reason" -Quality $Quality
'@
    },
    @{
        Name = 'P19 Code errors page on first occurrence (10.12.0); the'
        Old  = @'
}

function Flag-File {
    param($State, $Candidate, [string]$Reason)
    Add-Flagged -State $State -Key $Candidate.Key -Path $Candidate.File.FullName -Reason $Reason
'@
        New  = @'
    # Code errors page on first occurrence (10.12.0); the
    # retry counting and final-attempt flag alert above are
    # unchanged for every failure kind.
    if ($CodeError) {
        [void](Send-CodeErrorEmail -Candidate $Candidate -Reason $Reason -Attempt $count)
    }
}

function Flag-File {
    param($State, $Candidate, [string]$Reason, [string]$Quality = "")
    Add-Flagged -State $State -Key $Candidate.Key -Path $Candidate.File.FullName -Reason $Reason -Quality $Quality
'@
    },
    @{
        Name = 'P20 param([Parameter(Mandatory = $true)][string]$Path, [Parameter(Ma'
        Old  = @'
    param([Parameter(Mandatory = $true)][string]$Path, [Parameter(Mandatory = $true)][string]$Key)
    $entries = @(Get-PendingReTagEntries)
    if (@($entries | Where-Object { $_.Key -eq $Key }).Count -gt 0) { return }
'@
        New  = @'
    param([Parameter(Mandatory = $true)][string]$Path, [Parameter(Mandatory = $true)][string]$Key, [string]$Quality = "")
    $entries = @(Get-PendingReTagEntries)
    $existing = $entries | Where-Object { $_.Key -eq $Key } | Select-Object -First 1
    if ($null -ne $existing) {
        # Refresh the quality label on re-scan (10.12.0) so a
        # prompt recorded before quality capture fills in on
        # the next pass instead of staying blank forever.
        if (-not [string]::IsNullOrWhiteSpace($Quality)) {
            if ($null -eq $existing.PSObject.Properties['Quality']) {
                $existing | Add-Member -NotePropertyName Quality -NotePropertyValue $Quality
            } else {
                $existing.Quality = $Quality
            }
            Save-PendingReTagEntries -Entries $entries
        }
        return
    }
'@
    },
    @{
        Name = 'P21 Quality = $Quality   # probed video quality label (10.12.0); "" '
        Old  = @'
        AddedAt = (Get-Date).ToString("o")
    }
'@
        New  = @'
        AddedAt = (Get-Date).ToString("o")
        Quality = $Quality   # probed video quality label (10.12.0); "" = unknown, app shows nothing
    }
'@
    },
    @{
        Name = 'P22 $qualityLabel = ""   # probed video quality (10.12.0); set after'
        Old  = @'
    $tempPath = $null
'@
        New  = @'
    $tempPath = $null
    $qualityLabel = ""   # probed video quality (10.12.0); set after the probe, "" until then
'@
    },
    @{
        Name = 'P23 $qualityLabel = Get-VideoQualityLabel -MediaInfo $sourceInfo'
        Old  = @'
            return "Flagged"
        }

        # Ignore list. "leave" = never touch this file (recorded
'@
        New  = @'
            return "Flagged"
        }
        $qualityLabel = Get-VideoQualityLabel -MediaInfo $sourceInfo

        # Ignore list. "leave" = never touch this file (recorded
'@
    },
    @{
        Name = 'P24 Add-PendingReTag -Path $file.FullName -Key $Candidate.Key -Quali'
        Old  = @'
                    Add-PendingReTag -Path $file.FullName -Key $Candidate.Key
'@
        New  = @'
                    Add-PendingReTag -Path $file.FullName -Key $Candidate.Key -Quality $qualityLabel
'@
    },
    @{
        Name = 'P25 Flag-File -State $State -Candidate $Candidate -Reason (Get-NoEng'
        Old  = @'
                Flag-File -State $State -Candidate $Candidate -Reason (Get-NoEnglishAudioReason -MediaInfo $sourceInfo)
'@
        New  = @'
                Flag-File -State $State -Candidate $Candidate -Reason (Get-NoEnglishAudioReason -MediaInfo $sourceInfo) -Quality $qualityLabel
'@
    },
    @{
        Name = 'P26 Flag-File -State $State -Candidate $Candidate -Reason "An .mp4 w'
        Old  = @'
            Flag-File -State $State -Candidate $Candidate -Reason "An .mp4 with the same name already exists in the folder and Convertarr did not place it. Not overwriting it."
'@
        New  = @'
            Flag-File -State $State -Candidate $Candidate -Reason "An .mp4 with the same name already exists in the folder and Convertarr did not place it. Not overwriting it." -Quality $qualityLabel
'@
    },
    @{
        Name = 'P27 Flag-File -State $State -Candidate $Candidate -Reason ("Encode s'
        Old  = @'
                Flag-File -State $State -Candidate $Candidate -Reason ("Encode stalled twice - file may be damaged. HandBrake made no progress for {0} minute(s) on both attempts (last stall at {1:N1}%). The original was kept." -f $StallWatchdogMinutes, [double]$encode.LastPercent)
'@
        New  = @'
                Flag-File -State $State -Candidate $Candidate -Reason ("Encode stalled twice - file may be damaged. HandBrake made no progress for {0} minute(s) on both attempts (last stall at {1:N1}%). The original was kept." -f $StallWatchdogMinutes, [double]$encode.LastPercent) -Quality $qualityLabel
'@
    },
    @{
        Name = 'P28 Record-Failure -State $State -Candidate $Candidate -Reason $enco'
        Old  = @'
            Record-Failure -State $State -Candidate $Candidate -Reason $encode.Error -TempPath $tempPath
'@
        New  = @'
            Record-Failure -State $State -Candidate $Candidate -Reason $encode.Error -TempPath $tempPath -Quality $qualityLabel
            return "Failed"
        }
        if (-not [string]::IsNullOrWhiteSpace([string]$encode.Error)) {
            # A non-empty Error with no timeout/stall is
            # Convertarr-side: the progress transport failed
            # or HandBrake never started. That is a code/
            # environment error, not a bad file - it pages
            # immediately (10.12.0) instead of hiding behind
            # a misleading "exited with code -1".
            Save-HandBrakeLogArchive | Out-Null
            Record-Failure -State $State -Candidate $Candidate -Reason ([string]$encode.Error) -TempPath $tempPath -CodeError -Quality $qualityLabel
'@
    },
    @{
        Name = 'P29 Record-Failure -State $State -Candidate $Candidate -Reason ("Han'
        Old  = @'
            Record-Failure -State $State -Candidate $Candidate -Reason ("HandBrakeCLI exited with code {0} (see {1})" -f $encode.ExitCode, $see) -TempPath $tempPath
'@
        New  = @'
            Record-Failure -State $State -Candidate $Candidate -Reason ("HandBrakeCLI exited with code {0} (see {1})" -f $encode.ExitCode, $see) -TempPath $tempPath -Quality $qualityLabel
'@
    },
    @{
        Name = 'P30 Record-Failure -State $State -Candidate $Candidate -Reason ("Ver'
        Old  = @'
            Record-Failure -State $State -Candidate $Candidate -Reason ("Verification failed: {0}" -f $check.Reason) -TempPath $tempPath
'@
        New  = @'
            Record-Failure -State $State -Candidate $Candidate -Reason ("Verification failed: {0}" -f $check.Reason) -TempPath $tempPath -Quality $qualityLabel
'@
    },
    @{
        Name = 'P31 Record-Failure -State $State -Candidate $Candidate -Reason "Coul'
        Old  = @'
                Record-Failure -State $State -Candidate $Candidate -Reason "Could not move the verified output to $OutputFolder after 3 attempts" -TempPath $tempPath
'@
        New  = @'
                Record-Failure -State $State -Candidate $Candidate -Reason "Could not move the verified output to $OutputFolder after 3 attempts" -TempPath $tempPath -Quality $qualityLabel
'@
    },
    @{
        Name = 'P32 Record-Failure -State $State -Candidate $Candidate -Reason "Coul'
        Old  = @'
                Record-Failure -State $State -Candidate $Candidate -Reason "Could not place the verified output next to the original, and the Converted-folder fallback also failed" -TempPath $tempPath
'@
        New  = @'
                Record-Failure -State $State -Candidate $Candidate -Reason "Could not place the verified output next to the original, and the Converted-folder fallback also failed" -TempPath $tempPath -Quality $qualityLabel
'@
    },
    @{
        Name = 'P33 $placement = Add-Placement -State $State -OriginalPath $file.Ful'
        Old  = @'
            $placement = Add-Placement -State $State -OriginalPath $file.FullName -OutputPath $finalPath -OriginalKey $effectiveOriginalKey -OutputKey $outputKey -IgnoreConvert $convertAnyway -SourceDurationSeconds $sourceInfo.DurationSeconds -SourceVideoCodec ([string]$sourceInfo.VideoCodec) -SourceAudioLayout (Get-AudioLayoutSignature -MediaInfo $sourceInfo)
'@
        New  = @'
            $placement = Add-Placement -State $State -OriginalPath $file.FullName -OutputPath $finalPath -OriginalKey $effectiveOriginalKey -OutputKey $outputKey -IgnoreConvert $convertAnyway -SourceDurationSeconds $sourceInfo.DurationSeconds -SourceVideoCodec ([string]$sourceInfo.VideoCodec) -SourceAudioLayout (Get-AudioLayoutSignature -MediaInfo $sourceInfo) -SourceResolution $qualityLabel
'@
    },
    @{
        Name = 'P34 Record-Failure -State $State -Candidate $Candidate -Reason ("Unk'
        Old  = @'
            Record-Failure -State $State -Candidate $Candidate -Reason ("Unknown Mode '{0}' - refusing to place or delete anything" -f $Mode) -TempPath $tempPath
'@
        New  = @'
            Record-Failure -State $State -Candidate $Candidate -Reason ("Unknown Mode '{0}' - refusing to place or delete anything" -f $Mode) -TempPath $tempPath -CodeError -Quality $qualityLabel
'@
    },
    @{
        Name = 'P35 Record-Failure -State $State -Candidate $Candidate -Reason ("Une'
        Old  = @'
        Record-Failure -State $State -Candidate $Candidate -Reason ("Unexpected error: $_") -TempPath $null
'@
        New  = @'
        Record-Failure -State $State -Candidate $Candidate -Reason ("Unexpected error: $_") -TempPath $null -CodeError -Quality $qualityLabel
'@
    },
    @{
        Name = 'P36 Drain-time trust re-check (10.12.0): a'
        Old  = @'
                        if (@($script:PendingJoins).Count -gt 0) {
                            $batchTotal += @($script:PendingJoins).Count
'@
        New  = @'
                        if (@($script:PendingJoins).Count -gt 0) {
                            # Drain-time trust re-check (10.12.0): a
                            # placement recorded after a join was
                            # discovered still never enters the queue
                            # (the snapshot rebuild below drops it too).
                            $script:PendingJoins = @($script:PendingJoins | Where-Object { -not (Test-TrustedOutputExcluded -State $state -File $_.File) })
                        }
                        if (@($script:PendingJoins).Count -gt 0) {
                            $batchTotal += @($script:PendingJoins).Count
'@
    }
)
# === END GENERATED PATCHES ===

if ($PayloadState -ne "complete") {
    Write-Host "ERROR: patch payload is incomplete (PayloadState='$PayloadState'). No changes written." -ForegroundColor Red
    Write-Host "Regenerate from the encoder masters:" -ForegroundColor Red
    Write-Host "  python updater_app\make_patches.py Encode-Automation-v10.10.0.ps1 Encode-Automation-v10.11.0.ps1 --ps-fallback Update-to-v10.11.0.ps1" -ForegroundColor Red
    exit 1
}

$backup = "$Target.bak-v10110"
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
            Write-Host "Smart App Control blocked the automatic restart. Double-click Convertarr.exe (or the Start Menu shortcut) to start Convertarr 10.12.0, then press Enter here" -ForegroundColor Yellow
            [void](Read-Host "Smart App Control blocked the automatic restart. Double-click Convertarr.exe (or the Start Menu shortcut) to start Convertarr 10.12.0, then press Enter here")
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
