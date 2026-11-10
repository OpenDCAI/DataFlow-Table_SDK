param(
    [int]$StartAt = 1,
    [int]$EndAt = 300,
    [int]$BatchSize = 15,
    [ValidateSet("our", "claude-code", "codex")]
    [string[]]$Backends = @("our", "claude-code", "codex"),
    [string]$BirdAdkRoot = "D:\projects\Dataflow-Table\BIRD-Interact\BIRD-Interact-ADK",
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_gpt_terra_full_interactive_r2_20260905",
    [string]$RunLabel = "bird_zcloud_gpt_terra_full_interactive_r2_20260905",
    [switch]$SkipPreflight
)

$ErrorActionPreference = "Stop"

foreach ($name in @("BIRD_API_BASE", "BIRD_API_KEY")) {
    # A newly opened shell can inherit stale gateway settings from a parent
    # process that predates the provider switch. Persisted user values are the
    # authoritative configuration for this resumable formal run.
    $saved = [Environment]::GetEnvironmentVariable($name, "User")
    if ($saved) {
        Set-Item -Path "Env:$name" -Value $saved
    }
}

if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) {
    throw "The saved BIRD gateway configuration is missing. Run initialize_bird_eval_environment.ps1 first."
}

$env:BIRD_MODEL = "gpt-5.6-terra"
if (-not $env:BIRD_CODEX_API_BASE) {
    $env:BIRD_CODEX_API_BASE = "http://127.0.0.1:4011/v1"
}
if (-not $env:BIRD_CLAUDE_API_BASE) {
    $env:BIRD_CLAUDE_API_BASE = "http://127.0.0.1:4013/v1"
}
$env:BIRD_HEADLESS_TIMEOUT_SECONDS = "600"

if ($BatchSize -lt 1) { throw "BatchSize must be positive." }

function Test-BirdServiceHealth {
    foreach ($port in 6000, 6001, 6002) {
        try {
            if ((Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/health" -TimeoutSec 5).StatusCode -ne 200) {
                return $false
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
    $command = "export BIRD_ADK_ROOT='$wslRoot'; export BIRD_ADK_PYTHON='`$HOME/.venvs/bird-interact-adk/bin/python'; export BIRD_REPLACE_SERVICES=1; bash '$wslStart'"
    & wsl -d Ubuntu-24.04 -- bash -lc $command
    if ($LASTEXITCODE -ne 0 -or -not (Test-BirdServiceHealth)) {
        throw "Official BIRD services could not be restored."
    }
}

for ($batchStart = $StartAt; $batchStart -le $EndAt; $batchStart += $BatchSize) {
    $batchEnd = [Math]::Min($batchStart + $BatchSize - 1, $EndAt)
    Ensure-BirdServices
    $skipThisPreflight = $SkipPreflight -or $batchStart -gt $StartAt
    # ZCloud's GPT route supports OpenAI JSON mode. It is more reliable than
    # prompt-only action serialization for structured BIRD turns.
    & (Join-Path $PSScriptRoot "run_bird_large_scale_resumable.ps1") `
        -StartAt $batchStart `
        -EndAt $batchEnd `
        -Models @("gpt-5.6-terra") `
        -Backends $Backends `
        -Replicates @(1) `
        -MaxInfraRetries 1 `
        -OurStructuredOutputMode json_object `
        -OurTimeoutSeconds 600 `
        -CliAgentMode action-json `
        -OurJoinEvidenceRepair `
        -OurDirectDebugRepair `
        -OurGroundedQuerySpec `
        -SkipPreflight:$skipThisPreflight `
        -ResultDirectory $ResultDirectory `
        -RunLabel $RunLabel
    # A PowerShell child script that completes normally may leave
    # $LASTEXITCODE unset. Treat only an explicit non-zero native exit code as
    # a failed batch, otherwise a fully skipped resume batch stops the queue.
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
        throw "BIRD batch $batchStart-$batchEnd failed with exit code $LASTEXITCODE."
    }
}
