param(
    [switch]$ReplaceExisting,
    # The action-json Codex bridge must advertise the model under evaluation.
    # Keeping this explicit prevents a stale DeepSeek-only bridge from silently
    # receiving a Claude or GPT evaluation request.
    [string[]]$ActionJsonModels = @("deepseek-v4-flash")
)

$ErrorActionPreference = "Stop"

function Set-ProcessEnvironmentFromUser {
    param([Parameter(Mandatory = $true)][string]$Name)

    # A bridge can be restarted from a shell that still carries an old gateway
    # key. The persisted user value is authoritative for a resumable run.
    $value = [Environment]::GetEnvironmentVariable($Name, "User")
    if ($value) {
        Set-Item -Path "Env:$Name" -Value $value
    }
}

function Stop-LocalPythonListener {
    param([Parameter(Mandatory = $true)][int]$Port)

    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
    foreach ($listener in $listeners) {
        $process = Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue
        if ($null -eq $process -or $process.ProcessName -ne "python") {
            throw "Port $Port is held by an unexpected process. Refusing to stop it."
        }
        Stop-Process -Id $listener.OwningProcess -Force
    }
}

function Start-Bridge {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][string]$ScriptPath,
        [Parameter(Mandatory = $true)][string[]]$Models,
        [switch]$DisableBirdFunctionInjection,
        [switch]$RestoreBirdMcpCalls
    )

    $existing = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
    if ($existing.Count -gt 0) {
        if (-not $ReplaceExisting) {
            return
        }
        Stop-LocalPythonListener -Port $Port
        Start-Sleep -Milliseconds 500
    }

    $logRoot = Join-Path $env:TEMP "dataflow-table-bird-bridges"
    New-Item -ItemType Directory -Force -Path $logRoot | Out-Null
    $stdout = Join-Path $logRoot "bridge-$Port.stdout.log"
    $stderr = Join-Path $logRoot "bridge-$Port.stderr.log"
    $escapedScript = $ScriptPath.Replace("'", "''")
    $quotedModels = ($Models | ForEach-Object { "'$($_.Replace("'", "''"))'" }) -join ", "
    # -File does not reliably bind more than one value to a string[] parameter
    # under Windows PowerShell. Invoke through -Command so each model remains
    # an explicit array element for the child script.
    $disableInjectionArgument = if ($DisableBirdFunctionInjection) { " -DisableBirdFunctionInjection" } else { "" }
    $restoreMcpArgument = if ($RestoreBirdMcpCalls) { " -RestoreBirdMcpCalls" } else { "" }
    $command = "& '$escapedScript' -Port $Port -Models @($quotedModels)$disableInjectionArgument$restoreMcpArgument"
    $arguments = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $command)
    Start-Process -FilePath "powershell.exe" -ArgumentList $arguments -WindowStyle Hidden `
        -RedirectStandardOutput $stdout -RedirectStandardError $stderr | Out-Null
}

function Assert-BridgeModels {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][string[]]$ExpectedModels
    )

    for ($attempt = 0; $attempt -lt 120; $attempt++) {
        try {
            $response = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$Port/v1/models" -TimeoutSec 2
            $models = @(($response.Content | ConvertFrom-Json).data | ForEach-Object { $_.id })
            $missing = @($ExpectedModels | Where-Object { $_ -notin $models })
            if ($missing.Count -eq 0) {
                Write-Host "Bridge $Port ready: $($models -join ', ')"
                return
            }
        }
        catch {
            # Startup can take tens of seconds while LiteLLM imports providers.
        }
        Start-Sleep -Milliseconds 500
    }
    throw "Bridge $Port did not advertise the required model(s): $($ExpectedModels -join ', '). Check $env:TEMP\\dataflow-table-bird-bridges."
}

foreach ($name in @("BIRD_API_BASE", "BIRD_API_KEY")) {
    Set-ProcessEnvironmentFromUser -Name $name
}
if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) {
    throw "Run initialize_bird_eval_environment.ps1 once to save BIRD_API_BASE and BIRD_API_KEY."
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$codexBridge = Join-Path $projectRoot "packages/tableflow-bench/extraction/scripts/start_codex_responses_bridge.ps1"
$claudeBridge = Join-Path $projectRoot "packages/tableflow-bench/extraction/scripts/start_claude_messages_bridge.ps1"
$deepseekBridge = Join-Path $projectRoot "packages/tableflow-bench/extraction/scripts/start_codex_responses_bridge.ps1"

Start-Bridge -Port 4011 -ScriptPath $codexBridge -Models @("claude-sonnet-5", "gpt-5.6-terra")
Start-Bridge -Port 4013 -ScriptPath $claudeBridge -Models @("claude-sonnet-5", "gpt-5.6-terra", "deepseek-v4-flash")
# Keep native MCP and the text-to-JSON transport separate. The latter must not
# inject function schemas, otherwise Codex can enter a local MCP loop instead
# of returning the one BIRD action requested by the runner.
$actionJsonModels = @($ActionJsonModels | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
if ($actionJsonModels.Count -eq 0) {
    throw "Specify at least one ActionJsonModels value."
}
Start-Bridge -Port 4018 -ScriptPath $deepseekBridge -Models $actionJsonModels -DisableBirdFunctionInjection
Start-Bridge -Port 4019 -ScriptPath $deepseekBridge -Models $actionJsonModels -RestoreBirdMcpCalls

Assert-BridgeModels -Port 4011 -ExpectedModels @("claude-sonnet-5", "gpt-5.6-terra")
Assert-BridgeModels -Port 4013 -ExpectedModels @("gpt-5.6-terra", "deepseek-v4-flash")
Assert-BridgeModels -Port 4018 -ExpectedModels $actionJsonModels
Assert-BridgeModels -Port 4019 -ExpectedModels $actionJsonModels
