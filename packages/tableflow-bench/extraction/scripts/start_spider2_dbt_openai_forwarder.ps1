param(
    [string]$PythonExecutable = "python",
    [int]$Port = 4035,
    [string[]]$Models = @("deepseek-v4-flash"),
    [string]$UsageLedgerPath = "",
    [switch]$ReplaceExisting
)

$ErrorActionPreference = "Stop"
if ($Models.Count -eq 0) { throw "Models must not be empty." }

foreach ($name in @("SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")) {
    $value = [Environment]::GetEnvironmentVariable($name, "User")
    if ($value) { Set-Item -Path "Env:$name" -Value $value }
}
if (-not $env:SPIDER2_DBT_API_BASE -or -not $env:SPIDER2_DBT_API_KEY) {
    throw "Save SPIDER2_DBT_API_BASE and SPIDER2_DBT_API_KEY before starting the Spider2-DBT forwarder."
}

$listener = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue
if ($listener) {
    if (-not $ReplaceExisting) {
        Write-Host "Spider2-DBT OpenAI forwarder is already listening on port $Port."
        return
    }
    foreach ($entry in $listener) {
        $process = Get-Process -Id $entry.OwningProcess -ErrorAction SilentlyContinue
        if ($null -eq $process -or $process.ProcessName -ne "python") {
            throw "Port $Port is held by an unexpected process."
        }
        Stop-Process -Id $entry.OwningProcess -Force
    }
}

# The reusable forwarder reads BIRD_* only as local process settings. This
# avoids persisting a Spider credential under a BIRD environment variable.
$env:BIRD_API_BASE = $env:SPIDER2_DBT_API_BASE
$env:BIRD_API_KEY = $env:SPIDER2_DBT_API_KEY
if ($UsageLedgerPath) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $UsageLedgerPath) | Out-Null
    $env:TABLEFLOW_USAGE_LEDGER = $UsageLedgerPath
}
$env:TABLEFLOW_USAGE_COMPONENT = "our-forwarder"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"
$logRoot = Join-Path $env:TEMP "dataflow-table-spider2-forwarder"
New-Item -ItemType Directory -Force -Path $logRoot | Out-Null

$modelArguments = ($Models | ForEach-Object { "'" + $_.Replace("'", "''") + "'" }) -join " "
$command = "python -m tableflow_bench.extraction.bird_interact.openai_chat_forwarder --port $Port --models $modelArguments"
Start-Process -FilePath "powershell.exe" -WindowStyle Hidden -ArgumentList @(
    "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $command
) -RedirectStandardOutput (Join-Path $logRoot "forwarder-$Port.stdout.log") `
  -RedirectStandardError (Join-Path $logRoot "forwarder-$Port.stderr.log") | Out-Null

for ($attempt = 0; $attempt -lt 60; $attempt++) {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$Port/v1/models" -TimeoutSec 2
        $models = @(($response.Content | ConvertFrom-Json).data | ForEach-Object { $_.id })
        if (@($Models | Where-Object { $_ -notin $models }).Count -eq 0) {
            Write-Host "Spider2-DBT OpenAI forwarder ready: http://127.0.0.1:$Port/v1"
            return
        }
    }
    catch { }
    Start-Sleep -Milliseconds 500
}
throw "Spider2-DBT OpenAI forwarder did not become ready. Inspect $logRoot."
