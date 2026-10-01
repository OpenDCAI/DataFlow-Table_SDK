param(
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_gpt_terra_fair_r2_20260929",
    [ValidateRange(10, 3600)]
    [int]$RefreshSeconds = 30
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$root = if ([IO.Path]::IsPathRooted($ResultDirectory)) { $ResultDirectory } else { Join-Path $projectRoot $ResultDirectory }
$streamRoot = Join-Path $root "a-interact/gpt-5.6-terra/replicate-01"

function Read-EffectiveRecords([string]$Path) {
    $latest = @{}
    $lastValid = @{}
    if (-not (Test-Path -LiteralPath $Path)) { return @{ Latest = $latest; Valid = $lastValid } }
    try {
        foreach ($line in [IO.File]::ReadLines($Path, [Text.UTF8Encoding]::new($false))) {
            try {
                $row = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json
                if ($row.task_id) {
                    $taskId = [string]$row.task_id
                    $latest[$taskId] = $row
                    if ($row.error_class -notin @("infra_failure", "agent_timeout")) { $lastValid[$taskId] = $row }
                }
            } catch { }
        }
    } catch { }
    return @{ Latest = $latest; Valid = $lastValid }
}

while ($true) {
    Clear-Host
    Write-Host "BIRD-Interact GPT r2 progress" -ForegroundColor Cyan
    Write-Host (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
    $active = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match [regex]::Escape($root) })
    Write-Host ("Active evaluation processes: {0} (Python agents: {1})" -f $active.Count, @($active | Where-Object Name -eq "python.exe").Count) -ForegroundColor Yellow
    Write-Host ""

    foreach ($backend in "our", "claude-code", "codex") {
        $records = Read-EffectiveRecords (Join-Path $streamRoot "$backend.jsonl")
        $rows = @($records.Latest.Values)
        $valid = @($records.Valid.Values)
        $pending = @($rows | Where-Object {
            $_.error_class -in @("infra_failure", "agent_timeout") -and
            -not $records.Valid.ContainsKey([string]$_.task_id)
        })
        $p1 = @($valid | Where-Object { $_.phase1_passed -eq $true }).Count
        $p2 = @($valid | Where-Object { $_.phase2_passed -eq $true }).Count
        $latest = $rows | Select-Object -Last 1
        $tail = if ($latest) { " latest=$($latest.task_id)" } else { "" }
        Write-Host ("{0,-12} effective {1,3}/300  remaining {2,3}  retry {3,2}  P1 {4,3}  P2 {5,3}{6}" -f $backend, $valid.Count, (300 - $valid.Count), $pending.Count, $p1, $p2, $tail)
    }

    Write-Host ""
    Write-Host "Refreshes every $RefreshSeconds seconds. Ctrl+C closes only this monitor." -ForegroundColor DarkGray
    Start-Sleep -Seconds $RefreshSeconds
}
