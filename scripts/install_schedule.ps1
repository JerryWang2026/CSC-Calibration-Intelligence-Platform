# Register (or remove) the daily refresh as a Windows scheduled task for the current user.
#   powershell -File scripts\install_schedule.ps1 [-At 08:30]    install / update
#   powershell -File scripts\install_schedule.ps1 -Remove        uninstall
# StartWhenAvailable: if the PC was off at the scheduled time, the task runs as soon as it is back.
param([string]$At = "08:30", [switch]$Remove)

$name = "CSC Calibration Daily Refresh"
if ($Remove) { Unregister-ScheduledTask -TaskName $name -Confirm:$false; exit }

$script = Join-Path $PSScriptRoot "run_daily.ps1"
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`" -Open"
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Get-ScheduledTask -TaskName $name | Select-Object TaskName, State
