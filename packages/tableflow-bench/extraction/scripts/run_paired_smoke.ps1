param(
    [string]$PythonExecutable = "python",
    [int]$TaskCount = 5,
    [string[]]$TaskIds = @(),
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/paired5_20260810",
    [string]$RunLabel = "paired"
)

$ErrorActionPreference = "Stop"

if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY -or -not $env:BIRD_MODEL) {
    throw "Set BIRD_API_BASE, BIRD_API_KEY, and BIRD_MODEL before running paired smoke."
}
if (-not $env:BIRD_CODEX_API_BASE) {
    throw "Set BIRD_CODEX_API_BASE to the healthy localhost Codex protocol bridge."
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$publicData = Join-Path $projectRoot "packages/tableflow-bench/extraction/data/bird-interact-lite/bird_interact_data.jsonl"
$scoringData = Join-Path $projectRoot "packages/tableflow-bench/extraction/data/bird-interact-lite/bird_interact_with_gt.jsonl"
$resultRoot = Join-Path $projectRoot $ResultDirectory
$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"

$modeManifests = [ordered]@{
    "c-interact" = "bird_interact_lite_c150_seed20260810.json"
    "a-interact" = "bird_interact_lite_a150_seed20260810.json"
}
$backends = @("our", "claude-code", "codex")
$blockingErrors = @("infra_failure", "cleanup_failure", "usage_unavailable")

New-Item -ItemType Directory -Force -Path $resultRoot | Out-Null

foreach ($mode in $modeManifests.Keys) {
    $manifest = Join-Path $projectRoot "packages/tableflow-bench/extraction/manifests/$($modeManifests[$mode])"
    $scheduledTasks = if ($TaskIds.Count -gt 0) {
        $TaskIds
    } else {
        1..$TaskCount
    }
    for ($taskIndex = 0; $taskIndex -lt $scheduledTasks.Count; $taskIndex++) {
        $taskNumber = $taskIndex + 1
        $taskSelector = $scheduledTasks[$taskIndex]
        $offset = ($taskNumber - 1) % $backends.Count
        $order = @($backends[$offset..($backends.Count - 1)])
        if ($offset -gt 0) {
            $order += @($backends[0..($offset - 1)])
        }
        foreach ($backend in $order) {
            $safeMode = $mode.Replace("-interact", "")
            $output = Join-Path $resultRoot "$backend`_$safeMode.jsonl"
            $runId = "$RunLabel$($scheduledTasks.Count)`_$backend`_$safeMode`_20260810"
            $runArgs = @(
                "-m", "tableflow_bench.extraction.bird_interact.cli", "run",
                "--data", $scoringData,
                "--manifest-data", $publicData,
                "--manifest", $manifest,
                "--mode", $mode,
                "--backend", $backend,
                "--run-id", $runId,
                "--resume",
                "--db-service", "http://127.0.0.1:6002",
                "--user-service", "http://127.0.0.1:6001",
                "--output", $output
            )
            if ($TaskIds.Count -gt 0) {
                $runArgs += @("--task-id", $taskSelector)
            } else {
                $runArgs += @("--limit", $taskSelector)
            }
            & $PythonExecutable @runArgs
            if ($LASTEXITCODE -ne 0) {
                throw "$backend/$mode task $taskNumber command failed with exit code $LASTEXITCODE."
            }
            $record = Get-Content -LiteralPath $output -Tail 1 | ConvertFrom-Json
            if ($blockingErrors -contains $record.error_class) {
                throw "$backend/$mode task $taskNumber blocked by $($record.error_class): $($record.error)"
            }
            if (($record.input_tokens + $record.output_tokens) -le 0) {
                throw "$backend/$mode task $taskNumber has no attributable model usage."
            }
        }
    }
}

Write-Host "Paired smoke completed: $($backends.Count * $modeManifests.Count * $scheduledTasks.Count) backend-task runs."
