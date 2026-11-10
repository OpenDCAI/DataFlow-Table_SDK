param(
    [string]$PythonExecutable = "python",
    [int]$Port = 4029,
    [string[]]$Models = @("gpt-5.6-terra"),
    [ValidateRange(1, 600)]
    [int]$RequestTimeoutSeconds = 600
)

$ErrorActionPreference = "Stop"

foreach ($name in @("BIRD_API_BASE", "BIRD_API_KEY")) {
    if (-not (Get-Item -Path "Env:$name" -ErrorAction SilentlyContinue).Value) {
        $saved = [Environment]::GetEnvironmentVariable($name, "User")
        if ($saved) { Set-Item -Path "Env:$name" -Value $saved }
    }
}
if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) {
    throw "Set saved BIRD_API_BASE and BIRD_API_KEY before starting the forwarder."
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"
Write-Host "Starting local OpenAI Chat forwarder on 127.0.0.1:$Port"
& $PythonExecutable -m tableflow_bench.extraction.bird_interact.openai_chat_forwarder `
    --port $Port `
    --models $Models `
    --request-timeout-seconds $RequestTimeoutSeconds
