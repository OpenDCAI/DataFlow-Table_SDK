param(
    [string]$PythonExecutable = "python",
    [int]$StartAt = 1,
    [int]$EndAt = 0,
    [int[]]$Replicates = @(1, 2, 3),
    [string[]]$Models = @("claude-sonnet-5", "gpt-5.6-terra", "deepseek-v4-flash"),
    [string[]]$Backends = @("our", "claude-code", "codex"),
    [string]$Manifest = "packages/tableflow-bench/extraction/manifests/spider2_lite_547_seed20260823.json",
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/spider2_large_scale_20260823",
    [string]$RunLabel = "spider2_large_scale_20260823",
    [switch]$SkipPreflight
)

$ErrorActionPreference = "Stop"
if ($Replicates.Count -eq 0 -or $Models.Count -eq 0 -or $Backends.Count -eq 0) {
    throw "Replicates, Models, and Backends must all be non-empty."
}
if (-not $env:SPIDER2_ROOT -or -not $env:SPIDER2_API_BASE -or -not $env:SPIDER2_API_KEY) {
    throw "Set SPIDER2_ROOT, SPIDER2_API_BASE, and SPIDER2_API_KEY before running."
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$spiderLite = Join-Path $env:SPIDER2_ROOT "spider2-lite"
$data = Join-Path $spiderLite "spider2-lite.jsonl"
$manifest = Join-Path $projectRoot $Manifest
$resultRoot = Join-Path $projectRoot $ResultDirectory
$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"

foreach ($path in @($data, $manifest)) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Required Spider input is missing: $path"
    }
}
$manifestTaskIds = @((Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json).task_ids)
$taskCount = $manifestTaskIds.Count
if ($EndAt -eq 0) { $EndAt = $taskCount }
if ($StartAt -lt 1 -or $EndAt -gt $taskCount -or $StartAt -gt $EndAt) {
    throw "StartAt/EndAt must define an inclusive range within 1..$taskCount for the locked manifest."
}
New-Item -ItemType Directory -Force -Path $resultRoot | Out-Null

if (-not $SkipPreflight) {
    $preflightOutput = Join-Path $resultRoot "preflight.json"
    $preflightArgs = @(
        "-m", "tableflow_bench.extraction.spider2.cli", "preflight",
        "--data", $data,
        "--manifest", $manifest,
        "--spider-root", $spiderLite,
        "--output", $preflightOutput
    )
    if ($env:SPIDER2_BIGQUERY_CREDENTIAL) {
        $preflightArgs += @("--bigquery-credential", $env:SPIDER2_BIGQUERY_CREDENTIAL)
    }
    if ($env:SPIDER2_SNOWFLAKE_CREDENTIAL) {
        $preflightArgs += @("--snowflake-credential", $env:SPIDER2_SNOWFLAKE_CREDENTIAL)
    }
    & $PythonExecutable @preflightArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Spider preflight failed. Inspect $preflightOutput before any model call."
    }
}

if ($Backends -contains "codex") {
    $codexApiBase = $env:SPIDER2_CODEX_API_BASE
    if (-not $codexApiBase) { $codexApiBase = $env:SPIDER2_API_BASE }
    $codexUri = [Uri]$codexApiBase
    if ($codexUri.IsLoopback) {
        try {
            # LiteLLM's /health probes configured upstream models and can
            # itself block or create avoidable provider traffic. /v1/models is
            # a local configuration query and is sufficient here.
            $probe = Invoke-WebRequest -UseBasicParsing -Uri "$($codexApiBase.TrimEnd('/'))/models" -TimeoutSec 5
            if ($probe.StatusCode -ne 200) { throw "HTTP $($probe.StatusCode)" }
        }
        catch {
            throw "Codex protocol bridge is unreachable at $codexApiBase. Start the local bridge before running."
        }
        try {
            $advertised = (Invoke-WebRequest -UseBasicParsing -Uri "$($codexApiBase.TrimEnd('/'))/models" -TimeoutSec 5).Content | ConvertFrom-Json
            $advertisedModels = @($advertised.data | ForEach-Object { $_.id })
            $missingModels = @($Models | Where-Object { $_ -notin $advertisedModels })
            if ($missingModels.Count -gt 0) {
                throw "Codex bridge does not advertise required model(s): $($missingModels -join ', ')"
            }
        }
        catch {
            throw "Codex protocol bridge model validation failed: $($_.Exception.Message)"
        }
    }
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
    # Rotate every configuration, preventing a persistent gateway condition
    # from favoring an early backend/model combination.
    $offset = ($taskNumber - 1) % $combinations.Count
    $ordered = @($combinations[$offset..($combinations.Count - 1)])
    if ($offset -gt 0) { $ordered += @($combinations[0..($offset - 1)]) }
    foreach ($combo in $ordered) {
        $safeModel = $combo.Model -replace "[^A-Za-z0-9._-]", "_"
        $replicateLabel = "replicate-{0:D2}" -f $combo.Replicate
        $outputDirectory = Join-Path $resultRoot "$safeModel/$replicateLabel"
        $sqlDirectory = Join-Path $outputDirectory "$($combo.Backend)_sql"
        $output = Join-Path $outputDirectory "$($combo.Backend).jsonl"
        $runId = "$RunLabel`_$safeModel`_$replicateLabel`_$($combo.Backend)"
        Write-Host "[$taskNumber/$taskCount][$taskId][$($combo.Model)][$replicateLabel][$($combo.Backend)] starting/resuming"
        & $PythonExecutable -m tableflow_bench.extraction.spider2.cli run `
            --data $data `
            --manifest $manifest `
            --spider-root $spiderLite `
            --backend $combo.Backend `
            --model $combo.Model `
            --run-id $runId `
            --output $output `
            --sql-directory $sqlDirectory `
            --task-id $taskId `
            --resume
        if ($LASTEXITCODE -ne 0) {
            throw "$($combo.Backend)/$($combo.Model) task $taskNumber command failed with exit code $LASTEXITCODE."
        }
    }
}

Write-Host "Spider 2.0-Lite SQL generation completed through task $EndAt. SQL and raw records: $resultRoot"
