param(
    [int]$StartAt = 1,
    [int]$EndAt = 300,
    [ValidateRange(1, 8)]
    [int]$WorkerCount = 4,
    [ValidateRange(1, 50)]
    [int]$BatchSize = 15,
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_gpt_terra_fair_r2_h90_20260929",
    [string]$RunLabel = "bird_zcloud_gpt_terra_fair_r2_h90_20260929"
)

$ErrorActionPreference = "Stop"
$parallelRunner = Join-Path $PSScriptRoot "run_bird_deepseek_parallel_resumable.ps1"

# Match DeepSeek r2/r3: headless action-json with a 90-second per-request
# watchdog. Task-level timeout remains disabled so completed actions persist.
& $parallelRunner `
    -StartAt $StartAt `
    -EndAt $EndAt `
    -WorkerCount $WorkerCount `
    -BatchSize $BatchSize `
    -TaskTimeoutSeconds 0 `
    -NativeMcpTimeoutSeconds 90 `
    -CliAgentMode action-json `
    -Model "gpt-5.6-terra" `
    -ServiceModel "openai/gpt-5.6-terra" `
    -OurStructuredOutputMode json_object `
    -HeadlessTimeoutSeconds 90 `
    -OurTimeoutSeconds 90 `
    -ResultDirectory $ResultDirectory `
    -RunLabel $RunLabel `
    -SkipWorkerHistorySeed `
    -SkipIfAnyValidRecord

if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
    throw "GPT BIRD parallel evaluation exited with code $LASTEXITCODE."
}
