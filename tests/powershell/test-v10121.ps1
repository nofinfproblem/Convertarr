# Convertarr 10.12.1 harness (bundled-tools release, encoder side):
# Directed items, Dec 2026:
# 0. Bundled tools: bare tool names in config resolve to the
#    tools folder beside the encoder first (the Setup exe
#    installs HandBrakeCLI/ffmpeg/ffprobe there), then PATH;
#    explicit paths are used as-is. A fresh install encodes
#    with no manual tool step.
# Patch 15 behaviors carry forward unchanged:
# 1. Code-error encode failures email immediately on first
#    occurrence - the Dec 8 'Stalled' crash (a code defect)
#    burned retries silently until the final-attempt flag
#    alert. Ordinary file failures keep emailing only at
#    the final attempt.
# 2. Join-time trust check: a Convertarr output landing
#    mid-batch rejoined the queue on Dec 8 (movies AND One
#    Piece episodes - timing, not file type) and only
#    skipped at Processing. Eligibility now evaluates trust
#    at join/scan time.
# 5. Video-quality capture for Needs Attention rows: the
#    probe's dimensions become a label recorded on pending
#    re-tag entries, flags and placements.
# This harness proves: a simulated code error sends exactly
# one immediate email (first occurrence per signature), an
# ordinary failure sends none until the final attempt flags
# it, mid-batch placements (movie + show episode, gate-pass
# + below-gate) never join the queue while re-queued and
# re-grabbed files still do, and the quality label renders
# from probe data only.
$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$Files = (Resolve-Path (Join-Path $PSScriptRoot "../..")).Path
$Master = "$Files/Encode-Automation-v10.12.1.ps1"
$PrevMaster = "$Files/Encode-Automation-v10.12.0.ps1"
$PatchesJson = "$Files/v10/updater_app/patches.json"
$Fallback = "$Files/Update-to-v10.12.1.ps1"

$script:pass = 0; $script:fail = 0
function Check {
    param([string]$Name, [bool]$Ok)
    if ($Ok) { $script:pass++; Write-Host "PASS: $Name" }
    else { $script:fail++; Write-Host "FAIL: $Name" }
}

# ---- static / AST asserts ----
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Master, [ref]$tokens, [ref]$errors)
Check "static: master parses clean" ($errors.Count -eq 0)
$text = [System.IO.File]::ReadAllText($Master)
Check "static: version is 10.12.1" ($text.Contains('$ScriptVersion = "10.12.1"'))
Check "static: 10.12.0-stamped configs stay migrated" ($text.Contains('"10.10.0", "10.11.0", "10.12.0", "10.12.1"))'))
Check "static: fresh stamp is 10.12.1" ($text.Contains('ModeMigration = "10.12.1"'))
Check "static: bundled tool resolution present" ($text.Contains('function Resolve-ToolPath') -and $text.Contains('$HandBrakeCLI = Resolve-ToolPath $HandBrakeCLI') -and $text.Contains('$FFprobe      = Resolve-ToolPath $FFprobe') -and $text.Contains('$FFmpeg       = Resolve-ToolPath $FFmpeg'))
Check "static: tool-not-found message names the Setup exe" ($text.Contains('re-run the Convertarr Setup exe to restore them'))
Check "static: code-error machinery present" ($text.Contains('function Send-CodeErrorEmail') -and $text.Contains('function Get-CodeErrorSignature') -and $text.Contains('[switch]$CodeError'))
Check "static: catch-all pages as code error" ($text.Contains('-Reason ("Unexpected error: $_") -TempPath $null -CodeError'))
Check "static: transport/start branch pages as code error" ($text.Contains('Convertarr-side: the progress transport failed'))
Check "static: ordinary exit-code failure does not page" (-not ($text -match 'HandBrakeCLI exited with code[^\n]*-CodeError'))
Check "static: join-time trust helper present" ($text.Contains('function Test-TrustedOutputExcluded'))
Check "static: trust checked at join candidate + walk + drain" ($text.Contains('Test-TrustedOutputExcluded -State $Context.State') -and $text.Contains('Test-TrustedOutputExcluded -State $State -File $file') -and $text.Contains('Drain-time trust re-check (10.12.0)'))
Check "static: Processing-time trust skip kept" ($text.Contains('SKIPPED (trusted Convertarr output)'))
Check "static: quality capture present" ($text.Contains('function Get-VideoQualityLabel') -and $text.Contains('SourceResolution') -and $text.Contains('VideoWidth'))
Check "static: Patch 14 machinery intact" ($text.Contains('function New-EncodeResult') -and $text.Contains('[runspacefactory]::CreateRunspace()') -and $text.Contains('watchdog errors never fail an encode') -and $text.Contains('function Invoke-AttentionResetPatch14'))
Check "static: no raw result hashtable returns left" (-not $text.Contains('return @{ ExitCode'))
Check "static: no stray 10.12.0 ScriptVersion left" (-not $text.Contains('$ScriptVersion = "10.12.0"'))
$bytes = [System.IO.File]::ReadAllBytes($Master)
Check "static: master ASCII-only" (@($bytes | Where-Object { $_ -gt 127 }).Count -eq 0)

