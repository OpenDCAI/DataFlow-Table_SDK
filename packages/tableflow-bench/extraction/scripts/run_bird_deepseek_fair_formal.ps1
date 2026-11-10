param(
    [int]$StartAt = 1,
    [int]$EndAt = 300,
    [int]$BatchSize = 15,
    [ValidateSet("our", "claude-code", "codex")]
    [string[]]$Backends = @("our", "claude-code", "codex"),
    [int]$SystemAgentPort = 6000,
    [int]$UserSimulatorPort = 6001,
    [int]$DbEnvironmentPort = 6002,
    [string]$BirdAdkRoot = "D:\projects\Dataflow-Table\BIRD-Interact\BIRD-Interact-ADK",
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_deepseek_v4_flash_fair_r1_20260914",
    [string]$RunLabel = "bird_zcloud_deepseek_v4_flash_fair_r1_20260914",
    [ValidateSet("action-json", "native-mcp")]
    [string]$CliAgentMode = "action-json",
    [ValidateRange(0, 600)]
    [int]$TaskTimeoutSeconds = 180,
    [ValidateRange(30, 600)]
    [int]$NativeMcpTimeoutSeconds = 150,
    [switch]$EnableEfficientActionGuidance,
    [ValidateRange(1, 40)]
    [int]$EfficientActionTarget = 8,
    [ValidateRange(1, 40)]
    [int]$MaxActions = 40,
    [switch]$SkipPreflight,
    [switch]$SkipIfAnyValidRecord,
    # Keep the proven DeepSeek runner reusable for the other benchmark models
    # without changing the task protocol or result schema.
    [string]$Model = "deepseek-v4-flash",
    [string]$ServiceModel = "openai/deepseek-v4-flash",
    [ValidateSet("json_object", "prompt")]
    [string]$OurStructuredOutputMode = "prompt",
    [ValidateRange(1, 600)]
    [int]$HeadlessTimeoutSeconds = 90,
    [ValidateRange(1, 600)]
    [int]$OurTimeoutSeconds = 90
)

$ErrorActionPreference = "Stop"

foreach ($name in @("BIRD_API_BASE", "BIRD_API_KEY")) {
    # Persisted user settings are authoritative after a provider-group switch.
    $saved = [Environment]::GetEnvironmentVariable($name, "User")
    if ($saved) { Set-Item -Path "Env:$name" -Value $saved }
}
if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) {
    throw "The saved BIRD gateway configuration is missing. Run initialize_bird_eval_environment.ps1 first."
}

# Codex honors the Windows system proxy even for loopback URLs unless these
# variables are explicit. The protocol bridges are local-only listeners and
# must never be sent through the desktop proxy.
foreach ($name in @("NO_PROXY", "no_proxy")) {
    Set-Item -Path "Env:$name" -Value "127.0.0.1,localhost,::1"
}

# The Claude r2 queue inherited the active desktop proxy before launching its
# workers. Keep that network path when this lower-level runner is resumed
# directly, while preserving the loopback exclusion above for local bridges.
$proxySettings = Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings" -ErrorAction SilentlyContinue
if ($null -ne $proxySettings -and $proxySettings.ProxyEnable -eq 1 -and -not [string]::IsNullOrWhiteSpace($proxySettings.ProxyServer)) {
    $proxy = $proxySettings.ProxyServer.Trim()
    if ($proxy -notmatch "^https?://") {
        $proxy = "http://$proxy"
    }
    foreach ($name in @("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")) {
        Set-Item -Path "Env:$name" -Value $proxy
    }
}

