param(
    [string]$PythonExecutable = "python",
    [int]$StartAt = 1,
    [int]$EndAt = 15,
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/formal_75_valid_20260813",
    [string]$RunLabel = "formal_75_valid_20260813",
    [ValidateSet("c-interact", "a-interact")]
    [string[]]$Modes = @("c-interact", "a-interact")
)

$ErrorActionPreference = "Stop"

if ($StartAt -lt 1 -or $EndAt -gt 150 -or $StartAt -gt $EndAt) {
    throw "StartAt/EndAt must define an inclusive range within 1..150."
}
if ($Modes.Count -eq 0) {
    throw "Specify at least one mode with -Modes c-interact and/or a-interact."
}
if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY -or -not $env:BIRD_MODEL) {
    throw "Set BIRD_API_BASE, BIRD_API_KEY, and BIRD_MODEL before running."
}
if ($env:BIRD_MODEL -ne "claude-sonnet-5") {
    throw "Formal evaluation requires BIRD_MODEL=claude-sonnet-5."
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
$selectedModeManifests = [ordered]@{}
foreach ($mode in $Modes) {
    $selectedModeManifests[$mode] = $modeManifests[$mode]
}
$backends = @("our", "claude-code", "codex")
$blockingErrors = @("infra_failure", "cleanup_failure", "usage_unavailable")

New-Item -ItemType Directory -Force -Path $resultRoot | Out-Null

# Refuse to spend model budget until every backend/mode has passed the official
# local lifecycle probe. This catches stopped Docker/ADK services before any
# benchmark task is appended to a formal result file.
$codexUri = [Uri]$env:BIRD_CODEX_API_BASE
$codexHealth = "{0}://{1}:{2}/health" -f $codexUri.Scheme, $codexUri.Host, $codexUri.Port
try {
    $codexProbe = Invoke-WebRequest -UseBasicParsing -Uri $codexHealth -TimeoutSec 5
    if ($codexProbe.StatusCode -ne 200) {
        throw "HTTP $($codexProbe.StatusCode)"
    }
}
catch {
    throw "Codex protocol bridge is unreachable at $($env:BIRD_CODEX_API_BASE): $($_.Exception.Message). Start it before the formal run."
}

# A healthy simulator endpoint may still be unable to call its configured LLM.
# Run this once before six backend/mode lifecycle preflights, then reuse it.
$simulatorProbe = Join-Path $resultRoot "preflight_user_simulator.json"
& $PythonExecutable -m tableflow_bench.extraction.bird_interact.cli preflight `
    --data $scoringData `
    --mode "c-interact" `
    --backend "our" `
    --db-service "http://127.0.0.1:6002" `
    --user-service "http://127.0.0.1:6001" `
    --system-service "http://127.0.0.1:6000" `
    --model $env:BIRD_MODEL `
    --output $simulatorProbe
if ($LASTEXITCODE -ne 0) {
    throw "Official user-simulator readiness probe failed. Inspect $simulatorProbe before starting formal tasks."
}
foreach ($mode in $selectedModeManifests.Keys) {
    foreach ($backend in $backends) {
        $safeMode = $mode.Replace("-interact", "")
        $preflightOutput = Join-Path $resultRoot "preflight_$backend`_$safeMode.json"
        & $PythonExecutable -m tableflow_bench.extraction.bird_interact.cli preflight `
            --data $scoringData `
            --mode $mode `
            --backend $backend `
            --db-service "http://127.0.0.1:6002" `
            --user-service "http://127.0.0.1:6001" `
            --system-service "http://127.0.0.1:6000" `
            --model $env:BIRD_MODEL `
            --skip-user-simulator-probe `
            --output $preflightOutput
        if ($LASTEXITCODE -ne 0) {
            throw "Preflight failed for $backend/$mode. Inspect $preflightOutput before starting formal tasks."
        }
    }
}

# The runner appends and fsyncs one record per completed task.  --resume makes
# this script idempotent across scheduled sessions; an interrupted task is
# rerun from a fresh BIRD database and does not overwrite completed records.
foreach ($mode in $selectedModeManifests.Keys) {
    $manifest = Join-Path $projectRoot "packages/tableflow-bench/extraction/manifests/$($selectedModeManifests[$mode])"
    $manifestTaskIds = @((Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json).task_ids)
    for ($taskNumber = $StartAt; $taskNumber -le $EndAt; $taskNumber++) {
        # Select the fixed manifest ID, not a growing --limit prefix.  This
        # keeps 15-task batches independently restartable and auditable.
        $taskId = $manifestTaskIds[$taskNumber - 1]
        $offset = ($taskNumber - 1) % $backends.Count
        $order = @($backends[$offset..($backends.Count - 1)])
        if ($offset -gt 0) {
            $order += @($backends[0..($offset - 1)])
        }
        foreach ($backend in $order) {
            $safeMode = $mode.Replace("-interact", "")
            $output = Join-Path $resultRoot "$backend`_$safeMode.jsonl"
            $runId = "$RunLabel`_$backend`_$safeMode"
            Write-Host "[$mode][$taskNumber/150][$taskId][$backend] starting/resuming"
            & $PythonExecutable -m tableflow_bench.extraction.bird_interact.cli run `
                --data $scoringData `
                --manifest-data $publicData `
                --manifest $manifest `
                --mode $mode `
                --backend $backend `
                --run-id $runId `
                --resume `
                --db-service "http://127.0.0.1:6002" `
                --user-service "http://127.0.0.1:6001" `
                --output $output `
                --task-id $taskId
            if ($LASTEXITCODE -ne 0) {
                throw "$backend/$mode task $taskNumber command failed with exit code $LASTEXITCODE. Resume after fixing the infrastructure issue."
            }
            $record = Get-Content -LiteralPath $output | ForEach-Object { $_ | ConvertFrom-Json } |
                Where-Object { $_.task_id -eq $taskId } | Select-Object -Last 1
            if ($null -eq $record) {
                throw "$backend/$mode task $taskNumber produced no task record."
            }
            if ($blockingErrors -contains $record.error_class) {
                throw "$backend/$mode task $taskNumber stopped on $($record.error_class): $($record.error)"
            }
        }
    }
}

Write-Host "Formal evaluation completed through task $EndAt. Results: $resultRoot"
