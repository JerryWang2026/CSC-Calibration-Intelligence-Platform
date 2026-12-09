# Daily refresh: start local PostgreSQL if needed, run every collector, regenerate the report.
# Usage: powershell -File scripts\run_daily.ps1 [-SkipFetch]   (-SkipFetch = Excel sources only, no APEX browser fetch)
param([switch]$SkipFetch)

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$logDir = Join-Path $root ".local\logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir ("run-{0:yyyyMMdd-HHmmss}.log" -f (Get-Date))

function Log($m) { ("{0:HH:mm:ss} {1}" -f (Get-Date), $m) | Tee-Object -FilePath $log -Append }

$bin = Join-Path $root ".local\pgwin\pgsql\bin"
$data = Join-Path $root ".local\pgdata-win"
& "$bin\pg_isready.exe" -h 127.0.0.1 -p 55432 | Out-Null
if ($LASTEXITCODE -ne 0) {
    Log "starting PostgreSQL"
    Remove-Item (Join-Path $data "postmaster.pid") -ErrorAction SilentlyContinue
    Start-Process -FilePath "$bin\postgres.exe" -ArgumentList "-D `"$data`" -p 55432" -WindowStyle Hidden
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep 2
        & "$bin\pg_isready.exe" -h 127.0.0.1 -p 55432 | Out-Null
        if ($LASTEXITCODE -eq 0) { break }
    }
    if ($LASTEXITCODE -ne 0) { Log "PostgreSQL did not start"; exit 1 }
}

$steps = @()
if (-not $SkipFetch) {
    $steps += , @("customer_apex", "scripts\collect_customer_apex.py", "--fetch")
    $steps += , @("internal_apex", "scripts\collect_internal_apex.py", "--fetch")
}
$steps += , @("standards", "scripts\collect_standards.py")
$steps += , @("matrix", "scripts\collect_matrix.py")
$steps += , @("onsite", "scripts\collect_onsite.py")
$steps += , @("onsite_check", "scripts\check_onsite.py")
$steps += , @("report", "scripts\report.py")

$failed = 0
foreach ($s in $steps) {
    $name = $s[0]; $pyArgs = $s[1..($s.Count - 1)]
    Log "== $name"
    $out = & python @pyArgs 2>&1 | Out-String
    $out.Trim() | Out-File -FilePath $log -Append -Encoding utf8
    if ($LASTEXITCODE -ne 0) { $failed++; Log "FAILED: $name" } else { Log "ok: $name" }
}
Log "done, failed steps: $failed"
exit $failed