$env:BIRD_MODEL = $Model
$env:BIRD_CODEX_API_BASE = "http://127.0.0.1:4011/v1"
$env:BIRD_CODEX_DEEPSEEK_API_BASE = "http://127.0.0.1:4019/v1"
$env:BIRD_CLAUDE_API_BASE = "http://127.0.0.1:4013/v1"
if ($CliAgentMode -eq "native-mcp") {
    # Native CLI sessions retain their BIRD tool conversation for a complete
    # phase. Do not apply the action-json transport cap or disable model
    # reasoning; the runner's shared task deadline remains the safety bound.
    Remove-Item Env:BIRD_CLI_ACTION_MAX_TOKENS -ErrorAction SilentlyContinue
    Remove-Item Env:BIRD_DISABLE_REASONING_MODELS -ErrorAction SilentlyContinue
    Remove-Item Env:BIRD_DISABLE_MODEL_REASONING -ErrorAction SilentlyContinue
    # Keep all three backends within the same task-level deadline. The child
    # timeout is intentionally lower so a stuck CLI is reaped before the
    # runner records the task as a terminal agent_timeout.
    $env:BIRD_NATIVE_MCP_TIMEOUT_SECONDS = "$NativeMcpTimeoutSeconds"
    $env:BIRD_OUR_TIMEOUT_SECONDS = "$TaskTimeoutSeconds"
}
else {
    # Every backend receives the same 90-second single-decision allowance; the
    # runner also applies the shared 480-second end-to-end task ceiling below.
    $env:BIRD_HEADLESS_TIMEOUT_SECONDS = "$HeadlessTimeoutSeconds"
    # Match the prior GPT action budget: BIRD still exposes the full action and
    # repair surface, but a JSON next-action cannot consume an unbounded hidden
    # reasoning completion on this provider route.
    $env:BIRD_CLI_ACTION_MAX_TOKENS = "4000"
    if ($Model -eq "deepseek-v4-flash") {
        $env:BIRD_DISABLE_REASONING_MODELS = $Model
    }
    else {
        Remove-Item Env:BIRD_DISABLE_REASONING_MODELS -ErrorAction SilentlyContinue
    }
    $env:BIRD_OUR_TIMEOUT_SECONDS = "$OurTimeoutSeconds"
    # Codex keeps unrelated workstation tools enabled by default even when
    # its task context is an empty temporary directory. BIRD actions remain
    # fully available in the prompt; this only removes tools that cannot
    # reach the isolated evaluator services.
    $env:BIRD_CODEX_MINIMAL_TOOLS = "1"
    $env:BIRD_CODEX_ACTION_OUTPUT_SCHEMA = "1"
    $env:BIRD_CLAUDE_BARE_MODE = "1"
    # The Windows Claude Code .cmd shim splits JSON passed to --json-schema
    # before Claude receives it. The action prompt remains explicitly typed,
    # so disable only that broken CLI-side validator rather than rejecting a
    # real BIRD action or changing the available BIRD tools.
    $env:BIRD_CLAUDE_ACTION_OUTPUT_SCHEMA = "0"
    # The action-json adapter owns BIRD action dispatch. Route Codex to the
    # text-only Responses bridge so it returns one JSON action instead of
    # entering the native MCP loop reserved for port 4019.
    $env:BIRD_CODEX_DEEPSEEK_API_BASE = "http://127.0.0.1:4018/v1"
    if ($EnableEfficientActionGuidance) {
        # This is a prompt-level preference, not a harness action cap. It is
        # recorded in every external-agent result for auditability.
        $env:BIRD_HEADLESS_EFFICIENCY_GUIDANCE = "1"
        $env:BIRD_HEADLESS_ACTION_TARGET = "$EfficientActionTarget"
        $env:BIRD_ACTION_HARNESS_LIMIT = "$MaxActions"
    }
    else {
        Remove-Item Env:BIRD_HEADLESS_EFFICIENCY_GUIDANCE -ErrorAction SilentlyContinue
        Remove-Item Env:BIRD_HEADLESS_ACTION_TARGET -ErrorAction SilentlyContinue
        Remove-Item Env:BIRD_ACTION_HARNESS_LIMIT -ErrorAction SilentlyContinue
    }
}
# DeepSeek-v4-flash may put substantial reasoning before a short structured
# answer. These budgets apply only to the optional BIRD interactive adapter;
# they leave the product one-shot pipeline unchanged.
$env:BIRD_OUR_QUERY_SPEC_MAX_TOKENS = "2000"
$env:BIRD_OUR_REPAIR_PLAN_MAX_TOKENS = "1600"
$env:BIRD_OUR_ACTION_MAX_TOKENS = "4000"

