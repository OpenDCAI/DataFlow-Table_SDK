param(
    [Parameter(Mandatory = $true)]
    [string]$SourceResultDirectory,
    [Parameter(Mandatory = $true)]
    [string]$TargetResultDirectory
)

$ErrorActionPreference = "Stop"

$sourceRoot = (Resolve-Path -LiteralPath $SourceResultDirectory).Path
if (-not (Test-Path -LiteralPath $TargetResultDirectory)) {
    New-Item -ItemType Directory -Force -Path $TargetResultDirectory | Out-Null
}
$targetRoot = (Resolve-Path -LiteralPath $TargetResultDirectory).Path

$sourceStreamRoot = Join-Path $sourceRoot "a-interact"
$sourceFiles = if (Test-Path -LiteralPath $sourceStreamRoot) {
    @(Get-ChildItem -LiteralPath $sourceStreamRoot -Recurse -File -Filter "*.jsonl")
}
else {
    @()
}
if ($sourceFiles.Count -eq 0) {
    throw "No JSONL result streams found under $sourceRoot."
}

$copied = 0
foreach ($source in $sourceFiles) {
    # Resolve relative to the provider location rather than slicing strings;
    # Windows may expose the same directory through short and long path forms.
    Push-Location -LiteralPath $sourceRoot
    try {
        $relative = Resolve-Path -LiteralPath $source.FullName -Relative
        if ($relative.StartsWith(".\")) { $relative = $relative.Substring(2) }
    }
    finally {
        Pop-Location
    }
    $target = Join-Path $targetRoot $relative
    $targetParent = Split-Path -Parent $target
    New-Item -ItemType Directory -Force -Path $targetParent | Out-Null

    $existing = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
    if (Test-Path -LiteralPath $target) {
        foreach ($line in [System.IO.File]::ReadLines($target)) {
            $normalized = $line.TrimStart([char]0xFEFF)
            if ($normalized) { [void]$existing.Add($normalized) }
        }
    }

    $newLines = [System.Collections.Generic.List[string]]::new()
    foreach ($line in [System.IO.File]::ReadLines($source.FullName)) {
        $normalized = $line.TrimStart([char]0xFEFF)
        if (-not $normalized) { continue }
        # Fail before mutation if a worker emitted a partial or corrupt record.
        $null = $normalized | ConvertFrom-Json
        if ($existing.Add($normalized)) {
            $newLines.Add($normalized)
            $copied++
        }
    }
    if ($newLines.Count -gt 0) {
        # Windows PowerShell's -Encoding utf8 emits a BOM for a new file. JSONL
        # streams must remain plain UTF-8 so Python can resume isolated workers.
        [System.IO.File]::AppendAllLines(
            $target,
            $newLines,
            [System.Text.UTF8Encoding]::new($false)
        )
    }
}

Write-Host "Merged $copied new BIRD result record(s) from $sourceRoot into $targetRoot."
