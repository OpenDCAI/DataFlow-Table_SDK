param(
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_deepseek_formal_r1_native_tool_history_20260920",
    [string]$RunLabel = "spider2_dbt_deepseek_formal_r1",
    [string]$Model = "deepseek-v4-flash",
    [ValidateRange(0, 100000)]
    [double]$InputPricePerM = 3,
    [ValidateRange(0, 100000)]
    [double]$OutputPricePerM = 9,
    [ValidateRange(0, 100000)]
    [double]$CachedInputPricePerM = 3,
    [ValidateRange(0, 100)]
    [double]$PriceMultiplier = 0.65,
    [ValidateRange(1, 10000)]
    [int]$StartAt = 1,
    # Zero means all locally executable tasks reported by preflight.
    [ValidateRange(0, 10000)]
    [int]$EndAt = 0,
    [ValidateRange(2, 9)]
    [int]$WorkerCount = 6,
    [ValidateRange(60, 1800)]
    [int]$PollSeconds = 300,
    [ValidateRange(60, 1800)]
    [int]$TaskTimeoutSeconds = 1800,
    [ValidateRange(1, 9)]
    [int]$MaxActiveAgentTasks = 1,
    [ValidateRange(1, 100)]
    [int]$ExternalCommandBudget = 20,
    [ValidateRange(1, 100)]
    [int]$OurMaxTurns = 20,
    [ValidateRange(1, 100000)]
    [int]$OurMaxOutputTokens = 2400,
    [switch]$OurDisableProviderJsonMode,
    [ValidateRange(1, 100)]
    [int]$MaxRecoveryCycles = 48,
    [ValidateRange(1, 100)]
    [int]$MinFreeDiskGB = 5
)

$ErrorActionPreference = "Stop"
if ($EndAt -ne 0 -and $StartAt -gt $EndAt) { throw "StartAt must not exceed EndAt." }
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultRoot = if ([IO.Path]::IsPathRooted($ResultDirectory)) {
    $ResultDirectory
}
else {
    Join-Path $projectRoot $ResultDirectory
}
New-Item -ItemType Directory -Force -Path $resultRoot | Out-Null
$statePath = Join-Path $resultRoot "evaluation_supervisor_state.json"
$usageLedgerRoot = Join-Path $resultRoot "usage-ledger"
New-Item -ItemType Directory -Force -Path $usageLedgerRoot | Out-Null
$env:TABLEFLOW_INPUT_PRICE_PER_M = [string]$InputPricePerM
$env:TABLEFLOW_OUTPUT_PRICE_PER_M = [string]$OutputPricePerM
$env:TABLEFLOW_CACHED_INPUT_PRICE_PER_M = [string]$CachedInputPricePerM
$env:TABLEFLOW_PRICE_MULTIPLIER = [string]$PriceMultiplier

function Set-ProcessEnvironmentFromUser {
    param([Parameter(Mandatory = $true)][string]$Name)
    $value = [Environment]::GetEnvironmentVariable($Name, "User")
    if ($value) { Set-Item -Path "Env:$Name" -Value $value }
}

function Save-SupervisorState {
    param([string]$Status, [string]$Detail = "")
    @{
        status = $Status
        detail = $Detail
        worker_count = $WorkerCount
        agent_concurrency_limit = $MaxActiveAgentTasks
        process_watchdog_seconds = $TaskTimeoutSeconds
        model_step_limit = $ExternalCommandBudget
        external_command_budget = $ExternalCommandBudget
        our_max_turns = $OurMaxTurns
        our_max_output_tokens = $OurMaxOutputTokens
        our_provider_json_mode = -not $OurDisableProviderJsonMode
        min_free_disk_gb = $MinFreeDiskGB
        start_at = $StartAt
        end_at = $EndAt
        run_label = $RunLabel
        model = $Model
        updated_at_utc = (Get-Date).ToUniversalTime().ToString("o")
    } | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding utf8
}

function Test-ModelGeneration {
    $base = $env:SPIDER2_DBT_API_BASE.TrimEnd("/")
    $body = @{
        model = $Model
        messages = @(@{ role = "user"; content = "Reply with exactly OK." })
        max_tokens = 4
        temperature = 0
    } | ConvertTo-Json -Depth 5
    try {
        $response = Invoke-RestMethod -Method Post -Uri "$base/chat/completions" `
            -Headers @{ Authorization = "Bearer $env:SPIDER2_DBT_API_KEY" } `
            -ContentType "application/json" -Body $body -TimeoutSec 45
        if (-not $response.choices) { throw "Gateway response did not include a completion choice." }
        $inputTokens = [int]($response.usage.prompt_tokens)
        $outputTokens = [int]($response.usage.completion_tokens)
        $cost = (($inputTokens * $InputPricePerM) + ($outputTokens * $OutputPricePerM)) * $PriceMultiplier / 1000000
        @{ timestamp_utc = (Get-Date).ToUniversalTime().ToString("o"); component = "supervisor-probe"; model = $Model; status = 200; request_id = [string]$response.id; input_tokens = $inputTokens; output_tokens = $outputTokens; cached_input_tokens = 0; estimated_cost_usd = $cost; error = "" } |
            ConvertTo-Json -Compress | Add-Content -LiteralPath (Join-Path $usageLedgerRoot "supervisor-probes.jsonl") -Encoding utf8
        return [pscustomobject]@{ ready = $true; detail = "HTTP 200" }
    }
    catch {
        $detail = $_.ErrorDetails.Message
        if ([string]::IsNullOrWhiteSpace($detail)) { $detail = $_.Exception.Message }
        $detail = ($detail -replace "[\r\n]+", " ").Trim()
        if ($detail.Length -gt 240) { $detail = $detail.Substring(0, 240) }
        $requestId = if ($detail -match "request id:\s*([A-Za-z0-9_-]+)") { $Matches[1] } else { "" }
        @{ timestamp_utc = (Get-Date).ToUniversalTime().ToString("o"); component = "supervisor-probe"; model = $Model; status = "error"; request_id = $requestId; input_tokens = 0; output_tokens = 0; cached_input_tokens = 0; estimated_cost_usd = 0; error = $detail } |
            ConvertTo-Json -Compress | Add-Content -LiteralPath (Join-Path $usageLedgerRoot "supervisor-probes.jsonl") -Encoding utf8
        return [pscustomobject]@{ ready = $false; detail = $detail }
    }
}

