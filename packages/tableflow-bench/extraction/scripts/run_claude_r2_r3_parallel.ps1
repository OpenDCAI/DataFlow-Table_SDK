param(
    [ValidateSet("all", "bird", "spider")]
    [string]$Role = "all",
    [ValidateRange(2, 16)]
    [int]$SpiderWorkerCount = 8,
    [ValidateRange(1, 4)]
    [int]$BirdWorkerCount = 4,
    [string]$QueueDirectory = "packages/tableflow-bench/extraction/results/claude_completion_r2_r3_20261001"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultsRoot = Join-Path $projectRoot "packages/tableflow-bench/extraction/results"
$queueRoot = if ([IO.Path]::IsPathRooted($QueueDirectory)) { $QueueDirectory } else { Join-Path $projectRoot $QueueDirectory }
New-Item -ItemType Directory -Force -Path $queueRoot | Out-Null

$model = "claude-sonnet-5"
# The official BIRD service uses LiteLLM. The OpenAI provider prefix preserves
# ZCloud's chat-completions wire protocol while retaining the same model ID.
$serviceModel = "openai/claude-sonnet-5"

function Import-UserEnvironment([string[]]$Names) {
    foreach ($name in $Names) {
        $value = [Environment]::GetEnvironmentVariable($name, "User")
        if ([string]::IsNullOrWhiteSpace($value)) {
            throw "Missing persisted environment variable: $name"
        }
        Set-Item -Path "Env:$name" -Value $value
    }
}

function Import-SystemProxyEnvironment {
    $settings = Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings" -ErrorAction SilentlyContinue
    if ($null -eq $settings -or $settings.ProxyEnable -ne 1 -or [string]::IsNullOrWhiteSpace($settings.ProxyServer)) {
        return
    }

    # CLI/Python workers do not reliably inherit WinINET's proxy setting. Pass
    # the active system proxy explicitly so every backend reaches the gateway.
    $proxy = $settings.ProxyServer.Trim()
    if ($proxy -notmatch "^https?://") {
        $proxy = "http://$proxy"
    }
    foreach ($name in @("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")) {
        Set-Item -Path "Env:$name" -Value $proxy
    }
    foreach ($name in @("NO_PROXY", "no_proxy")) {
        Set-Item -Path "Env:$name" -Value "127.0.0.1,localhost,::1"
    }
}

function Save-State([string]$RoleName, [string]$Stage, [string]$Status, [string]$Detail) {
    $statePath = Join-Path $queueRoot "$RoleName`_state.json"
    [ordered]@{
        updated_at = (Get-Date).ToString("o")
        model = $model
        role = $RoleName
        stage = $Stage
        status = $Status
        detail = $Detail
        spider_worker_count = $SpiderWorkerCount
        bird_worker_count = $BirdWorkerCount
        spider_model_step_limit = 20
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statePath -Encoding utf8
}

function Test-GatewayStop([string]$Message) {
    return $Message -match "(?i)invalid token|quota|insufficient|balance|credit|authentication"
}

function Invoke-SpiderStage([string]$Label, [string]$Directory) {
    $resultDirectory = Join-Path $resultsRoot $Directory
    Save-State "spider" $Label "starting" "Launching $SpiderWorkerCount isolated workers with a shared 20-request model budget."

    # Our uses the OpenAI-compatible forwarder; the two CLI agents use their
    # protocol bridges. Each route receives the same selected model.
    & (Join-Path $PSScriptRoot "start_spider2_dbt_openai_forwarder.ps1") `
        -Models @($model) -ReplaceExisting `
        -UsageLedgerPath (Join-Path $resultDirectory "usage-ledger/our-forwarder.jsonl")
    & (Join-Path $PSScriptRoot "start_spider2_dbt_protocol_bridges.ps1") -Models @($model) -ReplaceExisting
    $env:SPIDER2_DBT_OUR_API_BASE = "http://127.0.0.1:4035/v1"
    $env:SPIDER2_DBT_CLAUDE_API_BASE = "http://127.0.0.1:4033/v1"
    $env:SPIDER2_DBT_CODEX_API_BASE = "http://127.0.0.1:4034/v1"

    & (Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1") `
        -WorkerCount $SpiderWorkerCount -MaxActiveAgentTasks $SpiderWorkerCount `
        -Models @($model) -Backends @("our", "claude-code", "codex") `
        -MaxTurns 20 -OurMaxTurns 20 -OurMaxOutputTokens 1600 -OurDisableProviderJsonMode `
        -MaxInfraRetries 1 -StopOnProviderCapacityFailure -ConsecutiveInfraFailureLimit 3 `
        -RequestTimeoutSeconds 600 -TransportRetries 0 -TaskTimeoutSeconds 1800 `
        -ResultDirectory $resultDirectory -RunLabel $Directory
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
        throw "$Label Spider worker batch exited with code $LASTEXITCODE."
    }
    Save-State "spider" $Label "complete" "All terminal task records were merged."
}

function Invoke-BirdStage([string]$Label, [string]$Directory) {
    Save-State "bird" $Label "starting" "Launching $BirdWorkerCount isolated official BIRD service workers."
    # Sonnet has substantially longer tool-turn latency than DeepSeek. The
    # previous 90-second values were copied from the DeepSeek queue and
    # truncated CLI agents before they could submit. Keep one uniform
    # 300-second agent budget for all three evaluated backends.
    & (Join-Path $PSScriptRoot "run_bird_deepseek_parallel_resumable.ps1") `
        -StartAt 1 -EndAt 300 -WorkerCount $BirdWorkerCount -BatchSize 15 `
        -TaskTimeoutSeconds 0 -NativeMcpTimeoutSeconds 300 -CliAgentMode action-json `
        -Model $model -ServiceModel $serviceModel -OurStructuredOutputMode prompt `
        -HeadlessTimeoutSeconds 300 -OurTimeoutSeconds 300 `
        -ResultDirectory (Join-Path "packages/tableflow-bench/extraction/results" $Directory) `
        -RunLabel $Directory -SkipWorkerHistorySeed -SkipIfAnyValidRecord
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
        throw "$Label BIRD worker batch exited with code $LASTEXITCODE."
    }
    Save-State "bird" $Label "complete" "All terminal task records were merged."
}

function Invoke-SpiderQueue {
    Import-UserEnvironment @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")
    try {
        Invoke-SpiderStage "spider-r2" "spider2_dbt_claude_sonnet_formal_r2_harness20_20261001_v2"
        Invoke-SpiderStage "spider-r3" "spider2_dbt_claude_sonnet_formal_r3_harness20_20261001_v2"
        Save-State "spider" "complete" "complete" "Claude Spider r2 and r3 completed."
    }
    catch {
        Save-State "spider" "failed" "failed" $_.Exception.Message
        throw
    }
}

function Invoke-BirdQueue {
    Import-UserEnvironment @("BIRD_API_BASE", "BIRD_API_KEY")
    try {
        Invoke-BirdStage "bird-r2" "bird_zcloud_claude_sonnet_fair_r2_h300_20261001"
        Invoke-BirdStage "bird-r3" "bird_zcloud_claude_sonnet_fair_r3_h300_20261001"
        Save-State "bird" "complete" "complete" "Claude BIRD r2 and r3 completed."
    }
    catch {
        Save-State "bird" "failed" "failed" $_.Exception.Message
        throw
    }
}

if ($Role -eq "all") {
    Import-SystemProxyEnvironment
    $common = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"", "-SpiderWorkerCount", $SpiderWorkerCount, "-BirdWorkerCount", $BirdWorkerCount, "-QueueDirectory", "`"$queueRoot`"")
    $spider = Start-Process -FilePath "powershell.exe" -ArgumentList ($common + @("-Role", "spider")) -PassThru -WindowStyle Hidden
    $bird = Start-Process -FilePath "powershell.exe" -ArgumentList ($common + @("-Role", "bird")) -PassThru -WindowStyle Hidden
    [ordered]@{ updated_at = (Get-Date).ToString("o"); model = $model; spider_process_id = $spider.Id; bird_process_id = $bird.Id; spider_workers = $SpiderWorkerCount; bird_workers = $BirdWorkerCount } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $queueRoot "controller_state.json") -Encoding utf8
    Write-Host "Claude r2/r3 queues started: Spider PID $($spider.Id), BIRD PID $($bird.Id)."
}
elseif ($Role -eq "spider") {
    Import-SystemProxyEnvironment
    Invoke-SpiderQueue
}
else {
    Import-SystemProxyEnvironment
    Invoke-BirdQueue
}
