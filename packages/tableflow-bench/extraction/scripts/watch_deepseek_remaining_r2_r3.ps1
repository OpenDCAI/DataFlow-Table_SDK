param(
    [string]$QueueDirectory = "packages/tableflow-bench/extraction/results/deepseek_remaining_r2_r3_queue_20260927",
    [ValidateRange(5, 3600)]
    [int]$RefreshSeconds = 60
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$queueRoot = if ([IO.Path]::IsPathRooted($QueueDirectory)) { $QueueDirectory } else { Join-Path $projectRoot $QueueDirectory }
$statePath = Join-Path $queueRoot "queue_state.json"
$resultsRoot = Join-Path $projectRoot "packages/tableflow-bench/extraction/results"
$stages = @(
    @{ name = "spider-r2"; directory = "spider2_dbt_deepseek_formal_r2_harness20_20260927"; kind = "spider" },
    @{ name = "spider-r3"; directory = "spider2_dbt_deepseek_formal_r3_harness20_20260927"; kind = "spider" },
    @{ name = "bird-r2"; directory = "bird_zcloud_deepseek_v4_flash_fair_r2_20260927"; kind = "bird" },
    @{ name = "bird-r3"; directory = "bird_zcloud_deepseek_v4_flash_fair_r3_20260927"; kind = "bird" }
)

function Read-Json([string]$Path) {
    try { if (Test-Path -LiteralPath $Path) { return Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json } }
    catch { }
    return $null
}

function Get-SpiderProgress([string]$Root) {
    $latest = @{}
    Get-ChildItem -LiteralPath $Root -Recurse -Filter "*.jsonl" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @("our.jsonl", "claude-code.jsonl", "codex.jsonl") } |
        ForEach-Object {
            try {
                foreach ($line in [IO.File]::ReadLines($_.FullName, [Text.UTF8Encoding]::new($false))) {
                    if ([string]::IsNullOrWhiteSpace($line)) { continue }
                    try { $record = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json } catch { continue }
                    $latest["$($record.backend)/$($record.task_id)"] = $record
                }
            }
            catch { }
        }
    $values = @($latest.Values)
    return [pscustomobject]@{
        Records = $values.Count
        Delivered = @($values | Where-Object { $_.error_class -notin @("agent_failure", "infra_failure") }).Count
        AgentFailure = @($values | Where-Object { $_.error_class -eq "agent_failure" }).Count
        InfraFailure = @($values | Where-Object { $_.error_class -eq "infra_failure" }).Count
    }
}

while ($true) {
    Clear-Host
    Write-Host "DeepSeek remaining r2/r3 evaluation queue" -ForegroundColor Cyan
    Write-Host (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
    $queue = Read-Json $statePath
    if ($queue) {
        Write-Host "Queue: $($queue.status) | active stage: $($queue.stage)" -ForegroundColor Yellow
        if ($queue.detail) { Write-Host "Detail: $($queue.detail)" -ForegroundColor Red }
    }
    else { Write-Host "Queue state has not been created." -ForegroundColor Yellow }
    Write-Host ""

    foreach ($stage in $stages) {
        $root = Join-Path $resultsRoot $stage.directory
        $state = Read-Json (Join-Path $root "parallel_queue_state.json")
        if (-not $state) {
            Write-Host ("{0,-10} not started" -f $stage.name) -ForegroundColor DarkGray
            continue
        }
        if ($stage.kind -eq "spider") {
            $progress = Get-SpiderProgress $root
            $workers = @($state.workers).Count
            Write-Host ("{0,-10} {1,-22} workers {2,-2} concurrency {3,-2} records {4,3}/201 delivered {5,3} agent-fail {6,3} infra {7,3}" -f $stage.name, $state.status, $workers, $state.agent_concurrency_limit, $progress.Records, $progress.Delivered, $progress.AgentFailure, $progress.InfraFailure)
        }
        else {
            $ranges = @($state.ranges) -join ", "
            Write-Host ("{0,-10} {1,-22} ranges {2}" -f $stage.name, $state.status, $ranges)
        }
    }
    Write-Host ""
    Write-Host "This monitor follows the queue automatically. Ctrl+C closes only this window." -ForegroundColor DarkGray
    Start-Sleep -Seconds $RefreshSeconds
}