foreach ($name in @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")) {
    Set-ProcessEnvironmentFromUser -Name $name
    if ([string]::IsNullOrWhiteSpace((Get-Item -Path "Env:$name" -ErrorAction SilentlyContinue).Value)) {
        throw "Missing $name in the saved Spider2-DBT environment."
    }
}

try {
    for ($cycle = 1; $cycle -le $MaxRecoveryCycles; $cycle++) {
        do {
            $resultDrive = Get-PSDrive -Name ([IO.Path]::GetPathRoot($resultRoot).Substring(0, 1))
            $freeDiskGB = $resultDrive.Free / 1GB
            if ($freeDiskGB -ge $MinFreeDiskGB) { break }
            Save-SupervisorState -Status "waiting_for_disk_space" -Detail ("cycle {0}/{1}: {2:N2} GB free; requires at least {3} GB." -f $cycle, $MaxRecoveryCycles, $freeDiskGB, $MinFreeDiskGB)
            Write-Host ("Result volume has only {0:N2} GB free; waiting for at least {1} GB." -f $freeDiskGB, $MinFreeDiskGB) -ForegroundColor Yellow
            Start-Sleep -Seconds $PollSeconds
        } while ($true)

        do {
            $probe = Test-ModelGeneration
            if ($probe.ready) { break }
            Save-SupervisorState -Status "waiting_for_gateway" -Detail "cycle $cycle/$($MaxRecoveryCycles): $($probe.detail)"
            Write-Host "$Model generation is not ready; waiting $PollSeconds seconds. $($probe.detail)" -ForegroundColor Yellow
            Start-Sleep -Seconds $PollSeconds
        } while ($true)

        try {
            Save-SupervisorState -Status "starting_bridges" -Detail "cycle $cycle/$($MaxRecoveryCycles): gateway health check returned HTTP 200."
            & (Join-Path $PSScriptRoot "start_spider2_dbt_protocol_bridges.ps1") -ReplaceExisting -Models @($Model) -UsageLedgerDirectory $usageLedgerRoot -CodexWorkspaceToolBudget $ExternalCommandBudget
            & (Join-Path $PSScriptRoot "start_spider2_dbt_openai_forwarder.ps1") -ReplaceExisting -Models @($Model) -UsageLedgerPath (Join-Path $usageLedgerRoot "our-forwarder.jsonl")
            $env:SPIDER2_DBT_OUR_API_BASE = "http://127.0.0.1:4035/v1"

            Save-SupervisorState -Status "running" -Detail "cycle $cycle/$($MaxRecoveryCycles): launching $WorkerCount workers with $MaxActiveAgentTasks active agent slots."
            $parallelArguments = @{
                StartAt = $StartAt
                EndAt = $EndAt
                WorkerCount = $WorkerCount
                MaxActiveAgentTasks = $MaxActiveAgentTasks
                Models = @($Model)
                Backends = @("our", "claude-code", "codex")
                MaxTurns = $ExternalCommandBudget
                OurMaxTurns = $OurMaxTurns
                OurMaxOutputTokens = $OurMaxOutputTokens
                MaxInfraRetries = 1
                StopOnProviderCapacityFailure = $true
                RequestTimeoutSeconds = 180
                TransportRetries = 0
                TaskTimeoutSeconds = $TaskTimeoutSeconds
                ResultDirectory = $resultRoot
                RunLabel = $RunLabel
            }
            if ($OurDisableProviderJsonMode) { $parallelArguments.OurDisableProviderJsonMode = $true }
            & (Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1") @parallelArguments
            if ($LASTEXITCODE -ne 0) { throw "Parallel Spider2-DBT runner exited with code $LASTEXITCODE." }
            Save-SupervisorState -Status "completed" -Detail "Parallel runner completed on cycle $cycle."
            return
        }
        catch {
            # The resumable runner only raises after its circuit breaker sees
            # repeated infrastructure faults. Existing successful and agent
            # failure records remain untouched; a later cycle retries only
            # the infra records after the provider has recovered.
            $detail = $_.Exception.Message
            Save-SupervisorState -Status "waiting_after_partial_batch" -Detail "cycle $cycle/$($MaxRecoveryCycles): $detail"
            if ($cycle -eq $MaxRecoveryCycles) { throw }
            Write-Host "Parallel batch paused after infrastructure failures; retrying readiness in $PollSeconds seconds." -ForegroundColor Yellow
            Start-Sleep -Seconds $PollSeconds
        }
    }
}
catch {
    Save-SupervisorState -Status "stopped" -Detail $_.Exception.Message
    throw
}
