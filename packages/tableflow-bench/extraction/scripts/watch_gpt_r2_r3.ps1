param(
    [string]$QueueDirectory = "packages/tableflow-bench/extraction/results/gpt_completion_r2_r3_20260929",
    [ValidateRange(10, 3600)]
    [int]$RefreshSeconds = 60
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultsRoot = Join-Path $projectRoot "packages/tableflow-bench/extraction/results"
$queueRoot = if ([IO.Path]::IsPathRooted($QueueDirectory)) { $QueueDirectory } else { Join-Path $projectRoot $QueueDirectory }
$model = "gpt-5.6-terra"

function Read-Json([string]$Path) {
    try { if (Test-Path -LiteralPath $Path) { return Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json } } catch { }
    return $null
}

function Show-Run([string]$Name, [int]$Expected) {
    $directory = Join-Path $resultsRoot $Name
    if (-not (Test-Path -LiteralPath $directory)) {
        Write-Host ("{0}: waiting" -f $Name) -ForegroundColor DarkGray
        return
    }
    Write-Host $Name -ForegroundColor Green
    foreach ($backend in "our", "claude-code", "codex") {
        $stream = Join-Path $directory "$model/replicate-01/$backend.jsonl"
        $latest = @{}
        if (Test-Path -LiteralPath $stream) {
            try {
                foreach ($line in [IO.File]::ReadLines($stream, [Text.UTF8Encoding]::new($false))) {
                    try { $row = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json; if ($row.task_id) { $latest[[string]$row.task_id] = $row } } catch { }
                }
            } catch { }
        }
        $rows = @($latest.Values)
        $valid = @($rows | Where-Object { $_.error_class -ne "infra_failure" }).Count
        $infra = @($rows | Where-Object { $_.error_class -eq "infra_failure" }).Count
        Write-Host ("  {0,-12} valid {1,3}/{2}  infra {3,3}" -f $backend, $valid, $Expected, $infra)
    }
    $ledgers = Get-ChildItem -LiteralPath $directory -Recurse -Filter "*.jsonl" -File -ErrorAction SilentlyContinue | Where-Object { $_.FullName -match "usage-ledger" }
    $cost = 0.0
    foreach ($ledger in $ledgers) {
        try { foreach ($line in [IO.File]::ReadLines($ledger.FullName, [Text.UTF8Encoding]::new($false))) { try { $cost += [double](($line | ConvertFrom-Json).estimated_cost_usd) } catch { } } } catch { }
    }
    if ($ledgers.Count) { Write-Host ("  ledger estimate USD {0:N2}" -f $cost) -ForegroundColor DarkCyan }
}

while ($true) {
    Clear-Host
    Write-Host "GPT r2/r3 completion progress" -ForegroundColor Cyan
    Write-Host (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
    $state = Read-Json (Join-Path $queueRoot "completion_state.json")
    if ($state) {
        Write-Host ("Stage: {0} | state: {1}" -f $state.stage, $state.status) -ForegroundColor Yellow
        Write-Host $state.detail -ForegroundColor DarkYellow
        Write-Host ("Spider: {0} workers, 20 model requests/task | BIRD: {1} isolated workers" -f $state.spider_worker_count, $state.bird_worker_count)
    }
    else { Write-Host "Queue has not written a state file yet." -ForegroundColor Yellow }
    Write-Host ""
    foreach ($run in @(
        @{ name = "spider2_dbt_gpt_terra_formal_r2_harness20_20260929"; expected = 67 },
        @{ name = "spider2_dbt_gpt_terra_formal_r3_harness20_20260929"; expected = 67 },
        @{ name = "bird_zcloud_gpt_terra_fair_r2_20260929"; expected = 300 },
        @{ name = "bird_zcloud_gpt_terra_fair_r3_20260929"; expected = 300 }
    )) { Show-Run -Name $run.name -Expected $run.expected }
    Write-Host ""
    Write-Host "Refreshes every $RefreshSeconds seconds. Ctrl+C closes only this monitor." -ForegroundColor DarkGray
    Start-Sleep -Seconds $RefreshSeconds
}
