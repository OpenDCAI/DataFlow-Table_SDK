param(
    [string]$QueueDirectory = "packages/tableflow-bench/extraction/results/deepseek_completion_r2_r3_20260928",
    [ValidateRange(5, 3600)]
    [int]$RefreshSeconds = 30
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$queueRoot = if ([IO.Path]::IsPathRooted($QueueDirectory)) { $QueueDirectory } else { Join-Path $projectRoot $QueueDirectory }
$resultsRoot = Join-Path $projectRoot "packages/tableflow-bench/extraction/results"

function Read-Json([string]$Path) {
    try { if (Test-Path -LiteralPath $Path) { return Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json } } catch { }
    return $null
}

function Get-BirdCounts([string]$Directory) {
    $latest = @{}
    Get-ChildItem -LiteralPath $Directory -Recurse -Filter "*.jsonl" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @("our.jsonl", "claude-code.jsonl", "codex.jsonl") } | ForEach-Object {
        try {
            foreach ($line in [IO.File]::ReadLines($_.FullName, [Text.UTF8Encoding]::new($false))) {
                if ([string]::IsNullOrWhiteSpace($line)) { continue }
                try { $r = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json } catch { continue }
                if ($r.backend -and $r.task_id) { $latest["$($r.backend)/$($r.task_id)"] = $r }
            }
        } catch { }
    }
    foreach ($backend in @("our", "claude-code", "codex")) {
        $rows = @($latest.Values | Where-Object { $_.backend -eq $backend })
        $valid = @($rows | Where-Object { $_.error_class -ne "infra_failure" })
        $infra = @($rows | Where-Object { $_.error_class -eq "infra_failure" })
        Write-Host ("  {0,-12} valid {1,3}/300  pending-infra {2,3}" -f $backend, $valid.Count, $infra.Count)
    }
}

function Show-BirdWorkerActivity([string]$Directory) {
    $workerRoot = "${Directory}_workers"
    if (-not (Test-Path -LiteralPath $workerRoot)) { return }
    $logs = Get-ChildItem -LiteralPath $workerRoot -Recurse -File -Filter "batch_*.stdout.log" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 8
    foreach ($log in $logs) {
        $recent = @()
        try { $recent = Select-String -LiteralPath $log.FullName -Pattern "\[a-interact\].*(starting/resuming|attempt)|completed through" | Select-Object -Last 1 } catch { }
        $summary = if ($recent) { $recent.Line.Trim() } else { "no task line recorded" }
        $age = [Math]::Round(((Get-Date) - $log.LastWriteTime).TotalMinutes, 1)
        $state = if ($age -lt 3) { "active/recent" } else { "last write ${age}m ago" }
        Write-Host ("    {0,-30} {1,-18} {2}" -f $log.Directory.Name, $state, $summary) -ForegroundColor DarkGray
    }
}

while ($true) {
    Clear-Host
    Write-Host "DeepSeek r2/r3 completion progress" -ForegroundColor Cyan
    Write-Host (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
    $state = Read-Json (Join-Path $queueRoot "completion_state.json")
    $guardState = Read-Json (Join-Path $resultsRoot "bird_zcloud_deepseek_v4_flash_fair_r3_20260927/guarded_recovery_state.json")
    if ($state) {
        Write-Host ("Stage: {0} | state: {1}" -f $state.stage, $state.status) -ForegroundColor Yellow
        if ($state.detail) { Write-Host ("Detail: {0}" -f $state.detail) -ForegroundColor DarkYellow }
    } else { Write-Host "Queue state has not been created." -ForegroundColor Yellow }
    if ($guardState) {
        Write-Host ("BIRD r3 guardian: {0}; pass {1}/{2}; remaining infra {3}" -f $guardState.status, $guardState.pass, $guardState.max_passes, $guardState.remaining_infra) -ForegroundColor Cyan
        if ($guardState.infra_before -ne $null -or $guardState.infra_after -ne $null) {
            Write-Host ("  infra: before {0}; after {1}" -f $guardState.infra_before, $guardState.infra_after) -ForegroundColor DarkCyan
        }
    }
    Write-Host ""
    foreach ($name in @("bird_zcloud_deepseek_v4_flash_fair_r2_20260927", "bird_zcloud_deepseek_v4_flash_fair_r3_20260927")) {
        Write-Host $name -ForegroundColor Green
        $runDirectory = Join-Path $resultsRoot $name
        Get-BirdCounts $runDirectory
        Show-BirdWorkerActivity $runDirectory
    }
    $spider = Join-Path $resultsRoot "spider2_dbt_deepseek_formal_r3_harness20_20260928"
    $spiderState = Read-Json (Join-Path $spider "parallel_queue_state.json")
    Write-Host ""
    if ($spiderState) { Write-Host ("Spider r3: {0}; workers {1}" -f $spiderState.status, @($spiderState.workers).Count) -ForegroundColor Green }
    else { Write-Host "Spider r3: waiting for BIRD recovery." -ForegroundColor DarkGray }
    Write-Host ""
    Write-Host "Refreshing every $RefreshSeconds seconds. Ctrl+C closes only this monitor." -ForegroundColor DarkGray
    Start-Sleep -Seconds $RefreshSeconds
}