function Get-FunctionText {
    param([string]$Name)
    $fn = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $Name
    }, $true)
    if ($null -eq $fn) { throw "function $Name not found in master" }
    return $fn.Extent.Text
}

# ---- stubs + sim dir ----
$script:StubLog = [System.Collections.ArrayList]::Synchronized([System.Collections.ArrayList]::new())
$script:SentEmails = [System.Collections.ArrayList]::Synchronized([System.Collections.ArrayList]::new())
function Write-Log { param([string]$Message, [string]$Level = "INFO") [void]$script:StubLog.Add($Message) }
function Send-NotificationEmail {
    param([Parameter(Mandatory = $true)][string]$Subject, [Parameter(Mandatory = $true)][string]$Body)
    [void]$script:SentEmails.Add(@{ Subject = $Subject; Body = $Body })
}
function Test-FileStable { param([System.IO.FileInfo]$File) return $true }
function Test-FileLocked { param([string]$Path) return $false }
function Sort-QueueByRecentPriority { param($Candidates) return @($Candidates) }

$simDir = Join-Path ([System.IO.Path]::GetTempPath()) ("convertarr-v10121-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $simDir | Out-Null
$LogFile = Join-Path $simDir "encode-automation.log"
$MaxRetries = 3
$script:BatchFlags = @()

# ---- load the real functions under test ----
foreach ($fn in @("Get-JsonProperty", "Get-PlacementField", "Get-OriginalKeyParts",
                  "Get-FileKey", "Get-RetryCounts", "Remove-Retry", "Add-Retry",
                  "Add-Flagged", "Get-CodeErrorSignature", "Send-CodeErrorEmail",
                  "Get-VideoQualityLabel", "Record-Failure",
                  "Resolve-ToolPath",
                  "Test-ConvertarrTrustedOutput", "Test-TrustedOutputExcluded",
                  "Get-EligibleFiles",
                  "Get-PendingReTagEntries", "Save-PendingReTagEntries",
                  "Add-PendingReTag", "New-EncodeResult", "Get-EncodeResultField",
                  "ConvertTo-EncodeResult")) {
    Invoke-Expression (Get-FunctionText $fn)
}
# Test-JoinCandidateEligible matches watch folders with a
# literal "\" separator (correct on Windows, its target).
# This harness runs on Linux pwsh, so shim that one line to
# the platform separator - identical behavior on Windows.
$joinFnText = (Get-FunctionText "Test-JoinCandidateEligible").Replace(
    '($root + "\",', '($root + [System.IO.Path]::DirectorySeparatorChar,')
Invoke-Expression $joinFnText
# The script-scope registries the extracted functions close over.
$script:CodeErrorEmailedSignatures = @{}
$script:TrustedJoinSkipsLogged = @{}

function New-TestState {
    return [pscustomobject]@{
        Processed = @(); Flagged = @(); Retries = @(); Placements = @()
    }
}
function New-Candidate {
    param([string]$Path)
    $fi = Get-Item -LiteralPath $Path
    return @{ File = $fi; Key = (Get-FileKey -File $fi); WatchFolder = $simDir }
}

# ---- 1. code-error paging ----
$moviePath = Join-Path $simDir "Faces of Death V (2026).mkv"
[System.IO.File]::WriteAllBytes($moviePath, [byte[]](1..64))
$state1 = New-TestState
$cand1 = New-Candidate $moviePath
$stalledReason = "Unexpected error: The property 'Stalled' cannot be found on this object."
Record-Failure -State $state1 -Candidate $cand1 -Reason $stalledReason -TempPath $null -CodeError -Quality "1080p - 1920x1080 - h264"
Check "code-error: first occurrence sends exactly one email" ($script:SentEmails.Count -eq 1)
Check "code-error: subject names CODE ERROR + file" ($script:SentEmails[0].Subject -like "*CODE ERROR*Faces of Death V*")
Check "code-error: body carries the error + attempt" ($script:SentEmails[0].Body.Contains("Stalled") -and $script:SentEmails[0].Body.Contains("attempt 1 of 3"))

# Same defect, second file: no second page (first occurrence
# per signature), but the failure is still recorded.
$movie2Path = Join-Path $simDir "Little Italy (2018).mkv"
[System.IO.File]::WriteAllBytes($movie2Path, [byte[]](1..64))
$cand2 = New-Candidate $movie2Path
Record-Failure -State $state1 -Candidate $cand2 -Reason $stalledReason -TempPath $null -CodeError
Check "code-error: same signature on second file does not re-page" ($script:SentEmails.Count -eq 1)
Check "code-error: second file failure still recorded for retry" (@($state1.Retries | Where-Object { $_.Key -eq $cand2.Key }).Count -eq 1)

# A different code error is a new first occurrence.
Record-Failure -State $state1 -Candidate $cand2 -Reason "Progress transport failed during the encode: pipe broken" -TempPath $null -CodeError
Check "code-error: distinct signature pages again" ($script:SentEmails.Count -eq 2)

# Signature normalization: digits + file names collapse.
$sigA = Get-CodeErrorSignature -Reason "Unexpected error: index 42 out of range in C:\x\A.mkv" -Path "C:\x\A.mkv"
$sigB = Get-CodeErrorSignature -Reason "Unexpected error: index 7 out of range in C:\x\B.mkv" -Path "C:\x\B.mkv"
Check "code-error: signature normalizes digits + paths" ($sigA -eq $sigB)

# ---- ordinary failures: silent until the final attempt ----
$state2 = New-TestState
$cand3 = New-Candidate $moviePath
$emailsBefore = $script:SentEmails.Count
Record-Failure -State $state2 -Candidate $cand3 -Reason "HandBrakeCLI exited with code 3 (see log)" -TempPath $null -Quality "720p - 1280x720 - h264"
Check "ordinary: attempt 1 sends no email" ($script:SentEmails.Count -eq $emailsBefore)
Record-Failure -State $state2 -Candidate $cand3 -Reason "HandBrakeCLI exited with code 3 (see log)" -TempPath $null -Quality "720p - 1280x720 - h264"
Check "ordinary: attempt 2 sends no email" ($script:SentEmails.Count -eq $emailsBefore)
Check "ordinary: not flagged before final attempt" (@($state2.Flagged).Count -eq 0)
Record-Failure -State $state2 -Candidate $cand3 -Reason "HandBrakeCLI exited with code 3 (see log)" -TempPath $null -Quality "720p - 1280x720 - h264"
Check "ordinary: final attempt flags (batch alert path)" (@($state2.Flagged).Count -eq 1 -and @($script:BatchFlags).Count -ge 1)
Check "ordinary: final attempt still sends no immediate email" ($script:SentEmails.Count -eq $emailsBefore)
Check "ordinary: flag carries the probed quality" ($state2.Flagged[0].Quality -eq "720p - 1280x720 - h264")

# ---- 2. join-time trust ----
$watch = Join-Path $simDir "watch"
New-Item -ItemType Directory -Path $watch | Out-Null
$movieOut = Join-Path $watch "Chief of Station (2024).mp4"
$epOut = Join-Path $watch "One Piece - S23E01.mp4"
$foreign = Join-Path $watch "New Arrival (2026).mkv"
[System.IO.File]::WriteAllBytes($movieOut, [byte[]](1..128))
[System.IO.File]::WriteAllBytes($epOut, [byte[]](1..96))
[System.IO.File]::WriteAllBytes($foreign, [byte[]](1..32))
$movieFi = Get-Item -LiteralPath $movieOut
$epFi = Get-Item -LiteralPath $epOut
$state3 = New-TestState
# Movie, gate-pass placement (replaced + unmonitored).
$state3.Placements += [pscustomobject]@{
    OriginalPath = (Join-Path $watch "Chief of Station (2024).mkv")
    OutputPath = $movieOut
    OutputKey = (Get-FileKey -File $movieFi)
    UnmonitorStatus = "Done"; ReplaceStatus = "Deleted"; RequeuedAt = ""
}
# Show episode, below-gate placement (both files kept).
$state3.Placements += [pscustomobject]@{
    OriginalPath = (Join-Path $watch "One Piece - S23E01.mkv")
    OutputPath = $epOut
    OutputKey = (Get-FileKey -File $epFi)
    UnmonitorStatus = "BelowGate"; ReplaceStatus = "Pending"; RequeuedAt = ""
}
$ctx = @{
    State = $state3
    ProcessedKeys = @{}; FlaggedKeys = @{}; RetryCounts = @{}; PendingKeys = @{}
    QueuedPaths = @()
}
$WatchFolders = @($watch)
$OutputFolder = "FILL-IN"
$MediaExtensions = @(".mkv", ".mp4")

Check "join: gate-pass movie output does not join" ($null -eq (Test-JoinCandidateEligible -File $movieFi -Context $ctx))
Check "join: below-gate episode output does not join" ($null -eq (Test-JoinCandidateEligible -File $epFi -Context $ctx))
Check "join: foreign file still joins" ($null -ne (Test-JoinCandidateEligible -File (Get-Item -LiteralPath $foreign) -Context $ctx))

# Full walk (the join scan's 15-minute path + main scan):
# only the foreign file is eligible.
$eligible = @(Get-EligibleFiles -State $state3 -ProcessedKeys @{} -FlaggedKeys @{} -RetryCounts @{} -PendingKeys @{})
Check "walk: trusted outputs excluded, foreign kept" ($eligible.Count -eq 1 -and $eligible[0].File.Name -eq "New Arrival (2026).mkv")

# Re-queued placement (compliance re-conversion) must join.
$state3.Placements[0].RequeuedAt = (Get-Date).ToString("o")
Check "join: re-queued movie output joins again" ($null -ne (Test-JoinCandidateEligible -File $movieFi -Context $ctx))
$state3.Placements[0].RequeuedAt = ""

# Re-grab: same path, different bytes - not trusted, joins.
[System.IO.File]::WriteAllBytes($movieOut, [byte[]](1..200))
$movieFi2 = Get-Item -LiteralPath $movieOut
Check "join: size-changed re-grab at output path joins" ($null -ne (Test-JoinCandidateEligible -File $movieFi2 -Context $ctx))

# Drain re-check shape: filtering PendingJoins drops trusted.
[System.IO.File]::WriteAllBytes($movieOut, [byte[]](1..128))
$movieFi3 = Get-Item -LiteralPath $movieOut
$pending = @(@{ File = $movieFi3 }, @{ File = (Get-Item -LiteralPath $foreign) })
$drained = @($pending | Where-Object { -not (Test-TrustedOutputExcluded -State $state3 -File $_.File) })
Check "drain: trusted join dropped, foreign kept" ($drained.Count -eq 1 -and $drained[0].File.Name -eq "New Arrival (2026).mkv")
$trustLogs = @($script:StubLog | Where-Object { $_ -like "*join-time trust check*" })
Check "join: exclusion logged once per path" ($trustLogs.Count -ge 1 -and $trustLogs.Count -le 3)

# ---- 5. quality label ----
Check "quality: 1080p label" ((Get-VideoQualityLabel -MediaInfo @{ VideoWidth = 1920; VideoHeight = 1080; VideoCodec = "h264" }) -eq "1080p - 1920x1080 - h264")
Check "quality: 720p label (the NCIS case)" ((Get-VideoQualityLabel -MediaInfo @{ VideoWidth = 1280; VideoHeight = 720; VideoCodec = "h264" }) -eq "720p - 1280x720 - h264")
Check "quality: 2160p label" ((Get-VideoQualityLabel -MediaInfo @{ VideoWidth = 3840; VideoHeight = 2160; VideoCodec = "hevc" }) -eq "2160p - 3840x2160 - hevc")
Check "quality: 480p label" ((Get-VideoQualityLabel -MediaInfo @{ VideoWidth = 854; VideoHeight = 480; VideoCodec = "h264" }) -eq "480p - 854x480 - h264")
Check "quality: no dimensions -> empty (app shows nothing)" ((Get-VideoQualityLabel -MediaInfo @{ VideoWidth = $null; VideoHeight = $null; VideoCodec = "h264" }) -eq "")
Check "quality: null probe -> empty" ((Get-VideoQualityLabel -MediaInfo $null) -eq "")

# Pending re-tag quality refresh on re-scan.
$PendingReTagFile = Join-Path $simDir "pending-retag.json"
"[]" | Set-Content -Path $PendingReTagFile -Encoding UTF8
Add-PendingReTag -Path $moviePath -Key "k1"
Add-PendingReTag -Path $moviePath -Key "k1" -Quality "720p - 1280x720 - h264"
$entries = @(Get-PendingReTagEntries)
Check "pending: quality refreshes on re-add, no duplicate" ($entries.Count -eq 1 -and $entries[0].Quality -eq "720p - 1280x720 - h264")

# ---- Patch 14 regression spot-check ----
$normalized = ConvertTo-EncodeResult @{ ExitCode = 0; TimedOut = $false; Error = $null }
$threw = $false; $sv = $null
try { $sv = $normalized.Stalled } catch { $threw = $true }
Check "regression: .Stalled property access still safe" (-not $threw -and $sv -eq $false)

# ---- 0. bundled tool resolution ----
$toolsDir = Join-Path $simDir "tools"
New-Item -ItemType Directory -Path $toolsDir | Out-Null
[System.IO.File]::WriteAllBytes((Join-Path $toolsDir "HandBrakeCLI.exe"), [byte[]](1..8))
[System.IO.File]::WriteAllBytes((Join-Path $toolsDir "ffprobe.exe"), [byte[]](1..8))
Check "tools: bare name resolves to bundled tools folder" ((Resolve-ToolPath "HandBrakeCLI" $simDir) -eq (Join-Path $toolsDir "HandBrakeCLI.exe"))
Check "tools: bare name with .exe resolves bundled" ((Resolve-ToolPath "ffprobe.exe" $simDir) -eq (Join-Path $toolsDir "ffprobe.exe"))
Check "tools: missing bundled tool falls back to bare name (PATH)" ((Resolve-ToolPath "ffmpeg" $simDir) -eq "ffmpeg")
$explicit = Join-Path $simDir "elsewhere\HandBrakeCLI.exe"
Check "tools: explicit path used as-is" ((Resolve-ToolPath $explicit $simDir) -eq $explicit)
Check "tools: relative path with separator used as-is" ((Resolve-ToolPath "bin\ffmpeg" $simDir) -eq "bin\ffmpeg")
Check "tools: empty value passes through" ((Resolve-ToolPath "" $simDir) -eq "")

# ---- patches byte-exact + fallback ----
$prevText = [System.IO.File]::ReadAllText($PrevMaster)
$payload = [System.IO.File]::ReadAllText($PatchesJson) | ConvertFrom-Json
Check "patches: from/to versions" ($payload.from_version -eq "10.12.0" -and $payload.to_version -eq "10.12.1")
$applied = $prevText
$patchOk = $true
foreach ($p in @($payload.patches)) {
    $count = ([regex]::Matches($applied, [regex]::Escape([string]$p.old))).Count
    if ($count -ne 1) { $patchOk = $false; Write-Host "  patch anchor x$count : $($p.name)"; break }
    $applied = $applied.Replace([string]$p.old, [string]$p.new)
}
Check "patches: apply to 10.12.0 master" $patchOk
Check "patches: reproduce 10.12.1 master byte-exact" ($applied -eq $text)
$fbTokens = $null; $fbErrors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($Fallback, [ref]$fbTokens, [ref]$fbErrors)
Check "fallback: parses clean" ($fbErrors.Count -eq 0)
$fbText = [System.IO.File]::ReadAllText($Fallback)
Check "fallback: targets 10.12.1 from 10.12.0, .bak-v10120" ($fbText.Contains('Already 10.12.1') -and $fbText.Contains('target is not 10.12.0') -and $fbText.Contains('.bak-v10120'))

Write-Host ""
Write-Host ("RESULT: {0} passed, {1} failed" -f $script:pass, $script:fail)
if ($script:fail -gt 0) { exit 1 }