if ($BatchSize -lt 1) { throw "BatchSize must be positive." }

function Test-BirdServiceHealth {
    foreach ($port in $SystemAgentPort, $UserSimulatorPort, $DbEnvironmentPort) {
        try {
            $response = Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/health" -TimeoutSec 5
            if ($response.StatusCode -ne 200) {
                return $false
            }
            if ($port -eq $SystemAgentPort) {
                $serviceModel = (($response.Content | ConvertFrom-Json).model | ForEach-Object { $_ })
                if ($serviceModel -ne $ServiceModel) { return $false }
            }
        }
        catch { return $false }
    }
    return $true
}

function Convert-ToWslPath([string]$WindowsPath) {
    $resolved = (Resolve-Path -LiteralPath $WindowsPath).Path
    if ($resolved -notmatch "^([A-Za-z]):\\(.*)$") {
        throw "Cannot convert to a WSL path: $resolved"
    }
    return "/mnt/$($matches[1].ToLower())/$($matches[2] -replace '\\', '/')"
}

function Ensure-BirdServices {
    if (Test-BirdServiceHealth) { return }
    if (-not (Test-Path -LiteralPath $BirdAdkRoot)) {
        throw "BIRD-Interact-ADK is missing: $BirdAdkRoot"
    }
    Push-Location $BirdAdkRoot
    try {
        & docker compose up -d postgresql
        if ($LASTEXITCODE -ne 0) { throw "Could not start the official BIRD PostgreSQL service." }
    }
    finally { Pop-Location }

    $wslRoot = Convert-ToWslPath $BirdAdkRoot
    $wslStart = Convert-ToWslPath (Join-Path $PSScriptRoot "start_bird_adk_services_wsl.sh")
    $command = "export BIRD_ADK_ROOT='$wslRoot'; export BIRD_ADK_PYTHON='`$HOME/.venvs/bird-interact-adk/bin/python'; export BIRD_SERVICE_MODEL='$ServiceModel'; export BIRD_REPLACE_SERVICES=1; export BIRD_SYSTEM_AGENT_PORT='$SystemAgentPort'; export BIRD_USER_SIM_PORT='$UserSimulatorPort'; export BIRD_DB_ENV_PORT='$DbEnvironmentPort'; export BIRD_ADK_LOG_DIR='/tmp/bird-interact-adk-$SystemAgentPort'; bash '$wslStart'"
    & wsl -d Ubuntu-24.04 -- bash -lc $command
    if ($LASTEXITCODE -ne 0 -or -not (Test-BirdServiceHealth)) {
        throw "Official BIRD services could not be restored."
    }
}

