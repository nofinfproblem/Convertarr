# Set-ConvertarrAutoStart.ps1 - Convertarr v10 logon auto-start (Dec 7, 2026)
# Creates a logon scheduled task that starts the v10 tray app, preferring
# Convertarr.exe (so Windows labels the tray entry "Convertarr") and falling
# back to pythonw -m convertarr_app when the exe has not been built.
# Also disables the old "Encode Automation" logon task so the app owns the encoder.
# Run once, from PowerShell:  powershell -ExecutionPolicy Bypass -File C:\EncodeAutomation\v10\Set-ConvertarrAutoStart.ps1
# Undo: re-enable "Encode Automation" and disable "Convertarr v10" in Task Scheduler.
# Rollback from the exe: delete Convertarr.exe and re-run this script (pythonw fallback).

$ErrorActionPreference = "Stop"
$InstallDir = "C:\EncodeAutomation"
$AppDir     = Join-Path $InstallDir "v10"
$ExePath    = Join-Path $AppDir "Convertarr.exe"
$Pythonw    = Join-Path $env:LOCALAPPDATA "Programs\Python\Python315\pythonw.exe"

if (Test-Path -LiteralPath $ExePath) {
    $action = New-ScheduledTaskAction -Execute $ExePath -Argument "--install-dir $InstallDir" -WorkingDirectory $AppDir
    $mode = "Convertarr.exe"
} else {
    if (-not (Test-Path -LiteralPath $Pythonw)) {
        $cmd = Get-Command pythonw -ErrorAction SilentlyContinue
        if ($cmd) { $Pythonw = $cmd.Source }
    }
    if (-not (Test-Path -LiteralPath $Pythonw)) {
        Write-Host "Convertarr.exe not found and pythonw.exe not found. Build the exe (Build-ConvertarrExe.ps1) or install Python 3.15, then re-run."
        exit 1
    }
    if (-not (Test-Path -LiteralPath (Join-Path $AppDir "convertarr_app"))) {
        Write-Host "convertarr_app not found under $AppDir. Extract the v10 package first."
        exit 1
    }
    $action = New-ScheduledTaskAction -Execute $Pythonw -Argument "-m convertarr_app --install-dir $InstallDir" -WorkingDirectory $AppDir
    $mode = "pythonw -m convertarr_app"
}

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName "Convertarr v10" -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Write-Host "Scheduled task 'Convertarr v10' created (logon, via $mode)."

$old = Get-ScheduledTask -TaskName "Encode Automation" -ErrorAction SilentlyContinue
if ($old) {
    Disable-ScheduledTask -TaskName "Encode Automation" | Out-Null
    Write-Host "Old 'Encode Automation' logon task disabled (the v10 app now starts the encoder hidden)."
} else {
    Write-Host "No 'Encode Automation' logon task found; nothing to disable."
}

Write-Host ""
Write-Host "Done. After the next reboot/logon, the tray app starts itself and brings the encoder up hidden."
Write-Host "To start it right now without rebooting:  Start-ScheduledTask -TaskName 'Convertarr v10'"
