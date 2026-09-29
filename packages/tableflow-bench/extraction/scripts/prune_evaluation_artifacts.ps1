param(
    [switch]$Apply
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultsRoot = Join-Path $projectRoot "packages/tableflow-bench/extraction/results"
$tempRoot = Join-Path $env:LOCALAPPDATA "Temp"

function Get-DirectorySizeGiB([string]$Path) {
    $bytes = (Get-ChildItem -LiteralPath $Path -Recurse -File -Force -ErrorAction SilentlyContinue |
        Measure-Object -Property Length -Sum).Sum
    return [math]::Round(([double]$bytes / 1GB), 3)
}

function Add-Target([System.Collections.Generic.List[string]]$Targets, [string]$Path, [string]$Root) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $resolved = (Resolve-Path -LiteralPath $Path).Path
    $resolvedRoot = (Resolve-Path -LiteralPath $Root).Path
    if (-not $resolved.StartsWith($resolvedRoot, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to prune outside the approved root: $resolved"
    }
    if (-not $Targets.Contains($resolved)) { $Targets.Add($resolved) }
}

$targets = [System.Collections.Generic.List[string]]::new()
$formalRuns = @(
    "spider2_dbt_deepseek_formal_r2_harness20_20260927",
    "spider2_dbt_deepseek_formal_r3_harness20_20260927"
)

foreach ($run in $formalRuns) {
    $runRoot = Join-Path $resultsRoot $run
    if (-not (Test-Path -LiteralPath $runRoot)) { continue }
    Get-ChildItem -LiteralPath $runRoot -Directory -Recurse -Force -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -eq "workers" -or $_.Name -match "_submission$" } |
        ForEach-Object { Add-Target -Targets $targets -Path $_.FullName -Root $resultsRoot }
}

# These were intermediate protocol/recovery runs. Their final DeepSeek records
# were consolidated into the retained r2/r3 canonical streams above.
$obsoleteRuns = @(
    "spider2_dbt_deepseek_retry20_fair300_20260922",
    "spider2_dbt_deepseek_our_harness20_completion_20260927",
    "spider2_dbt_deepseek_codex_harness20_r1_20260924",
    "spider2_dbt_deepseek_step20_harness_v2_recovery_20260922",
    "spider2_dbt_deepseek_claude_code_harness20_completion_20260927",
    "spider2_dbt_deepseek_300s_step20_recovery_20260922",
    "spider2_dbt_deepseek_strict_recovery_our_codex_20260923",
    "spider2_dbt_deepseek_formal_r3_harness20_20260928"
)
foreach ($run in $obsoleteRuns) {
    Add-Target -Targets $targets -Path (Join-Path $resultsRoot $run) -Root $resultsRoot
}

# BIRD r2/r3 worker folders are duplicate chunk streams. The compacted
# canonical streams in their sibling run directories are retained instead.
foreach ($workerRoot in @(
    "bird_zcloud_deepseek_v4_flash_fair_r2_20260927_workers",
    "bird_zcloud_deepseek_v4_flash_fair_r3_20260927_workers"
)) {
    Add-Target -Targets $targets -Path (Join-Path $resultsRoot $workerRoot) -Root $resultsRoot
}

# Task workspaces are disposable after their terminal JSONL records have been
# merged. Skip workspaces touched in the last two hours in case a run is active.
Get-ChildItem -LiteralPath $tempRoot -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match "^tableflow-spider2-dbt-" -and $_.LastWriteTime -lt (Get-Date).AddHours(-2) } |
    ForEach-Object { Add-Target -Targets $targets -Path $_.FullName -Root $tempRoot }

$plan = @($targets | ForEach-Object {
    [pscustomobject]@{ Path = $_; GiB = Get-DirectorySizeGiB $_ }
} | Sort-Object GiB -Descending)
$plan | Format-Table -AutoSize
$total = [math]::Round(($plan | Measure-Object -Property GiB -Sum).Sum, 2)
Write-Host "Planned reclaim: $total GiB across $($plan.Count) approved directories."

if (-not $Apply) {
    Write-Host "Dry run only. Re-run with -Apply to delete the listed directories."
    return
}

foreach ($item in $plan) {
    Remove-Item -LiteralPath $item.Path -Recurse -Force -ErrorAction Stop
}
Get-PSDrive D | Select-Object Name, @{ Name = "FreeGiB"; Expression = { [math]::Round($_.Free / 1GB, 2) } } |
    Format-Table -AutoSize
