# One-time setup (current user, no admin): register the csc-refresh: link used by the dashboard's refresh button
# and put a "Refresh CSC Dashboard" shortcut on the desktop. Re-run after moving the repo.
$script = Join-Path $PSScriptRoot "refresh.ps1"
$ps = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$args_ = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Minimized -File `"$script`""

$key = "HKCU:\Software\Classes\csc-refresh"
New-Item -Path "$key\shell\open\command" -Force | Out-Null
Set-ItemProperty -Path $key -Name "(default)" -Value "URL:CSC dashboard refresh"
Set-ItemProperty -Path $key -Name "URL Protocol" -Value ""
Set-ItemProperty -Path "$key\shell\open\command" -Name "(default)" -Value "`"$ps`" $args_ `"%1`""

$lnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "Refresh CSC Dashboard.lnk"
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$s.TargetPath = $ps
$s.Arguments = "$args_ -Open"
$s.WorkingDirectory = Split-Path -Parent $PSScriptRoot
$s.IconLocation = "$env:SystemRoot\System32\shell32.dll,238"
$s.Save()
Write-Host "Registered csc-refresh: and created $lnk"
