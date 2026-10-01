param(
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_gpt_terra_fair_r2_20260929",
    [ValidateRange(10, 3600)]
    [int]$RefreshSeconds = 30
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$root = if ([IO.Path]::IsPathRooted($ResultDirectory)) { $ResultDirectory } else { Join-Path $projectRoot $ResultDirectory }
$workerRoot = "${root}_workers"
$manifest = Get-Content -LiteralPath (Join-Path $projectRoot "packages/tableflow-bench/extraction/manifests/bird_interact_lite_exp_a300_seed20260823.json") -Raw | ConvertFrom-Json
$taskIds = @($manifest.task_ids)

function Read-WorkerRecords([string]$Path, [string[]]$TaskIds) {
    $latest = @{}
    $valid = @{}
    $taskSet = [Collections.Generic.HashSet[string]]::new([string[]]$TaskIds)
    if (-not (Test-Path -LiteralPath $Path)) { return @{ Latest = $latest; Valid = $valid } }
    try {
        # Workers append JSONL while this monitor is refreshing. FileShare.ReadWrite
        # keeps a transient Windows write lock from being rendered as zero progress.
        $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
        $reader = [IO.StreamReader]::new($stream, [Text.UTF8Encoding]::new($false), $true)
        try {
            while (($line = $reader.ReadLine()) -ne $null) {
                if ([string]::IsNullOrWhiteSpace($line)) { continue }
                try {
                    $row = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json
                    $taskId = [string]$row.task_id
                    if (-not $taskSet.Contains($taskId)) { continue }
                    $latest[$taskId] = $row
                    if ($row.error_class -notin @("infra_failure", "agent_timeout")) { $valid[$taskId] = $row }
                } catch { }
            }
        }
        finally {
            $reader.Dispose()
            $stream.Dispose()
        }
    } catch { }
    return @{ Latest = $latest; Valid = $valid }
}

while ($true) {
    Clear-Host
    Write-Host "BIRD-Interact GPT r2: isolated-worker progress" -ForegroundColor Cyan
    Write-Host (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
    $state = $null
    try { $state = Get-Content -LiteralPath (Join-Path $root "parallel_queue_state.json") -Raw | ConvertFrom-Json } catch { }
    $ranges = if ($state -and $state.ranges) { @($state.ranges) } else { @() }
    Write-Host ("State: {0} | wave ranges: {1}" -f $(if ($state) { $state.status } else { "unknown" }), ($ranges -join ", ")) -ForegroundColor Yellow
    Write-Host ""

    $waveDone = 0
    $waveExpected = 0
    for ($index = 0; $index -lt $ranges.Count; $index++) {
        $range = [string]$ranges[$index]
        $bounds = $range -split "-" | ForEach-Object { [int]$_ }
        $start = $bounds[0]; $end = $bounds[1]
        $assigned = @($taskIds[($start - 1)..($end - 1)])
        $workerNumber = $index + 1
        $workerDir = if ($workerNumber -eq 1) { $root } else { Join-Path $workerRoot "worker${workerNumber}_${start}_${end}" }
        $backendText = @()
        $complete = 0
        foreach ($backend in "our", "claude-code", "codex") {
            $stream = Join-Path $workerDir "a-interact/gpt-5.6-terra/replicate-01/$backend.jsonl"
            $records = Read-WorkerRecords -Path $stream -TaskIds $assigned
            $valid = @($records.Valid.Values)
            $pending = @($records.Latest.Values | Where-Object {
                $_.error_class -in @("infra_failure", "agent_timeout") -and
                -not $records.Valid.ContainsKey([string]$_.task_id)
            })
            $complete += $valid.Count
            $backendText += ("{0}:{1}/15 p1={2} p2={3} retry={4}" -f $backend, $valid.Count, @($valid | Where-Object phase1_passed).Count, @($valid | Where-Object phase2_passed).Count, $pending.Count)
        }
        $waveDone += $complete; $waveExpected += ($assigned.Count * 3)
        $logs = Get-ChildItem -LiteralPath $workerDir -Filter "batch_${start}_${end}*.stdout.log" -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime | Select-Object -Last 1
        $lastLine = if ($logs -and $logs.Length -gt 0) { (Get-Content -LiteralPath $logs.FullName -Tail 1 -ErrorAction SilentlyContinue) } else { "starting services / no task line yet" }
        # Match the exact output root. The primary worker's directory is the
        # parent of the other workers, so matching only $workerDir would count
        # every child worker as worker-01.
        $outputMarker = "--output " + (Join-Path $workerDir "a-interact")
        $workerProcesses = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -eq "python.exe" -and $_.CommandLine -match [regex]::Escape($outputMarker) })
        Write-Host ("worker-{0:00}  {1,2}/{2} backend records  python={3}" -f $workerNumber, $complete, ($assigned.Count * 3), $workerProcesses.Count) -ForegroundColor Green
        Write-Host ("  " + ($backendText -join " | "))
        Write-Host ("  " + $lastLine) -ForegroundColor DarkGray
    }

    Write-Host ""
    Write-Host ("CURRENT WAVE: {0}/{1} effective backend-task records" -f $waveDone, $waveExpected) -ForegroundColor Cyan
    Write-Host "Forecast: first GPT run averaged ~18.4 minutes per task across three backends; four workers imply ~20-25 hours for a fresh 300-task run. This monitor will reveal the actual corrected-run rate after the first wave." -ForegroundColor DarkGray
    Write-Host "Refreshes every $RefreshSeconds seconds. Ctrl+C closes only this monitor." -ForegroundColor DarkGray
    Start-Sleep -Seconds $RefreshSeconds
}
