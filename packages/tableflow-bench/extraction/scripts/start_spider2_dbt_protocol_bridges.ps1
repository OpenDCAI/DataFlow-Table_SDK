param(
    [int]$ClaudePort = 4033,
    [int]$CodexPort = 4034,
    [string]$PythonExecutable = "python",
    [string[]]$Models = @("deepseek-v4-flash"),
    [switch]$ReplaceExisting,
    [string]$UsageLedgerDirectory = "",
    [ValidateRange(1, 200)]
    [int]$CodexWorkspaceToolBudget = 48
)

$ErrorActionPreference = "Stop"
if ($Models.Count -eq 0) { throw "Models must not be empty." }

function Set-ProcessEnvironmentFromUser {
    param([Parameter(Mandatory = $true)][string]$Name)
    $value = [Environment]::GetEnvironmentVariable($Name, "User")
    if ($value) { Set-Item -Path "Env:$Name" -Value $value }
}

foreach ($name in @("SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")) {
    Set-ProcessEnvironmentFromUser -Name $name
}
if (-not $env:SPIDER2_DBT_API_BASE -or -not $env:SPIDER2_DBT_API_KEY) {
    throw "Save SPIDER2_DBT_API_BASE and SPIDER2_DBT_API_KEY before starting the Spider2-DBT protocol bridges."
}

# The reusable bridge reads BIRD_* only as its upstream connection settings.
# Keep these values process-local: no Spider credential is persisted as BIRD
# configuration and neither value is written to a log or result artifact.
$env:BIRD_API_BASE = $env:SPIDER2_DBT_API_BASE
$env:BIRD_API_KEY = $env:SPIDER2_DBT_API_KEY
# DeepSeek's current route accepts the standard system, assistant tool-call,
# and tool-result history. Do not collapse that history into text: doing so
# prevents headless CLIs from continuing their local Bash/tool loop.
Remove-Item Env:TABLEFLOW_CHAT_USER_ASSISTANT_ONLY -ErrorAction SilentlyContinue

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$claudeBridge = Join-Path $projectRoot "packages/tableflow-bench/extraction/scripts/start_claude_messages_bridge.ps1"
$codexBridge = Join-Path $projectRoot "packages/tableflow-bench/extraction/scripts/start_codex_responses_bridge.ps1"
$logRoot = Join-Path $env:TEMP "dataflow-table-spider2-bridges"
New-Item -ItemType Directory -Force -Path $logRoot | Out-Null

function Start-Bridge {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][string]$ScriptPath,
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$ExtraArguments,
        [Parameter(Mandatory = $true)][string]$Component
    )
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
    if ($listeners.Count -gt 0) {
        if (-not $ReplaceExisting) { return }
        foreach ($listener in $listeners) {
            $process = Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue
            if ($null -eq $process -or $process.ProcessName -ne "python") {
                throw "Port $Port is held by an unexpected process."
            }
            Stop-Process -Id $listener.OwningProcess -Force
        }
        Start-Sleep -Milliseconds 500
    }
    $escaped = $ScriptPath.Replace("'", "''")
    $modelArguments = ($Models | ForEach-Object { "'" + $_.Replace("'", "''") + "'" }) -join ","
    $command = "& '$escaped' -PythonExecutable '$PythonExecutable' -Port $Port -Models @($modelArguments) $ExtraArguments"
    $priorLedger = $env:TABLEFLOW_USAGE_LEDGER
    $priorComponent = $env:TABLEFLOW_USAGE_COMPONENT
    try {
        if ($UsageLedgerDirectory) {
            New-Item -ItemType Directory -Force -Path $UsageLedgerDirectory | Out-Null
            $env:TABLEFLOW_USAGE_LEDGER = Join-Path $UsageLedgerDirectory "$Component.jsonl"
        }
        $env:TABLEFLOW_USAGE_COMPONENT = $Component
        Start-Process -FilePath "powershell.exe" -WindowStyle Hidden -ArgumentList @(
            "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $command
        ) -RedirectStandardOutput (Join-Path $logRoot "bridge-$Port.stdout.log") `
          -RedirectStandardError (Join-Path $logRoot "bridge-$Port.stderr.log") | Out-Null
    }
    finally {
        $env:TABLEFLOW_USAGE_LEDGER = $priorLedger
        $env:TABLEFLOW_USAGE_COMPONENT = $priorComponent
    }
}

function Assert-Bridge {
    param([int]$Port, [string[]]$ExpectedModels)
    for ($attempt = 0; $attempt -lt 120; $attempt++) {
        try {
            $response = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$Port/v1/models" -TimeoutSec 2
            $models = @(($response.Content | ConvertFrom-Json).data | ForEach-Object { $_.id })
            if (@($ExpectedModels | Where-Object { $_ -notin $models }).Count -eq 0) { return }
        }
        catch { }
        Start-Sleep -Milliseconds 500
    }
    throw "Spider2-DBT protocol bridge on port $Port did not become ready. Inspect $logRoot."
}

# Claude Code needs Messages-to-Chat. Codex needs Responses-to-Chat plus its
# normal local-shell capability for the isolated writable DBT workspace.
Start-Bridge -Port $ClaudePort -ScriptPath $claudeBridge -ExtraArguments "" -Component "claude-code-bridge"
Start-Bridge -Port $CodexPort -ScriptPath $codexBridge -ExtraArguments "-DisableBirdFunctionInjection -EnableWorkspaceTools -MaxWorkspaceToolCalls $CodexWorkspaceToolBudget" -Component "codex-bridge"
Assert-Bridge -Port $ClaudePort -ExpectedModels $Models
Assert-Bridge -Port $CodexPort -ExpectedModels $Models

$env:SPIDER2_DBT_CLAUDE_API_BASE = "http://127.0.0.1:$ClaudePort/v1"
$env:SPIDER2_DBT_CODEX_API_BASE = "http://127.0.0.1:$CodexPort/v1"
Write-Host "Spider2-DBT bridges ready for $($Models -join ', '): Claude=$env:SPIDER2_DBT_CLAUDE_API_BASE Codex=$env:SPIDER2_DBT_CODEX_API_BASE"
