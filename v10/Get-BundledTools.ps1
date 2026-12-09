# Get-BundledTools.ps1 - fetch + verify the pinned third-party
# tools Convertarr-Setup bundles (10.12.1, the one-exe release).
#
# Reads updater_app\tools-pinned.json (single source of truth for
# tool versions/URLs/SHA-256s), downloads each zip from its
# official source, verifies the SHA-256 (any mismatch fails the
# build - a tampered or truncated tool must never ship), extracts
# the listed files into updater_app\tools-src\, and writes
# tools-src\tools-manifest.json (per-exe version + SHA-256) for
# the payload. Build-SetupExe.ps1 copies tools-src into the
# payload; the GitHub workflow runs this script as its own step
# so the download/verify is visible in the CI log.
#
# Idempotent: a tools-src whose manifest already matches the pins
# is reused without re-downloading (-Force re-fetches).
#
# Run:  powershell -ExecutionPolicy Bypass -File v10\Get-BundledTools.ps1

[CmdletBinding()]
param([switch]$Force)

$ErrorActionPreference = "Stop"
$AppDir = $PSScriptRoot
if (-not $AppDir) { $AppDir = "C:\EncodeAutomation\v10" }
$UpdaterDir = Join-Path $AppDir "updater_app"
$ToolsSrc = Join-Path $UpdaterDir "tools-src"
$PinnedFile = Join-Path $UpdaterDir "tools-pinned.json"
$ManifestFile = Join-Path $ToolsSrc "tools-manifest.json"

function Get-Sha256 {
    param([string]$Path)
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

$pinned = Get-Content -LiteralPath $PinnedFile -Raw | ConvertFrom-Json

# Reuse a complete, pin-matching tools-src (local rebuilds stay fast).
if (-not $Force -and (Test-Path -LiteralPath $ManifestFile)) {
    $existing = Get-Content -LiteralPath $ManifestFile -Raw | ConvertFrom-Json
    $ok = $true
    foreach ($tool in $pinned.tools) {
        foreach ($f in $tool.files) {
            $outPath = Join-Path $ToolsSrc ($f.out -replace "/", [System.IO.Path]::DirectorySeparatorChar)
            if (-not (Test-Path -LiteralPath $outPath)) { $ok = $false; break }
            if ($f.manifest_key) {
                $entry = $existing.tools.PSObject.Properties[$f.manifest_key]
                if ($null -eq $entry -or $entry.Value.version -ne $tool.version -or
                    $entry.Value.sha256 -ne (Get-Sha256 $outPath)) { $ok = $false; break }
            }
        }
        if (-not $ok) { break }
    }
    if ($ok) {
        Write-Host "Bundled tools already staged and verified in $ToolsSrc (use -Force to re-fetch)."
        exit 0
    }
    Write-Host "Staged tools do not match the pins; re-fetching."
}

if (Test-Path -LiteralPath $ToolsSrc) { Remove-Item -LiteralPath $ToolsSrc -Recurse -Force }
New-Item -ItemType Directory -Path $ToolsSrc | Out-Null
$dlDir = Join-Path $ToolsSrc "dl"
New-Item -ItemType Directory -Path $dlDir | Out-Null

$manifestTools = [ordered]@{}
foreach ($tool in $pinned.tools) {
    $zipName = Split-Path -Leaf $tool.url
    $zipPath = Join-Path $dlDir $zipName
    Write-Host "Downloading $($tool.name) $($tool.version): $($tool.url)"
    Invoke-WebRequest -Uri $tool.url -OutFile $zipPath -UseBasicParsing
    $actual = Get-Sha256 $zipPath
    if ($actual -ne $tool.sha256.ToLowerInvariant()) {
        Write-Host "SHA-256 MISMATCH for $zipName"
        Write-Host "  expected: $($tool.sha256)"
        Write-Host "  actual:   $actual"
        Write-Host "Refusing to bundle an unverified tool."
        exit 1
    }
    Write-Host "  SHA-256 verified: $actual"
    $extractDir = Join-Path $dlDir $tool.name
    Expand-Archive -LiteralPath $zipPath -DestinationPath $extractDir -Force
    foreach ($f in $tool.files) {
        $innerPath = Join-Path $extractDir ($f.inner -replace "/", [System.IO.Path]::DirectorySeparatorChar)
        if (-not (Test-Path -LiteralPath $innerPath)) {
            Write-Host "Pinned file $($f.inner) not found in $zipName - the upstream layout changed; update tools-pinned.json."
            exit 1
        }
        $outPath = Join-Path $ToolsSrc ($f.out -replace "/", [System.IO.Path]::DirectorySeparatorChar)
        $outParent = Split-Path -Parent $outPath
        if (-not (Test-Path -LiteralPath $outParent)) { New-Item -ItemType Directory -Path $outParent -Force | Out-Null }
        Copy-Item -LiteralPath $innerPath -Destination $outPath -Force
        Write-Host "  staged $($f.out)"
        if ($f.manifest_key) {
            $manifestTools[$f.manifest_key] = [ordered]@{
                version = $tool.version
                sha256  = Get-Sha256 $outPath
            }
        }
    }
}

# Third-party notices authored in-repo ride with the licenses.
$notices = Join-Path $UpdaterDir "third-party-notices.txt"
if (Test-Path -LiteralPath $notices) {
    $licDir = Join-Path $ToolsSrc "licenses"
    if (-not (Test-Path -LiteralPath $licDir)) { New-Item -ItemType Directory -Path $licDir | Out-Null }
    Copy-Item -LiteralPath $notices -Destination (Join-Path $licDir "THIRD-PARTY-NOTICES.txt") -Force
    Write-Host "  staged licenses/THIRD-PARTY-NOTICES.txt"
}

$manifest = [ordered]@{ tools = $manifestTools }
($manifest | ConvertTo-Json -Depth 4) | Set-Content -LiteralPath $ManifestFile -Encoding UTF8
Remove-Item -LiteralPath $dlDir -Recurse -Force
Write-Host "Bundled tools staged in $ToolsSrc (manifest: $ManifestFile)"
