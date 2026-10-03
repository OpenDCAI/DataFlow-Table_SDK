param(
    [Parameter(Mandatory = $true)]
    [string]$SourceWorkbook,

    [Parameter(Mandatory = $true)]
    [string]$DestinationWorkbook,

    [ValidateRange(30, 1800)]
    [int]$TimeoutSeconds = 900
)

$ErrorActionPreference = 'Stop'

$sourcePath = (Resolve-Path -LiteralPath $SourceWorkbook).Path
$destinationPath = [System.IO.Path]::GetFullPath($DestinationWorkbook)
$sourceExtension = [System.IO.Path]::GetExtension($sourcePath).ToLowerInvariant()
$destinationExtension = [System.IO.Path]::GetExtension($destinationPath).ToLowerInvariant()
if ($sourceExtension -notin @('.xlsx', '.xlsm', '.xltx', '.xltm', '.xls')) {
    throw "Unsupported Excel workbook extension: $sourceExtension"
}
if ($sourceExtension -ne $destinationExtension) {
    throw 'Source and destination extensions must match so the Excel package type is preserved.'
}
if ([System.StringComparer]::OrdinalIgnoreCase.Equals($sourcePath, $destinationPath)) {
    throw 'Source and destination must differ so the source artifact remains immutable.'
}
if (Test-Path -LiteralPath $destinationPath) {
    throw "Refusing to overwrite an existing destination: $destinationPath"
}

$excelCandidates = @(
    'C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE',
    'C:\Program Files (x86)\Microsoft Office\root\Office16\EXCEL.EXE',
    'C:\Program Files\Microsoft Office\Office16\EXCEL.EXE',
    'C:\Program Files (x86)\Microsoft Office\Office16\EXCEL.EXE'
)
$excelPath = $excelCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $excelPath) {
    throw 'Microsoft Excel executable was not found in a supported Office installation path.'
}

$helperSource = Join-Path $PSScriptRoot 'refresh_excel_workbook.vbs'
if (-not (Test-Path -LiteralPath $helperSource)) {
    throw "Missing Excel refresh helper: $helperSource"
}

$temporaryRoot = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
$stagePath = Join-Path $temporaryRoot ("tableflow-excel-" + [guid]::NewGuid().ToString('N').Substring(0, 10))
$taskName = 'TableFlowExcelRefresh-' + [guid]::NewGuid().ToString('N').Substring(0, 10)
$taskCreated = $false

try {
    New-Item -ItemType Directory -Path $stagePath -Force | Out-Null
    $stagePath = (Resolve-Path -LiteralPath $stagePath).Path
    if (-not $stagePath.StartsWith($temporaryRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Unsafe temporary staging path: $stagePath"
    }

    $stageWorkbook = Join-Path $stagePath ("w" + $sourceExtension)
    $stageHelper = Join-Path $stagePath 'r.vbs'
    $statusPath = Join-Path $stagePath 'status.txt'
    Copy-Item -LiteralPath $sourcePath -Destination $stageWorkbook
    Copy-Item -LiteralPath $helperSource -Destination $stageHelper

    $taskAction = "wscript.exe //B //Nologo `"$stageHelper`" `"$stageWorkbook`" `"$statusPath`" $TimeoutSeconds"
    $scheduledAt = (Get-Date).AddMinutes(2)
    $startTime = $scheduledAt.ToString('HH:mm', [System.Globalization.CultureInfo]::InvariantCulture)
    $startDate = $scheduledAt.ToString('yyyy/MM/dd', [System.Globalization.CultureInfo]::InvariantCulture)

    & schtasks.exe /Create /TN $taskName /TR $taskAction /SC ONCE /ST $startTime /SD $startDate /IT /F | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Unable to create interactive task (exit $LASTEXITCODE)." }
    $taskCreated = $true
    & schtasks.exe /Run /TN $taskName | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Unable to start interactive task (exit $LASTEXITCODE)." }

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while (-not (Test-Path -LiteralPath $statusPath)) {
        if ((Get-Date) -ge $deadline) { throw "Excel refresh timed out after $TimeoutSeconds seconds." }
        Start-Sleep -Milliseconds 500
    }
    $status = @(Get-Content -LiteralPath $statusPath)
    if ($status.Count -eq 0 -or $status[0] -ne 'ok') {
        throw ('Excel refresh failed: ' + ($status -join ' | '))
    }

    $destinationDirectory = Split-Path -Parent $destinationPath
    if ($destinationDirectory) {
        New-Item -ItemType Directory -Path $destinationDirectory -Force | Out-Null
    }
    Copy-Item -LiteralPath $stageWorkbook -Destination $destinationPath
    $sourceHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $sourcePath).Hash.ToLowerInvariant()
    $destinationHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $destinationPath).Hash.ToLowerInvariant()
    [pscustomobject]@{
        status = 'ok'
        source = $sourcePath
        source_sha256 = $sourceHash
        destination = $destinationPath
        destination_sha256 = $destinationHash
        excel = $excelPath
    } | ConvertTo-Json -Depth 3
}
finally {
    if ($taskCreated) {
        & schtasks.exe /End /TN $taskName 2>$null | Out-Null
        & schtasks.exe /Delete /TN $taskName /F | Out-Null
    }
    if (Test-Path -LiteralPath $stagePath) {
        $resolvedStage = (Resolve-Path -LiteralPath $stagePath).Path
        if ($resolvedStage.StartsWith($temporaryRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
            Remove-Item -LiteralPath $resolvedStage -Recurse -Force
        }
    }
}
