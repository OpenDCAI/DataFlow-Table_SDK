param([Parameter(Mandatory=$true)][string]$ResultDir, [switch]$Once)
$ErrorActionPreference = 'Continue'
$Host.UI.RawUI.WindowTitle = 'BIRD-Interact 300: Old vs Current Our'
while ($true) {
    try {
        $p = Get-Content -LiteralPath (Join-Path $ResultDir 'progress.json') -Raw -Encoding UTF8 | ConvertFrom-Json
        Clear-Host
        Write-Host 'BIRD-Interact: fixed 300 tasks x 2 Our versions' -ForegroundColor Cyan
        Write-Host (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
        Write-Host ("State: {0} | records {1}/{2} | 20 actual model calls/task" -f $p.state,$p.completed,$p.total)
        $coordinatorId = 0
        $lockFile = Join-Path $ResultDir 'coordinator.lock'
        if (Test-Path -LiteralPath $lockFile) {
            [void][int]::TryParse((Get-Content -LiteralPath $lockFile -Raw).Trim(), [ref]$coordinatorId)
        }
        $coordinator = if ($coordinatorId -gt 0) {Get-Process -Id $coordinatorId -ErrorAction SilentlyContinue} else {$null}
        Write-Host ("Coordinator: {0} | snapshot: {1}" -f $(if($coordinator){"LIVE ($coordinatorId)"}else{'NOT LIVE; task workers may still be draining'}),$p.time_utc) -ForegroundColor $(if($coordinator){'Gray'}else{'Yellow'})
        if ($p.state -eq 'initial_pair_validation') {
            Write-Host 'Startup gate: only worker-01 runs until both versions close one valid task.' -ForegroundColor Yellow
        }
        Write-Host ''
        foreach ($arm in @('control52','current')) {
            $a = $p.arms.$arm
            Write-Host ("{0,-12} valid {1,3}/300 | accepted P1 {2,3} ({3,5:N1}%) | accepted P2 {4,3} ({5,5:N1}%) | reward {6:N1} | infra {7}" -f $arm,$a.valid,$a.p1,($a.p1/3),$a.p2,($a.p2/3),$a.reward,$a.infra)
        }
        Write-Host ''
        foreach ($w in $p.workers) {
            $state = if ($w.pid -and (Get-Process -Id $w.pid -ErrorAction SilentlyContinue)) {'ACTIVE'} else {'IDLE'}
            $detail = if ($w.task_id) {"$($w.task_id) / $($w.arm)"} else {'waiting for next isolated task pair'}
            Write-Host ("worker-{0:00} {1,-6} {2}" -f $w.worker,$state,$detail) -ForegroundColor $(if($state -eq 'ACTIVE'){'Green'}else{'Gray'})
            if ($w.pid) {
                $base = Join-Path (Join-Path (Join-Path $ResultDir 'trials') $w.arm) $w.task_id
                $job = Get-ChildItem -LiteralPath $base -Directory -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
                if ($job) {
                    foreach ($component in @('agent','simulator')) {
                        $budget = Join-Path $job.FullName "$component/budget.json"
                        if (Test-Path -LiteralPath $budget) {
                            $b = Get-Content -LiteralPath $budget -Raw | ConvertFrom-Json
                            Write-Host ("  {0}: {1}/{2} requests completed" -f $component,$b.used,$b.limit) -ForegroundColor DarkGray
                        }
                    }
                }
            }
        }
        Write-Host ''
        Write-Host ("Observed account deduction: USD {0:N4} | remaining USD {1:N4}" -f $p.observed_cost_usd,$p.quota.available_usd) -ForegroundColor Cyan
        Write-Host ("Balance last checked: {0}; account deduction may include other clients." -f $p.quota.time_utc)
        $completionErrors = if ($p.accounting.PSObject.Properties.Name -contains 'completion_errors') {$p.accounting.completion_errors} else {0}
        Write-Host ("Journal (including setup probes): {0} dispatched, {1} received, {2} in-flight/unclosed, {3} HTTP errors, {4} unknown usage, {5} HTTP200 completion errors" -f $p.accounting.starts,$p.accounting.receipts,$p.accounting.unclosed,$p.accounting.http_errors,$p.accounting.unknown_usage,$completionErrors)
        if (Test-Path -LiteralPath (Join-Path $ResultDir 'preflight-dispatch-stop-01.json')) {
            Write-Host 'Rejected old-endpoint setup probe retained in totals; it is not a scored task.' -ForegroundColor DarkGray
        }
        Write-Host ("Tokens: input {0:N0} | output {1:N0} | cached subset {2:N0}" -f $p.accounting.tokens.input,$p.accounting.tokens.output,$p.accounting.tokens.cached)
        Write-Host 'Full denominator is 300 per arm; unfinished tasks are not yet correct.' -ForegroundColor DarkGray
        Write-Host 'Accepted phase counts include partial phases before infrastructure failures; these are not complete valid pairs.' -ForegroundColor DarkGray
        Write-Host 'Refresh 10 seconds. Ctrl+C closes only this monitor.' -ForegroundColor DarkGray
    } catch {
        Write-Host ("Waiting for readable progress snapshot: {0}" -f $_.Exception.Message) -ForegroundColor Yellow
    }
    if ($Once) {break}
    Start-Sleep -Seconds 10
}
