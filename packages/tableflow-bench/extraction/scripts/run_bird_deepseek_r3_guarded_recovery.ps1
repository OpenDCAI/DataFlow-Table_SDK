param(
    [ValidateRange(2, 8)]
    [int]$WorkerCount = 4,
    [ValidateRange(1, 12)]
    [int]$MaxPasses = 8,
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_deepseek_v4_flash_fair_r3_20260927"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultRoot = Join-Path $projectRoot $ResultDirectory
$runner = Join-Path $PSScriptRoot "run_bird_deepseek_parallel_resumable.ps1"
$statePath = Join-Path $resultRoot "guarded_recovery_state.json"

foreach ($name in @("BIRD_API_BASE", "BIRD_API_KEY")) {
    $value = [Environment]::GetEnvironmentVariable($name, "User")
    if ([string]::IsNullOrWhiteSpace($value)) { throw "Saved user environment variable $name is missing." }
    Set-Item -Path "Env:$name" -Value $value
}

function Get-InfraCount {
    $latest = @{}
    Get-ChildItem -LiteralPath $resultRoot -Recurse -File -Filter "*.jsonl" -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @("our.jsonl", "claude-code.jsonl", "codex.jsonl") } | ForEach-Object {
            try {
                foreach ($line in [IO.File]::ReadLines($_.FullName, [Text.UTF8Encoding]::new($false))) {
                    if ([string]::IsNullOrWhiteSpace($line)) { continue }
                    try { $record = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json } catch { continue }
                    if ($record.backend -and $record.task_id) { $latest["$($record.backend)/$($record.task_id)"] = $record }
                }
            } catch { }
        }
    return @($latest.Values | Where-Object { $_.error_class -eq "infra_failure" }).Count
}

for ($pass = 1; $pass -le $MaxPasses; $pass++) {
    $before = Get-InfraCount
    [ordered]@{ status="running"; pass=$pass; max_passes=$MaxPasses; infra_before=$before; updated_at=(Get-Date).ToString("o") } |
        ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding utf8
    if ($before -eq 0) { break }
    $issue = ""
    try {
        & $runner -StartAt 1 -EndAt 300 -WorkerCount $WorkerCount `
            -TaskTimeoutSeconds 180 -NativeMcpTimeoutSeconds 150 -CliAgentMode action-json `
            -ResultDirectory $ResultDirectory -RunLabel "bird_zcloud_deepseek_v4_flash_fair_r3_20260927" `
            -SkipIfAnyValidRecord -SkipPreflight
    }
    catch { $issue = $_.Exception.Message }
    $after = Get-InfraCount
    [ordered]@{ status=if($after -eq 0){"complete"}else{"retrying"}; pass=$pass; max_passes=$MaxPasses; infra_before=$before; infra_after=$after; detail=$issue; updated_at=(Get-Date).ToString("o") } |
        ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding utf8
    if ($after -eq 0) { break }
    Start-Sleep -Seconds ([Math]::Min(90, 15 * $pass))
}
$remaining = Get-InfraCount
[ordered]@{ status=if($remaining -eq 0){"complete"}else{"stopped_with_infra"}; remaining_infra=$remaining; updated_at=(Get-Date).ToString("o") } |
    ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding utf8
if ($remaining -gt 0) { exit 2 }