function Ensure-BirdServiceForwarder([string]$RequiredModel, [int]$RequestTimeoutSeconds) {
    $port = 4029
    $existing = @(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
    if ($existing.Count -gt 0) {
        try {
            $models = (Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/v1/models" -TimeoutSec 2).Content | ConvertFrom-Json
            if (@($models.data | ForEach-Object { $_.id }) -contains $RequiredModel) {
                return
            }
        }
        catch { }
    }
    foreach ($listener in $existing) {
        $process = Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue
        if ($null -eq $process -or $process.ProcessName -ne "python") {
            throw "Port $port is held by an unexpected process. Refusing to replace it."
        }
        Stop-Process -Id $listener.OwningProcess -Force
    }

    $forwarder = Join-Path $PSScriptRoot "start_bird_openai_forwarder.ps1"
    $logRoot = Join-Path $env:TEMP "dataflow-table-bird-bridges"
    New-Item -ItemType Directory -Force -Path $logRoot | Out-Null
    Start-Process -FilePath "powershell.exe" -WindowStyle Hidden -ArgumentList @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $forwarder,
        "-Port", "$port", "-Models", $RequiredModel,
        "-RequestTimeoutSeconds", "$RequestTimeoutSeconds"
    ) -RedirectStandardOutput (Join-Path $logRoot "forwarder-$port.stdout.log") `
      -RedirectStandardError (Join-Path $logRoot "forwarder-$port.stderr.log") | Out-Null

    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        try {
            $models = (Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/v1/models" -TimeoutSec 2).Content | ConvertFrom-Json
            if (@($models.data | ForEach-Object { $_.id }) -contains $RequiredModel) { return }
        }
        catch { }
        Start-Sleep -Milliseconds 500
    }
    throw "The evaluator-service forwarder did not become ready for $RequiredModel."
}

function Ensure-BirdProtocolBridges {
    $bridgeLauncher = Join-Path $PSScriptRoot "start_bird_protocol_bridges.ps1"
    # This is a PowerShell script, so clear any stale native-process exit code
    # left by the WSL service startup before interpreting its result.
    $global:LASTEXITCODE = $null
    # Reuse healthy shared protocol bridges so a second isolated BIRD worker
    # cannot terminate an in-flight request owned by the first worker.
    & $bridgeLauncher -ActionJsonModels @($Model)
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
        throw "Could not start BIRD protocol bridges."
    }
}

# The agent-side adapter follows the 90-second per-request policy. The
# official BIRD system/user simulator is a separate benchmark component and
# retains its historical 600-second transport allowance.
Ensure-BirdServiceForwarder -RequiredModel $Model -RequestTimeoutSeconds 600
Ensure-BirdServices
Ensure-BirdProtocolBridges

for ($batchStart = $StartAt; $batchStart -le $EndAt; $batchStart += $BatchSize) {
    $batchEnd = [Math]::Min($batchStart + $BatchSize - 1, $EndAt)
    Ensure-BirdServices
    $skipThisPreflight = $SkipPreflight -or $batchStart -gt $StartAt
    # Keep explanatory comments outside the continued native command below.
    # PowerShell treats an in-list comment as the end of that command, which
    # would silently drop the capability flags and result destination.
    # The DeepSeek route accepts OpenAI chat completions but does not reliably
    # honor response_format=json_object. Prompt mode preserves the same action
    # JSON contract without that unsupported transport hint.
    & (Join-Path $PSScriptRoot "run_bird_large_scale_resumable.ps1") `
        -StartAt $batchStart `
        -EndAt $batchEnd `
        -Models @($Model) `
        -Backends $Backends `
        -DbService "http://127.0.0.1:$DbEnvironmentPort" `
        -UserService "http://127.0.0.1:$UserSimulatorPort" `
        -SystemService "http://127.0.0.1:$SystemAgentPort" `
        -Replicates @(1) `
        -MaxInfraRetries 1 `
        -OurStructuredOutputMode $OurStructuredOutputMode `
        -OurTimeoutSeconds $OurTimeoutSeconds `
        -TaskTimeoutSeconds $TaskTimeoutSeconds `
        -MaxActions $MaxActions `
        -CliAgentMode $CliAgentMode `
        -OurJoinEvidenceRepair `
        -OurDirectDebugRepair `
        -OurGroundedQuerySpec `
        -SkipIfAnyValidRecord:$SkipIfAnyValidRecord `
        -SkipPreflight:$skipThisPreflight `
        -ResultDirectory $ResultDirectory `
        -RunLabel $RunLabel
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
        throw "BIRD batch $batchStart-$batchEnd failed with exit code $LASTEXITCODE."
    }
}
