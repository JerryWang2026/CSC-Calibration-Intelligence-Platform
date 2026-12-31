# One-time setup (current user, no admin): register the csc-refresh: link used by the dashboard's refresh button,
# the csc-mail: link used by the onsite "✉ 发给 ..." buttons, and put a "Refresh CSC Dashboard" shortcut on the desktop.
# Re-run after moving the repo or changing the Python install.
$script = Join-Path $PSScriptRoot "refresh.ps1"
$ps = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$args_ = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Minimized -File `"$script`""

$key = "HKCU:\Software\Classes\csc-refresh"
New-Item -Path "$key\shell\open\command" -Force | Out-Null
Set-ItemProperty -Path $key -Name "(default)" -Value "URL:CSC dashboard refresh"
Set-ItemProperty -Path $key -Name "URL Protocol" -Value ""
Set-ItemProperty -Path "$key\shell\open\command" -Name "(default)" -Value "`"$ps`" $args_ `"%1`""

$python = (Get-Command python -ErrorAction Stop).Source
$pythonw = Join-Path (Split-Path -Parent $python) "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = $python }
$mail = Join-Path $PSScriptRoot "onsite_mail.py"
$key = "HKCU:\Software\Classes\csc-mail"
New-Item -Path "$key\shell\open\command" -Force | Out-Null
Set-ItemProperty -Path $key -Name "(default)" -Value "URL:CSC onsite mail"
Set-ItemProperty -Path $key -Name "URL Protocol" -Value ""
Set-ItemProperty -Path "$key\shell\open\command" -Name "(default)" -Value "`"$pythonw`" `"$mail`" `"%1`""

$lnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "Refresh CSC Dashboard.lnk"
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$s.TargetPath = $ps
$s.Arguments = "$args_ -Open"
$s.WorkingDirectory = Split-Path -Parent $PSScriptRoot
$s.IconLocation = "$env:SystemRoot\System32\shell32.dll,238"
$s.Save()
Write-Host "Registered csc-refresh: and csc-mail: links and created $lnk"
