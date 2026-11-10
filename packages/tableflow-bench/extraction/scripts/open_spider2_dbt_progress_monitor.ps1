param(
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_deepseek_formal_r1_native_tool_history_20260920",
    [ValidateRange(5, 3600)]
    [int]$RefreshSeconds = 60,
    [switch]$SkipOfficialScore
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$watcher = Join-Path $PSScriptRoot "watch_spider2_dbt_progress.ps1"

if (-not (Test-Path -LiteralPath $watcher)) {
    throw "Progress monitor is missing: $watcher"
}

$resultRoot = if ([IO.Path]::IsPathRooted($ResultDirectory)) {
    $ResultDirectory
}
else {
    Join-Path $projectRoot $ResultDirectory
}
if (-not (Test-Path -LiteralPath $resultRoot)) {
    throw "Result directory does not exist: $resultRoot"
}

# This is intentionally a visible, read-only terminal for the user. It does
# not own the evaluator process, so closing it never stops a running benchmark.
$arguments = @(
    "-NoExit",
    "-ExecutionPolicy", "Bypass",
    "-Command",
    "& '$watcher' -ResultDirectory '$resultRoot' -RefreshSeconds $RefreshSeconds$(if ($SkipOfficialScore) { ' -SkipOfficialScore' } else { '' })"
)
Start-Process -FilePath "powershell.exe" -ArgumentList $arguments -WorkingDirectory $projectRoot
Write-Host "Opened Spider2-DBT progress monitor for: $resultRoot" -ForegroundColor Cyan
Write-Host "The monitor is read-only; closing it does not stop evaluation." -ForegroundColor DarkGray
