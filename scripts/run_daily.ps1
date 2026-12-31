# Daily refresh wrapper for the scheduled task and refresh.ps1; the pipeline itself lives in main.py.
# Usage: powershell -File scripts\run_daily.ps1 [-SkipFetch] [-Open]
#   -SkipFetch = Excel sources only, no APEX browser fetch; -Open = show the existing dashboard before refreshing
param([switch]$SkipFetch, [switch]$Open)

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$env:PYTHONIOENCODING = "utf-8"
if (-not $env:CSC_TRIGGER) { $env:CSC_TRIGGER = "scheduled" }

$pyArgs = @("main.py")
if ($SkipFetch) { $pyArgs += "--skip-fetch" }
# main.py opens the dashboard by default, so always pass the choice explicitly
if ($Open) { $pyArgs += "--open" } else { $pyArgs += "--no-open" }

& python @pyArgs
exit $LASTEXITCODE