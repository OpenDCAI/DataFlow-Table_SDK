param(
    [Parameter(Mandatory = $true)][string]$ResultDirectory,
    [Parameter(Mandatory = $true)][string]$Model,
    [ValidateRange(1, 99)][int]$Replicate = 1
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultRoot = if ([IO.Path]::IsPathRooted($ResultDirectory)) {
    $ResultDirectory
}
else {
    Join-Path $projectRoot $ResultDirectory
}
$replicateRoot = Join-Path $resultRoot ("{0}/replicate-{1:D2}" -f $Model, $Replicate)

foreach ($backend in @("our", "claude-code", "codex")) {
    $recordsPath = Join-Path $replicateRoot "$backend.jsonl"
    if (-not (Test-Path -LiteralPath $recordsPath -PathType Leaf)) {
        throw "Missing canonical result stream: $recordsPath"
    }
    $latest = @{}
    foreach ($line in [IO.File]::ReadLines($recordsPath, [Text.UTF8Encoding]::new($false))) {
        if (-not $line.Trim()) { continue }
        try { $record = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json }
        catch { continue }
        $taskId = [string]$record.task_id
        if ($taskId) { $latest[$taskId] = $record }
    }

    $submission = Join-Path $replicateRoot ("{0}_submission" -f $backend)
    $rows = @()
    foreach ($taskId in ($latest.Keys | Sort-Object)) {
        $record = $latest[$taskId]
        if ($record.error_class -or $record.answer_type -ne "file" -or -not $record.answer_or_path) { continue }
        $candidate = Join-Path (Join-Path $submission $taskId) ([string]$record.answer_or_path)
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            Write-Warning "$backend/$taskId has a recorded submission but its DuckDB artifact is missing."
            continue
        }
        $rows += [ordered]@{
            instance_id = $taskId
            answer_or_path = [string]$record.answer_or_path
            answer_type = "file"
        }
    }
    New-Item -ItemType Directory -Force -Path $submission | Out-Null
    $destination = Join-Path $submission "results_metadata.jsonl"
    $temporary = "$destination.$([Guid]::NewGuid().ToString('N')).tmp"
    $lines = @($rows | ForEach-Object { $_ | ConvertTo-Json -Compress })
    [IO.File]::WriteAllLines($temporary, [string[]]$lines, [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $temporary -Destination $destination -Force
    Write-Host "${backend}: rebuilt $($rows.Count) scorer metadata records."
}
