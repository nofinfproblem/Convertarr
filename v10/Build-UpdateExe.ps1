# Build-UpdateExe.ps1 - RENAMED in 10.12.1.
#
# The shipped exe is now Convertarr-Setup-<version>.exe (it is
# installer + updater; "Update" confused first-time users), and
# the build script is Build-SetupExe.ps1. This forwarder keeps
# old runbooks working: it runs the real build and exits with
# its code.
$target = Join-Path $PSScriptRoot "Build-SetupExe.ps1"
if (-not (Test-Path -LiteralPath $target)) {
    Write-Host "Build-SetupExe.ps1 not found beside this script."
    exit 1
}
& $target @args
exit $LASTEXITCODE
