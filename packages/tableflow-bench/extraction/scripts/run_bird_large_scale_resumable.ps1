param(
    [string]$PythonExecutable = "python",
    [int]$StartAt = 1,
    [int]$EndAt = 300,
    [int[]]$Replicates = @(1, 2, 3),
    [string[]]$Models = @("claude-sonnet-5", "gpt-5.6-terra", "deepseek-v4-flash"),
    [string[]]$Backends = @("our", "claude-code", "codex"),
    [string]$DbService = "http://127.0.0.1:6002",
    [string]$UserService = "http://127.0.0.1:6001",
    [string]$SystemService = "http://127.0.0.1:6000",
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/bird_large_scale_20260823",
    [string]$RunLabel = "bird_large_scale_20260823",
    [int]$MaxInfraRetries = 3,
    [ValidateSet("json_object", "prompt")]
    [string]$OurStructuredOutputMode = "prompt",
    [double]$OurTimeoutSeconds = 600,
    [double]$TaskTimeoutSeconds = 0,
    [ValidateRange(1, 40)]
    [int]$MaxActions = 40,
    [ValidateSet("action-json", "native-mcp")]
    [string]$CliAgentMode = "action-json",
    [switch]$OurJoinEvidenceRepair,
    [switch]$OurDirectDebugRepair,
    [switch]$OurGroundedQuerySpec,
    [switch]$SkipPreflight,
    [switch]$StopOnInfraFailure,
    # Preserve a previously scored task when a later resume attempt appended an
    # infrastructure failure. Disabled by default to retain historical resume semantics.
    [switch]$SkipIfAnyValidRecord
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
if ($OurTimeoutSeconds -lt 1) {
    throw "OurTimeoutSeconds must be at least one second."
}
if ($TaskTimeoutSeconds -lt 0) {
    throw "TaskTimeoutSeconds must be zero (disabled) or positive."
}
if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) {
    throw "Set BIRD_API_BASE and BIRD_API_KEY before running."
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$publicData = Join-Path $projectRoot "packages/tableflow-bench/extraction/data/bird-interact-lite/bird_interact_data.jsonl"
$scoringData = Join-Path $projectRoot "packages/tableflow-bench/extraction/data/bird-interact-lite/bird_interact_with_gt.jsonl"
$manifest = Join-Path $projectRoot "packages/tableflow-bench/extraction/manifests/bird_interact_lite_exp_a300_seed20260823.json"
# Allow isolated parallel workers to use their own absolute result roots while
# retaining the existing relative-path behavior for ordinary evaluation runs.
$resultRoot = if ([System.IO.Path]::IsPathRooted($ResultDirectory)) {
    $ResultDirectory
}
else {
    Join-Path $projectRoot $ResultDirectory
}
$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"
$env:BIRD_OUR_STRUCTURED_OUTPUT_MODE = $OurStructuredOutputMode
$env:BIRD_OUR_TIMEOUT_SECONDS = [string]$OurTimeoutSeconds
# A timeout imposed by the evaluator must be retried after its timeout profile
# is corrected; it is not a completed model attempt.
$blockingErrors = @("infra_failure", "cleanup_failure", "usage_unavailable", "quota_exhausted", "agent_timeout")
$fatalErrors = @("quota_exhausted")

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
    function Test-CodexBridgeModels([string]$BridgeBase, [string[]]$RequiredModels, [string]$Label) {
        if ($RequiredModels.Count -eq 0) { return }
        try {
            # Model enumeration is local-only: validate the bridge without
            # spending a benchmark request or probing the upstream provider.
            $bridgeUri = [Uri]$BridgeBase
            $modelsUri = "{0}://{1}:{2}/v1/models" -f $bridgeUri.Scheme, $bridgeUri.Host, $bridgeUri.Port
            $response = Invoke-WebRequest -UseBasicParsing -Uri $modelsUri -TimeoutSec 5
            if ($response.StatusCode -ne 200) { throw "HTTP $($response.StatusCode)" }
            $advertisedModels = @(($response.Content | ConvertFrom-Json).data | ForEach-Object { $_.id })
            $missingModels = @($RequiredModels | Where-Object { $_ -notin $advertisedModels })
            if ($missingModels.Count -gt 0) {
                throw "does not advertise required model(s): $($missingModels -join ', ')"
            }
        }
        catch {
            throw "Codex $Label bridge validation failed at ${BridgeBase}: $($_.Exception.Message)"
        }
    }

    $deepseekModels = @($Models | Where-Object { $_ -eq "deepseek-v4-flash" })
    $defaultCodexModels = @($Models | Where-Object { $_ -ne "deepseek-v4-flash" })
    Test-CodexBridgeModels $env:BIRD_CODEX_API_BASE $defaultCodexModels "default"
    if ($deepseekModels.Count -gt 0) {
        $deepseekBridge = $env:BIRD_CODEX_DEEPSEEK_API_BASE
        if (-not $deepseekBridge) {
            throw "Set BIRD_CODEX_DEEPSEEK_API_BASE to the localhost Responses-to-Chat bridge for deepseek-v4-flash."
        }
        Test-CodexBridgeModels $deepseekBridge $deepseekModels "DeepSeek"
    }
}

