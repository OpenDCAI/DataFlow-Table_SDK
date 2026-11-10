param(
    [Parameter(Mandatory = $true)]
    [string]$ResultDirectory,
    [Parameter(Mandatory = $true)]
    [string]$Model,
    [string]$Replicate = "replicate-01",
    [string[]]$Backends = @("our", "claude-code", "codex")
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path -LiteralPath $ResultDirectory).Path
$workerRoot = Join-Path $root "workers"
if (-not (Test-Path -LiteralPath $workerRoot -PathType Container)) {
    throw "Worker result directory is missing: $workerRoot"
}

function Write-Utf8NoBom([string]$Path, [string[]]$Lines) {
    $writer = [IO.StreamWriter]::new($Path, $false, [Text.UTF8Encoding]::new($false))
    try {
        foreach ($line in $Lines) { $writer.WriteLine($line) }
    }
    finally { $writer.Dispose() }
}

foreach ($backend in $Backends) {
    $chosen = @{}
    $metadata = @{}
    $sourceForTask = @{}
    $streams = @(Get-ChildItem -LiteralPath $workerRoot -Directory | ForEach-Object {
        Join-Path $_.FullName "$Model\\$Replicate\\$backend.jsonl"
    } | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf })

    foreach ($stream in $streams) {
        foreach ($line in [IO.File]::ReadLines($stream, [Text.UTF8Encoding]::new($false))) {
            try { $record = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json }
            catch { continue }
            $taskId = [string]$record.task_id
            if ([string]::IsNullOrWhiteSpace($taskId)) { continue }
            $isInfra = [string]$record.error_class -eq "infra_failure"
            if (-not $chosen.ContainsKey($taskId) -or -not $isInfra -or [string]$chosen[$taskId].error_class -eq "infra_failure") {
                $chosen[$taskId] = $record
                $sourceForTask[$taskId] = Split-Path -Parent $stream
            }
        }
    }

    $destination = Join-Path $root "$Model\\$Replicate"
    New-Item -ItemType Directory -Force -Path $destination | Out-Null
    $destinationStream = Join-Path $destination "$backend.jsonl"
    $lines = @($chosen.Keys | Sort-Object | ForEach-Object { $chosen[$_] | ConvertTo-Json -Depth 100 -Compress })
    Write-Utf8NoBom $destinationStream $lines

    # Preserve materialized submissions so later official scoring uses the same artifacts.
    $destinationSubmission = Join-Path $destination "${backend}_submission"
    foreach ($taskId in $chosen.Keys) {
        $sourceTask = Join-Path $sourceForTask[$taskId] "${backend}_submission\\$taskId"
        if (Test-Path -LiteralPath $sourceTask -PathType Container) {
            $targetTask = Join-Path $destinationSubmission $taskId
            New-Item -ItemType Directory -Force -Path $targetTask | Out-Null
            Get-ChildItem -LiteralPath $sourceTask -File -Force | ForEach-Object {
                Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $targetTask $_.Name) -Force
            }
        }
    }

    Write-Host "${backend}: merged $($chosen.Count) canonical task record(s)."
}
