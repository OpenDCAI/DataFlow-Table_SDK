param([Parameter(Mandatory=$true)][string]$ResultDir, [switch]$Once)
$ErrorActionPreference = 'Continue'
$last = @{}
$Host.UI.RawUI.WindowTitle = 'Claude Our: BIRD300 + Spider67'
function Read-State([string]$Path) {
    try {
        $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read,
            ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
        $reader = New-Object IO.StreamReader($stream, [Text.Encoding]::UTF8)
        try { $value = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        $last[$Path] = $value
        return $value
    } catch { return $last[$Path] }
}
while ($true) {
    Clear-Host
    Write-Host 'Claude Sonnet 5 / Our | BIRD-Interact300 + Spider2-DBT67' -ForegroundColor Cyan
    Write-Host (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
    Write-Host '20 model steps/task; isolated workers; one fresh run; no historical answer union.' -ForegroundColor Gray
    $plan = Read-State (Join-Path $ResultDir 'manifest.json')
    $parent = Read-State (Join-Path $ResultDir 'progress.json')
    $quota = Read-State (Join-Path $ResultDir 'shared_quota.json')
    $spiderOnly = $plan.active_benchmarks -and @($plan.active_benchmarks).Count -eq 1 -and $plan.active_benchmarks[0] -eq 'spider'
    $birdOnly = $plan.active_benchmarks -and @($plan.active_benchmarks).Count -eq 1 -and $plan.active_benchmarks[0] -eq 'bird'
    if ($quota -and $plan) {
        $spent = ($plan.opening_quota.total_available - $quota.quota.total_available) / 500000
        $segmentSpent = ($plan.actual_preparation_quota.total_available - $quota.quota.total_available) / 500000
        if ($null -ne $quota.quota.total_used -and $null -ne $plan.opening_quota.total_used) {
            $spent = ($quota.quota.total_used - $plan.opening_quota.total_used) / 500000
        }
        if ($null -ne $quota.quota.total_used -and $null -ne $plan.actual_preparation_quota.total_used) {
            $segmentSpent = ($quota.quota.total_used - $plan.actual_preparation_quota.total_used) / 500000
        }
        Write-Host ("Observed shared cost: USD {0:N4} | available {1:N4} | checked {2} | verified {3}" -f
            $spent,($quota.quota.total_available/500000),$quota.checked_utc,$quota.verified) -ForegroundColor Cyan
        Write-Host ("Current segment: USD {0:N4}; cumulative above includes failed setup and diagnostics." -f $segmentSpent) -ForegroundColor Gray
    }
    Write-Host ("Coordinator: {0} | snapshot {1}" -f $parent.state,$parent.updated_utc)
    Write-Host ''
    $bird = Read-State (Join-Path $ResultDir 'bird/progress.json')
    if ($spiderOnly) {
        $canonical = Read-State (Join-Path $ResultDir 'canonical_readout.json')
        Write-Host ("BIRD not running here; retained valid {0}/300, P1 {1}, P2 {2}." -f
            $canonical.bird.valid,$canonical.bird.p1,$canonical.bird.p2) -ForegroundColor Gray
    } else {
    Write-Host 'BIRD-INTERACT a-interact | fixed 300 tasks' -ForegroundColor Cyan
    if ($bird.arms.current) {
        $a = $bird.arms.current
        Write-Host ("State {0} | records {1}/300 | valid {2} | infra {3}" -f $bird.state,$a.completed,$a.valid,$a.infra)
        if ($bird.state -eq 'initial_pair_validation') {
            Write-Host 'Startup gate: one live task first; the other three workers start automatically after a valid completion.' -ForegroundColor Yellow
        }
        Write-Host ("Accepted P1 {0}/300 ({1:N1}%) | P2 {2}/300 ({3:N1}%) | reward {4:N2}" -f
            $a.p1,($a.p1/3),$a.p2,($a.p2/3),$a.reward)
        Write-Host 'Accepted phase counts can include partial infrastructure-interrupted tasks; final report separates them.' -ForegroundColor DarkGray
        foreach ($w in $bird.workers) {
            $active = $w.pid -and (Get-Process -Id $w.pid -ErrorAction SilentlyContinue)
            Write-Host ("  bird-{0:00} {1,-7} {2} | started {3}" -f $w.worker,
                $(if($active){'ACTIVE'}else{'IDLE'}),$w.task_id,$w.started_at) -ForegroundColor $(if($active){'Green'}else{'Gray'})
            if ($w.task_id) {
                $taskBase = Join-Path (Join-Path (Join-Path $ResultDir 'bird/trials') 'current') $w.task_id
                $attempt = Get-ChildItem -LiteralPath $taskBase -Directory -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
                if ($attempt) {
                    foreach ($component in @('agent','simulator')) {
                        $file = Join-Path $attempt.FullName "$component/budget.json"
                        $b = Read-State $file
                        if ($b) {
                            Write-Host ("    {0}: {1}/{2} calls | last receipt {3}" -f $component,$b.used,$b.limit,
                                (Get-Item -LiteralPath $file -ErrorAction SilentlyContinue).LastWriteTime) -ForegroundColor DarkGray
                        } else { Write-Host ("    {0}: no completed receipt yet" -f $component) -ForegroundColor DarkGray }
                    }
                }
            }
        }
        Write-Host ("Requests {0} | unknown usage {1} | unclosed {2}" -f $bird.accounting.starts,$bird.accounting.unknown_usage,$bird.accounting.unclosed)
    } else { Write-Host ("State {0}: preparing services / first task; scores not available yet." -f $bird.state) -ForegroundColor Yellow }
    }
    Write-Host ''
    $spider = Read-State (Join-Path $ResultDir 'spider/progress.json')
    if ($birdOnly) {
        $retainedSpider = @(Read-State (Join-Path $ResultDir 'retained_spider_valid.json') | Where-Object { $_ })
        $retainedCorrect = [int](($retainedSpider | Measure-Object -Property score -Sum).Sum)
        Write-Host ("Spider is not running: retained valid {0}/67, correct {1}/67. This queue runs BIRD only." -f $retainedSpider.Count,$retainedCorrect) -ForegroundColor Gray
    } else {
    Write-Host 'SPIDER2-DBT | historical source-available 67 tasks' -ForegroundColor Cyan
    if ($spider.jobs) {
        $retained = @(Read-State (Join-Path $ResultDir 'retained_spider_valid.json') | Where-Object { $_ })
        $done = @($spider.jobs | Where-Object { $_.state -eq 'completed' }) + $retained
        $valid = @($done | Where-Object { $_.quality_valid })
        $correct = [int](($valid | Measure-Object -Property score -Sum).Sum)
        $delivered = [int](($valid | Measure-Object -Property submitted -Sum).Sum)
        $blocked = @($spider.jobs | Where-Object { $_.state -eq 'preflight_blocked' })
        Write-Host ("State {0} | completed {1}/67 | valid {2} | delivered {3} | correct {4}/67 ({5:N1}%) | offline blocked {6}" -f
            $spider.state,$done.Count,$valid.Count,$delivered,$correct,($correct/67*100),$blocked.Count)
        $running = @($spider.jobs | Where-Object { $_.state -eq 'running' })
        $index = 0
        foreach ($job in $running) {
            $index++
            $live = Get-Process -Id $job.pid -ErrorAction SilentlyContinue
            Write-Host ("  spider-slot-{0:00} {1,-7} {2} | {3} | started {4}" -f $index,
                $(if($live){'ACTIVE'}else{'STOPPED'}),$job.task_id,$job.phase,$job.started_utc) -ForegroundColor $(if($live){'Green'}else{'Yellow'})
        }
        Write-Host ("Requests {0} | errors {1} | unknown usage {2}" -f ([int]$spider.usage.requests_started),([int]$spider.usage.request_errors),([int]$spider.usage.unknown_usage))
        if ($spider.circuit_breaker) { Write-Host ($spider.circuit_breaker | ConvertTo-Json -Compress) -ForegroundColor Yellow }
    } else { Write-Host 'Waiting for first offline gate; no scored outcomes yet.' -ForegroundColor Yellow }
    if ($spiderOnly) { Write-Host 'Retained valid outcomes included above; 4 reference-data blocks and 1 scorer error remain unscored.' -ForegroundColor Gray }
    }
    Write-Host ''
    Write-Host $ResultDir -ForegroundColor DarkGray
    Write-Host 'Refresh 10 seconds. Ctrl+C closes only this monitor, not evaluations.' -ForegroundColor DarkGray
    if ($Once) { break }
    Start-Sleep -Seconds 10
}