if ($Backends -contains "claude-code") {
    $nonClaudeModels = @($Models | Where-Object { $_ -notlike "claude-*" })
    if ($nonClaudeModels.Count -gt 0 -and -not $env:BIRD_CLAUDE_API_BASE) {
        throw "Claude Code needs BIRD_CLAUDE_API_BASE for non-Claude model(s): $($nonClaudeModels -join ', '). Start the localhost protocol bridge and point BIRD_CLAUDE_API_BASE to it."
    }
    if ($env:BIRD_CLAUDE_API_BASE) {
        $claudeUri = [Uri]$env:BIRD_CLAUDE_API_BASE
        $claudeModels = "{0}://{1}:{2}/v1/models" -f $claudeUri.Scheme, $claudeUri.Host, $claudeUri.Port
        try {
            $advertised = (Invoke-WebRequest -UseBasicParsing -Uri $claudeModels -TimeoutSec 5).Content | ConvertFrom-Json
            $advertisedModels = @($advertised.data | ForEach-Object { $_.id })
            $missingModels = @($nonClaudeModels | Where-Object { $_ -notin $advertisedModels })
            if ($missingModels.Count -gt 0) {
                throw "Claude Code bridge does not advertise required model(s): $($missingModels -join ', ')"
            }
        }
        catch {
            throw "Claude Code protocol bridge validation failed at $($env:BIRD_CLAUDE_API_BASE): $($_.Exception.Message)"
        }
    }
}

