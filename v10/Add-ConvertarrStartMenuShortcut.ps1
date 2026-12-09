# Add-ConvertarrStartMenuShortcut.ps1 - Start Menu entry for Convertarr (Dec 7, 2026)
# Creates Start Menu > Programs > Convertarr shortcut launching Convertarr.exe
# (starts the tray app + encoder hidden and serves the web UI; use the tray
# menu's "Open Web Interface" or browse to http://127.0.0.1:6969/).
# Run once:  powershell -ExecutionPolicy Bypass -File C:\EncodeAutomation\v10\Add-ConvertarrStartMenuShortcut.ps1

$ErrorActionPreference = "Stop"
$Exe = "C:\EncodeAutomation\v10\Convertarr.exe"
if (-not (Test-Path -LiteralPath $Exe)) {
    Write-Host "Convertarr.exe not found. Run Build-ConvertarrExe.ps1 first."
    exit 1
}
$StartMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$ShortcutPath = Join-Path $StartMenu "Convertarr.lnk"

$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($ShortcutPath)
$sc.TargetPath = $Exe
$sc.Arguments = "--install-dir C:\EncodeAutomation --open"
$sc.WorkingDirectory = "C:\EncodeAutomation\v10"
$sc.IconLocation = "$Exe,0"
$sc.Description = "Convertarr - start the tray app and web interface"
$sc.Save()

Write-Host "Start Menu shortcut created: $ShortcutPath"
Write-Host "Press the Windows key, type Convertarr, and launch it any time - no PowerShell, no reboot."
