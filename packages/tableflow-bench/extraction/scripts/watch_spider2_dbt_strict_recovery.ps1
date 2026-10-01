param(
    [Parameter(Mandatory = $true)][string]$ResultDirectory,
    [ValidateRange(5, 3600)][int]$RefreshSeconds = 60,
    [switch]$Once
)

$ErrorActionPreference = "Stop"
$resultRoot = (Resolve-Path -LiteralPath $ResultDirectory).Path
$manifestPath = Join-Path $resultRoot "strict_recovery_manifest.json"
$statePath = Join-Path $resultRoot "strict_recovery_state.json"
try { $Host.UI.RawUI.WindowTitle = "Spider2-DBT strict recovery progress" }
catch { }

function Read-JsonLines([string]$Path) {
    $rows = @()
    if (-not (Test-Path -LiteralPath $Path)) { return $rows }
    foreach ($line in [IO.File]::ReadLines($Path, [Text.UTF8Encoding]::new($false))) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        try { $rows += $line.TrimStart([char]0xFEFF) | ConvertFrom-Json }
        catch { }
    }
    return $rows
}

function Get-LatestRows([string]$Path) {
    $latest = @{}
    foreach ($row in @(Read-JsonLines $Path)) {
        if ($row.task_id) { $latest[[string]$row.task_id] = $row }
    }
    return @($latest.Values)
}

do {
    try { Clear-Host }
    catch { }
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    $state = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
    $allRows = @()
    $workerRows = @()

    foreach ($worker in @($state.workers)) {
        $safeModel = "deepseek-v4-flash"
        $resultFile = Join-Path $worker.worker_root "$safeModel/replicate-01/$($worker.backend).jsonl"
        $rows = @(Get-LatestRows $resultFile)
        $allRows += $rows
        $process = Get-Process -Id $worker.process_id -ErrorAction SilentlyContinue
        $log = Join-Path $worker.worker_root "logs/worker.stdout.log"
        $current = "waiting"
        if (Test-Path -LiteralPath $log) {
            $line = Get-Content -LiteralPath $log |
                Where-Object { $_ -match '^\[\d+/\d+\].*starting/resuming$' } |
                Select-Object -Last 1
            if ($line) { $current = $line }
        }
        $workerRows += [pscustomobject]@{
            label = $worker.label
            alive = [bool]$process
            done = @($rows | Where-Object { $_.error_class -ne "infra_failure" }).Count
            total = [int]$worker.task_count
            delivered = @($rows | Where-Object { $_.answer_type -eq "file" -and -not $_.error }).Count
            agent_failure = @($rows | Where-Object { $_.error_class -eq "agent_failure" }).Count
            infra_pending = @($rows | Where-Object { $_.error_class -eq "infra_failure" }).Count
            current = $current
        }
    }

    $ledgerRows = @()
    Get-ChildItem -LiteralPath (Join-Path $resultRoot "usage-ledger") -Filter "*.jsonl" -File -ErrorAction SilentlyContinue |
        ForEach-Object { $ledgerRows += @(Read-JsonLines $_.FullName) }
    $currentCost = [double](($ledgerRows | Measure-Object -Property estimated_cost_usd -Sum).Sum)
    $historicalCost = [double]$manifest.historical_auditable_cost_usd
    $done = @($allRows | Where-Object { $_.error_class -ne "infra_failure" }).Count
    $delivered = @($allRows | Where-Object { $_.answer_type -eq "file" -and -not $_.error }).Count
    $agentFailures = @($allRows | Where-Object { $_.error_class -eq "agent_failure" }).Count
    $infraPending = @($allRows | Where-Object { $_.error_class -eq "infra_failure" }).Count
    $aliveWorkers = @($workerRows | Where-Object alive).Count
    $planned = [int]$manifest.selected_counts.total

    Write-Host "Spider2-DBT strict harness-v2 recovery" -ForegroundColor Cyan
    Write-Host (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
    Write-Host ("Workers: {0}/{1} running | model steps: 20 | infra watchdog: 1800s" -f $aliveWorkers, $workerRows.Count)
    Write-Host ""
    Write-Host ("OVERALL {0}/{1} terminal ({2:P1}) | delivered {3} | agent-fail {4} | infra-retry {5}" -f $done, $planned, ($done / $planned), $delivered, $agentFailures, $infraPending) -ForegroundColor Yellow
    Write-Host ("API ledger: {0} requests ({1} errors)" -f $ledgerRows.Count, @($ledgerRows | Where-Object { $_.error -or ([string]$_.status -notmatch '^2\d\d$') }).Count)
    Write-Host ("Cost current: USD {0:N2} | auditable cumulative: USD {1:N2}" -f $currentCost, ($historicalCost + $currentCost)) -ForegroundColor Green
    Write-Host ""
    foreach ($worker in $workerRows) {
        $status = if ($worker.alive) { "RUNNING" } else { "STOPPED" }
        Write-Host ("{0,-9} {1,-7} {2,2}/{3,-2} delivered {4,-2} agent-fail {5,-2} infra {6,-2}" -f $worker.label, $status, $worker.done, $worker.total, $worker.delivered, $worker.agent_failure, $worker.infra_pending)
        Write-Host ("  " + $worker.current) -ForegroundColor DarkGray
    }
    Write-Host ""
    Write-Host "Official DuckDB scoring runs after completion; it makes no model calls." -ForegroundColor DarkGray
    Write-Host "Refresh interval: $RefreshSeconds seconds. Closing this window does not stop evaluation." -ForegroundColor DarkGray

    if (-not $Once) { Start-Sleep -Seconds $RefreshSeconds }
} while (-not $Once)
