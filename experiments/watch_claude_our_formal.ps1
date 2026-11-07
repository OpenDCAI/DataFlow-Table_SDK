param([Parameter(Mandatory=$true)][string]$ResultDir, [string]$AutoSequenceDir, [switch]$Once)
$ErrorActionPreference = 'Continue'
$last = @{}
$Host.UI.RawUI.WindowTitle = 'Our: BIRD300 + Spider67'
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
    $sequence = $null
    if ($AutoSequenceDir) {
        $handoff = Read-State (Join-Path $AutoSequenceDir 'handoff.json')
        if ($handoff.next_sequence) {
            $next = Read-State (Join-Path $handoff.next_sequence 'progress.json')
            if ($next.current_result_dir -and (Test-Path (Join-Path $next.current_result_dir 'manifest.json'))) {
                $AutoSequenceDir = $handoff.next_sequence
            }
        }
        $sequence = Read-State (Join-Path $AutoSequenceDir 'progress.json')
        if ($sequence.current_result_dir -and (Test-Path (Join-Path $sequence.current_result_dir 'manifest.json'))) {
            $ResultDir = $sequence.current_result_dir
        }
    }
    $plan = Read-State (Join-Path $ResultDir 'manifest.json')
    $birdResultDir = $ResultDir
    $spiderResultDir = $ResultDir
    if ($sequence.bird_result_dir) { $birdResultDir = $sequence.bird_result_dir }
    if ($sequence.spider_result_dir) { $spiderResultDir = $sequence.spider_result_dir }
    if (-not $Once) { Clear-Host }
    $Host.UI.RawUI.WindowTitle = ("Our {0} R{1}: BIRD + Spider" -f $plan.model,$plan.replicate)
    Write-Host ("{0} / Our / R{1} | BIRD-Interact300 + Spider2-DBT67" -f $plan.model,$plan.replicate) -ForegroundColor Cyan
    Write-Host (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
    if ($sequence) { Write-Host ("Auto sequence: {0} | checked {1}" -f $sequence.state,$sequence.updated_utc) -ForegroundColor Gray }
    Write-Host '20 model steps/task; isolated workers; one fresh run; no historical answer union.' -ForegroundColor Gray
    $parent = Read-State (Join-Path $ResultDir 'progress.json')
    $birdParent = Read-State (Join-Path $birdResultDir 'progress.json')
    $spiderParent = Read-State (Join-Path $spiderResultDir 'progress.json')
    $bird = Read-State (Join-Path $birdResultDir 'bird/progress.json')
    $quota = @($ResultDir,$birdResultDir,$spiderResultDir) | Select-Object -Unique | ForEach-Object {
        Read-State (Join-Path $_ 'shared_quota.json')
    } | Where-Object { $_ } | Sort-Object checked_utc -Descending | Select-Object -First 1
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
        if ($plan.model_budget_evidence) {
            # Display the controller's verified projection, not the shared key's gross debit.
            if ($null -ne $bird.observed_cost_usd -and $bird.quota) {
                Write-Host ("Model-cycle debit: {0:N4} station units | available {1:N4} | checked {2}" -f
                    $bird.observed_cost_usd,($bird.quota.total_available/500000),$bird.quota.time_utc) -ForegroundColor Cyan
            } else {
                Write-Host 'Model-cycle debit: waiting for verified controller projection; shared-key debit is not a model invoice.' -ForegroundColor Yellow
            }
        } else {
            Write-Host ("Observed shared debit: {0:N4} station units | available {1:N4} | checked {2} | verified {3}" -f
                $spent,($quota.quota.total_available/500000),$quota.checked_utc,$quota.verified) -ForegroundColor Cyan
        }
        Write-Host ("Since this repeat's preparation: {0:N4} station units; includes failed attempts, not verified cash USD." -f $segmentSpent) -ForegroundColor Gray
    }
    Write-Host ("Coordinators: BIRD {0} | Spider {1}" -f $birdParent.state,$spiderParent.state)
    Write-Host ''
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
                $taskBase = Join-Path (Join-Path (Join-Path $birdResultDir 'bird/trials') 'current') $w.task_id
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
    $spider = Read-State (Join-Path $spiderResultDir 'spider/progress.json')
    if ($birdOnly) {
        $retainedSpider = @(Read-State (Join-Path $ResultDir 'retained_spider_valid.json') | Where-Object { $_ })
        $retainedCorrect = [int](($retainedSpider | Measure-Object -Property score -Sum).Sum)
        Write-Host ("Spider is not running: retained valid {0}/67, correct {1}/67. This queue runs BIRD only." -f $retainedSpider.Count,$retainedCorrect) -ForegroundColor Gray
    } else {
    Write-Host 'SPIDER2-DBT | historical source-available 67 tasks' -ForegroundColor Cyan
    if ($spider.jobs) {
        $retained = @(Read-State (Join-Path $spiderResultDir 'retained_spider_valid.json') | Where-Object { $_ })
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
        Write-Host ("Current Spider segment requests {0} | errors {1} | unknown usage {2}" -f ([int]$spider.usage.requests_started),([int]$spider.usage.request_errors),([int]$spider.usage.unknown_usage))
        if ($spider.circuit_breaker) { Write-Host ($spider.circuit_breaker | ConvertTo-Json -Compress) -ForegroundColor Yellow }
    } else { Write-Host 'Waiting for first offline gate; no scored outcomes yet.' -ForegroundColor Yellow }
    if ($spiderOnly) { Write-Host 'Retained valid outcomes included above; 4 reference-data blocks and 1 scorer error remain unscored.' -ForegroundColor Gray }
    }
    Write-Host ''
    Write-Host $ResultDir -ForegroundColor DarkGray
    if ($birdResultDir -ne $ResultDir) { Write-Host ("BIRD continuation: {0}" -f $birdResultDir) -ForegroundColor DarkGray }
    if ($spiderResultDir -ne $ResultDir) { Write-Host ("Spider continuation: {0}" -f $spiderResultDir) -ForegroundColor DarkGray }
    Write-Host 'Refresh 10 seconds. Ctrl+C closes only this monitor, not evaluations.' -ForegroundColor DarkGray
    if ($Once) { break }
    Start-Sleep -Seconds 10
}
