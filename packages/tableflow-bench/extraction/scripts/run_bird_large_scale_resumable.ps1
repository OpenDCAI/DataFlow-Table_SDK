param(
    [string]$PythonExecutable = "python",
    [int]$StartAt = 1,
    [int]$EndAt = 300,
    [int[]]$Replicates = @(1, 2, 3),
    [string[]]$Models = @("claude-sonnet-5", "gpt-5.6-terra", "deepseek-v4-flash"),
    [string[]]$Backends = @("our", "claude-code", "codex"),
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/bird_large_scale_20260823",
    [string]$RunLabel = "bird_large_scale_20260823",
    [int]$MaxInfraRetries = 3,
    [switch]$SkipPreflight
)

$ErrorActionPreference = "Stop"

if ($StartAt -lt 1 -or $EndAt -gt 300 -or $StartAt -gt $EndAt) {
    throw "StartAt/EndAt must define an inclusive range within 1..300."
}
if ($Replicates.Count -eq 0 -or $Models.Count -eq 0 -or $Backends.Count -eq 0) {
    throw "Replicates, Models, and Backends must all be non-empty."
}
if ($MaxInfraRetries -lt 1) {
    throw "MaxInfraRetries must be at least one."
}
if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) {
    throw "Set BIRD_API_BASE and BIRD_API_KEY before running."
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$publicData = Join-Path $projectRoot "packages/tableflow-bench/extraction/data/bird-interact-lite/bird_interact_data.jsonl"
$scoringData = Join-Path $projectRoot "packages/tableflow-bench/extraction/data/bird-interact-lite/bird_interact_with_gt.jsonl"
$manifest = Join-Path $projectRoot "packages/tableflow-bench/extraction/manifests/bird_interact_lite_exp_a300_seed20260823.json"
$resultRoot = Join-Path $projectRoot $ResultDirectory
$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"
$blockingErrors = @("infra_failure", "cleanup_failure", "usage_unavailable")

foreach ($path in @($publicData, $scoringData, $manifest)) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Required BIRD input is missing: $path"
    }
}
New-Item -ItemType Directory -Force -Path $resultRoot | Out-Null

if ($Backends -contains "codex") {
    if (-not $env:BIRD_CODEX_API_BASE) {
        throw "Set BIRD_CODEX_API_BASE and start the localhost Codex protocol bridge."
    }
    $codexUri = [Uri]$env:BIRD_CODEX_API_BASE
    $codexHealth = "{0}://{1}:{2}/health" -f $codexUri.Scheme, $codexUri.Host, $codexUri.Port
    try {
        $codexProbe = Invoke-WebRequest -UseBasicParsing -Uri $codexHealth -TimeoutSec 5
        if ($codexProbe.StatusCode -ne 200) { throw "HTTP $($codexProbe.StatusCode)" }
    }
    catch {
        throw "Codex protocol bridge is unreachable at $($env:BIRD_CODEX_API_BASE): $($_.Exception.Message)"
    }
}

if (-not $SkipPreflight) {
    foreach ($model in $Models) {
        foreach ($backend in $Backends) {
            $safeModel = $model -replace "[^A-Za-z0-9._-]", "_"
            $preflightOutput = Join-Path $resultRoot "preflight_$backend`_$safeModel.json"
            & $PythonExecutable -m tableflow_bench.extraction.bird_interact.cli preflight `
                --data $scoringData `
                --mode "a-interact" `
                --backend $backend `
                --db-service "http://127.0.0.1:6002" `
                --user-service "http://127.0.0.1:6001" `
                --system-service "http://127.0.0.1:6000" `
                --model $model `
                --expected-model $model `
                --output $preflightOutput
            if ($LASTEXITCODE -ne 0) {
                throw "Preflight failed for $backend/$model. Inspect $preflightOutput before spending benchmark budget."
            }
        }
    }
}

$manifestTaskIds = @((Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json).task_ids)
if ($manifestTaskIds.Count -ne 300) {
    throw "The locked a-interact manifest must contain exactly 300 task IDs."
}

$combinations = @()
foreach ($replicate in $Replicates) {
    foreach ($model in $Models) {
        foreach ($backend in $Backends) {
            $combinations += [PSCustomObject]@{ Replicate = $replicate; Model = $model; Backend = $backend }
        }
    }
}

for ($taskNumber = $StartAt; $taskNumber -le $EndAt; $taskNumber++) {
    $taskId = $manifestTaskIds[$taskNumber - 1]
    # Rotate all backend/model/replicate combinations per task so transient
    # gateway load cannot systematically favor one evaluated configuration.
    $offset = ($taskNumber - 1) % $combinations.Count
    $ordered = @($combinations[$offset..($combinations.Count - 1)])
    if ($offset -gt 0) { $ordered += @($combinations[0..($offset - 1)]) }

    foreach ($combo in $ordered) {
        $safeModel = $combo.Model -replace "[^A-Za-z0-9._-]", "_"
        $replicateLabel = "replicate-{0:D2}" -f $combo.Replicate
        $outputDirectory = Join-Path $resultRoot "a-interact/$safeModel/$replicateLabel"
        New-Item -ItemType Directory -Force -Path $outputDirectory | Out-Null
        $output = Join-Path $outputDirectory "$($combo.Backend).jsonl"
        $runId = "$RunLabel`_a_$safeModel`_$replicateLabel`_$($combo.Backend)"

        $record = $null
        for ($attempt = 1; $attempt -le $MaxInfraRetries; $attempt++) {
            Write-Host "[a-interact][$taskNumber/300][$taskId][$($combo.Model)][$replicateLabel][$($combo.Backend)] attempt $attempt/$MaxInfraRetries"
            & $PythonExecutable -m tableflow_bench.extraction.bird_interact.cli run `
                --data $scoringData `
                --manifest-data $publicData `
                --manifest $manifest `
                --mode "a-interact" `
                --backend $combo.Backend `
                --model $combo.Model `
                --run-id $runId `
                --resume `
                --db-service "http://127.0.0.1:6002" `
                --user-service "http://127.0.0.1:6001" `
                --output $output `
                --task-id $taskId
            if ($LASTEXITCODE -ne 0) {
                throw "$($combo.Backend)/$($combo.Model) task $taskNumber command failed with exit code $LASTEXITCODE."
            }
            $record = Get-Content -LiteralPath $output | ForEach-Object { $_ | ConvertFrom-Json } |
                Where-Object { $_.task_id -eq $taskId } | Select-Object -Last 1
            if ($null -eq $record) {
                throw "$($combo.Backend)/$($combo.Model) task $taskNumber produced no task record."
            }
            if ($blockingErrors -notcontains $record.error_class) { break }
            if ($attempt -lt $MaxInfraRetries) { Start-Sleep -Seconds (5 * $attempt) }
        }
        if ($blockingErrors -contains $record.error_class) {
            throw "$($combo.Backend)/$($combo.Model) task $taskNumber stopped after $MaxInfraRetries infrastructure retries: $($record.error_class): $($record.error)"
        }
    }
}

Write-Host "BIRD large-scale evaluation completed through task $EndAt. Results: $resultRoot"
