# One-click full refresh, launched by the dashboard's refresh button (csc-refresh: link) or the desktop shortcut.
# Usage: powershell -File scripts\refresh.ps1 [-Open] [link]   (-Open = open the dashboard when done)
param([switch]$Open, [string]$Link)

$root = Split-Path -Parent $PSScriptRoot
$host.UI.RawUI.WindowTitle = "CSC dashboard refresh"
$mutex = New-Object System.Threading.Mutex($false, "Local\CscDashboardRefresh")
if (-not $mutex.WaitOne(0)) { Write-Host "A refresh is already running."; Start-Sleep 3; exit 0 }
try {
    Write-Host "Refreshing all data (APEX, standards, matrix, onsite, report). This takes a few minutes..."
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "run_daily.ps1")
    $failed = $LASTEXITCODE
    if ($Open) { Start-Process (Join-Path $root ".local\reports\dashboard.html") }
    if ($failed) {
        Write-Host "`n$failed step(s) failed - see the newest log in $root\.local\logs" -ForegroundColor Yellow
        Read-Host "Press Enter to close"
    }
} finally { $mutex.ReleaseMutex() }