if (-not $SkipPreflight) {
    foreach ($model in $Models) {
        foreach ($backend in $Backends) {
            $safeModel = $model -replace "[^A-Za-z0-9._-]", "_"
            $preflightOutput = Join-Path $resultRoot "preflight_$backend`_$safeModel.json"
            $preflightPassed = $false
            for ($attempt = 1; $attempt -le 3; $attempt++) {
                & $PythonExecutable -m tableflow_bench.extraction.bird_interact.cli preflight `
                    --data $scoringData `
                    --mode "a-interact" `
                    --backend $backend `
                    --db-service $DbService `
                    --user-service $UserService `
                    --system-service $SystemService `
                    --model $model `
                    --expected-model $model `
                    --output $preflightOutput
                if ($LASTEXITCODE -eq 0) {
                    $preflightPassed = $true
                    break
                }
                if ($attempt -lt 3) {
                    Start-Sleep -Seconds 5
                }
            }
            if (-not $preflightPassed) {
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

# A transient network/service failure must not discard the rest of a long batch.
# Every attempt is already appended by the CLI; rerunning the same range will
# retry only records whose latest outcome remains an infrastructure failure.
$pendingInfraFailures = [System.Collections.Generic.List[string]]::new()

function Get-LastTaskRecord([string]$OutputPath, [string]$TaskId) {
    if (-not (Test-Path -LiteralPath $OutputPath)) { return $null }
    # Each output file has a single record stream for its backend/model/repeat,
    # so the last matching task row is the authoritative resumable state.
    return [System.IO.File]::ReadLines($OutputPath, [System.Text.UTF8Encoding]::new($false)) |
        ForEach-Object { $_.TrimStart([char]0xFEFF) | ConvertFrom-Json } |
        Where-Object { $_.task_id -eq $TaskId } | Select-Object -Last 1
}

function Get-LastValidTaskRecord([string]$OutputPath, [string]$TaskId) {
    if (-not (Test-Path -LiteralPath $OutputPath)) { return $null }
    return [System.IO.File]::ReadLines($OutputPath, [System.Text.UTF8Encoding]::new($false)) |
        ForEach-Object { $_.TrimStart([char]0xFEFF) | ConvertFrom-Json } |
        Where-Object { $_.task_id -eq $TaskId -and $blockingErrors -notcontains $_.error_class } |
        Select-Object -Last 1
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

        $record = Get-LastTaskRecord $output $taskId
        if ($SkipIfAnyValidRecord) {
            $validRecord = Get-LastValidTaskRecord $output $taskId
            if ($null -ne $validRecord) {
                Write-Host "[a-interact][$taskNumber/300][$taskId][$($combo.Model)][$replicateLabel][$($combo.Backend)] already has a valid result; skipping"
                continue
            }
        }
        if ($null -ne $record -and $blockingErrors -notcontains $record.error_class) {
            Write-Host "[a-interact][$taskNumber/300][$taskId][$($combo.Model)][$replicateLabel][$($combo.Backend)] already complete; skipping"
            continue
        }
        for ($attempt = 1; $attempt -le $MaxInfraRetries; $attempt++) {
            Write-Host "[a-interact][$taskNumber/300][$taskId][$($combo.Model)][$replicateLabel][$($combo.Backend)] attempt $attempt/$MaxInfraRetries"
            $ourInteractiveArguments = @()
            if ($combo.Backend -eq "our") {
                if ($OurJoinEvidenceRepair) { $ourInteractiveArguments += "--our-join-evidence-repair" }
                if ($OurDirectDebugRepair) { $ourInteractiveArguments += "--our-direct-debug-repair" }
                if ($OurGroundedQuerySpec) { $ourInteractiveArguments += "--our-grounded-query-spec" }
            }
            & $PythonExecutable -m tableflow_bench.extraction.bird_interact.cli run `
                --data $scoringData `
                --manifest-data $publicData `
                --manifest $manifest `
                --mode "a-interact" `
                --backend $combo.Backend `
                --model $combo.Model `
                --api-base $env:BIRD_API_BASE `
                --cli-agent-mode $CliAgentMode `
                --run-id $runId `
                --task-timeout-seconds $TaskTimeoutSeconds `
                --max-actions $MaxActions `
                --resume `
                --db-service $DbService `
                --user-service $UserService `
                --output $output `
                --task-id $taskId `
                @ourInteractiveArguments
            if ($LASTEXITCODE -ne 0) {
                throw "$($combo.Backend)/$($combo.Model) task $taskNumber command failed with exit code $LASTEXITCODE."
            }
            $record = Get-LastTaskRecord $output $taskId
            if ($null -eq $record) {
                throw "$($combo.Backend)/$($combo.Model) task $taskNumber produced no task record."
            }
            if ($fatalErrors -contains $record.error_class) {
                throw "$($combo.Backend)/$($combo.Model) task $taskNumber stopped because the provider rejected the request for insufficient quota: $($record.error)"
            }
            if ($blockingErrors -notcontains $record.error_class) { break }
            if ($attempt -lt $MaxInfraRetries) { Start-Sleep -Seconds (5 * $attempt) }
        }
        if ($blockingErrors -contains $record.error_class) {
            $errorDetail = [string]$record.error
            if ($errorDetail.Length -gt 2000) {
                $errorDetail = $errorDetail.Substring(0, 2000) + "... [truncated; full error remains in JSONL]"
            }
            $message = "$($combo.Backend)/$($combo.Model) task $taskNumber remains pending after $MaxInfraRetries infrastructure retries: $($record.error_class): $errorDetail"
            if ($StopOnInfraFailure) {
                throw $message
            }
            Write-Warning "$message. Continuing; rerun this range later to resume it."
            $pendingInfraFailures.Add($message)
        }
    }
}

$batchStatus = [ordered]@{
    run_label = $RunLabel
    start_at = $StartAt
    end_at = $EndAt
    completed_at_utc = (Get-Date).ToUniversalTime().ToString("o")
    pending_infrastructure_failures = @($pendingInfraFailures)
    our_structured_output_mode = $OurStructuredOutputMode
    our_timeout_seconds = $OurTimeoutSeconds
    cli_agent_mode = $CliAgentMode
    our_join_evidence_repair = [bool]$OurJoinEvidenceRepair
    our_direct_debug_repair = [bool]$OurDirectDebugRepair
    our_grounded_query_spec = [bool]$OurGroundedQuerySpec
}
$statusPath = Join-Path $resultRoot "batch_status_$StartAt`_$EndAt.json"
# Windows PowerShell 5.1 does not recognize utf8NoBOM. A UTF-8 BOM is safe for
# this JSON status artifact and keeps the resumable runner usable from both the
# ordinary PowerShell console and the background scheduler.
$batchStatus | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statusPath -Encoding utf8

if ($pendingInfraFailures.Count -gt 0) {
    Write-Warning "BIRD batch reached task $EndAt with $($pendingInfraFailures.Count) pending infrastructure record(s). Resume the same range after the service recovers. Status: $statusPath"
}
else {
    Write-Host "BIRD large-scale evaluation completed through task $EndAt. Results: $resultRoot"
}
