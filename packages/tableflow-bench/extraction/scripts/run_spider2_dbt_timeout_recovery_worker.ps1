param(
    [Parameter(Mandatory = $true)][string]$ResultDirectory,
    [Parameter(Mandatory = $true)][ValidateSet("our", "claude-code", "codex")][string]$Backend,
    [Parameter(Mandatory = $true)][string]$TaskFile,
    [Parameter(Mandatory = $true)][string]$Model,
    [Parameter(Mandatory = $true)][int]$MaxTurns,
    [Parameter(Mandatory = $true)][int]$ProcessWatchdogSeconds,
    [string]$RunLabel = "spider2_dbt_300s_step_recovery",
    [switch]$ValidateOnly
)

$ErrorActionPreference = "Stop"
$taskIds = @((Get-Content -LiteralPath $TaskFile -Raw | ConvertFrom-Json) | ForEach-Object { [string]$_ })
if ($taskIds.Count -eq 0) { throw "Recovery worker received an empty task file." }

$env:SPIDER2_DBT_CLAUDE_API_BASE = "http://127.0.0.1:4033/v1"
$env:SPIDER2_DBT_CODEX_API_BASE = "http://127.0.0.1:4034/v1"
$env:SPIDER2_DBT_OUR_API_BASE = "http://127.0.0.1:4035/v1"

if ($ValidateOnly) {
    @{
        status = "validated"
        result_directory = $ResultDirectory
        backend = $Backend
        task_file = $TaskFile
        task_count = $taskIds.Count
        first_task = $taskIds[0]
        last_task = $taskIds[-1]
        model = $Model
        run_label = $RunLabel
        max_turns = $MaxTurns
        our_task_timeout_seconds = 0
        process_watchdog_seconds = $ProcessWatchdogSeconds
    } | ConvertTo-Json -Compress
    exit 0
}

& (Join-Path $PSScriptRoot "run_spider2_dbt_resumable.ps1") `
    -StartAt 1 `
    -EndAt $taskIds.Count `
    -TaskIds $taskIds `
    -Models @($Model) `
    -Backends @($Backend) `
    -MaxTurns $MaxTurns `
    -OurMaxTurns $MaxTurns `
    -CompletionGraceTurns 0 `
    -MaxInfraRetries 1 `
    -RequestTimeoutSeconds 180 `
    -TransportRetries 1 `
    -HeadlessTimeoutSeconds $ProcessWatchdogSeconds `
    -ConsecutiveInfraFailureLimit 3 `
    -ResultDirectory $ResultDirectory `
    -RunLabel $RunLabel `
    -SkipPreflight

if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
