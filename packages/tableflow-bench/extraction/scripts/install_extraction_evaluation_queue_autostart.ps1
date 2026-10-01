param(
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
$taskName = "DataFlowTableExtractionEvaluationQueue"
$queueScript = Join-Path $PSScriptRoot "run_extraction_evaluation_queue.ps1"

if ($Remove) {
    schtasks.exe /Delete /TN $taskName /F | Out-Null
    Write-Host "Removed scheduled task $taskName. Existing completed result files remain untouched."
    exit 0
}

if (-not (Test-Path -LiteralPath $queueScript)) {
    throw "Queue supervisor is missing: $queueScript"
}

# The queue has a named mutex, so this recurring local task is safe even when
# a manually launched supervisor is still running. It does not persist API
# credentials in the task definition. Explicit battery settings are important
# for long evaluations on a laptop: Windows must neither block a restart nor
# terminate an active batch after unplugging the charger.
$arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $queueScript
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $arguments
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 30) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 72)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "Registered $taskName. It checks every 30 minutes and resumes unfinished evaluation batches from their JSONL records without duplicating an active run."
