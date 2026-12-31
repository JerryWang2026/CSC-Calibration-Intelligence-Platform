# One-click full refresh, launched by the dashboard's refresh button (csc-refresh: link) or the desktop shortcut.
# Usage: powershell -File scripts\refresh.ps1 [-Open] [link]   (-Open = show the existing dashboard before refreshing)
param([switch]$Open, [string]$Link)

$root = Split-Path -Parent $PSScriptRoot
$host.UI.RawUI.WindowTitle = "CSC dashboard refresh"
$mutex = New-Object System.Threading.Mutex($false, "Local\CscDashboardRefresh")
if (-not $mutex.WaitOne(0)) { Write-Host "A refresh is already running."; Start-Sleep 3; exit 0 }
try {
    Write-Host "Refreshing all data (APEX, standards, matrix, onsite, report). This takes a few minutes..."
    $env:CSC_TRIGGER = "manual"  # shown on the dashboard's run log page
    $runArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", (Join-Path $PSScriptRoot "run_daily.ps1"))
    if ($Open) { $runArgs += "-Open" }
    & powershell @runArgs
    $failed = $LASTEXITCODE
    if ($failed) {
        Write-Host "`n$failed step(s) failed - open 'Run log' on the dashboard, or the newest log in $root\.local\logs" -ForegroundColor Yellow
        Read-Host "Press Enter to close"
    }
} finally { $mutex.ReleaseMutex() }
