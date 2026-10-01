param(
    [string]$AdkRoot = "D:\projects\Dataflow-Table\BIRD-Interact\BIRD-Interact-ADK",
    [string]$SimulatorApiBase = "",
    [string]$SimulatorApiKey = ""
)

$ErrorActionPreference = "Stop"

$apiKey = [Environment]::GetEnvironmentVariable("BIRD_API_KEY", "User")
$apiBase = [Environment]::GetEnvironmentVariable("BIRD_API_BASE", "User")
$model = [Environment]::GetEnvironmentVariable("BIRD_MODEL", "User")
if ([string]::IsNullOrWhiteSpace($apiKey) -or [string]::IsNullOrWhiteSpace($apiBase) -or [string]::IsNullOrWhiteSpace($model)) {
    throw "Saved BIRD_API_KEY, BIRD_API_BASE, and BIRD_MODEL user variables are required. Run initialize_bird_eval_environment.ps1 first."
}

$envFile = Join-Path $AdkRoot ".env"
if (-not (Test-Path (Join-Path $AdkRoot "shared\config.py"))) {
    throw "BIRD-Interact-ADK was not found at $AdkRoot."
}

# Evaluated agents use OpenAI-compatible routes and need the `/v1` suffix.
# LiteLLM's Anthropic provider appends `/v1/messages` itself, while its OpenAI
# provider expects the configured base to retain `/v1` for chat completions.
$isAnthropicModel = $model.StartsWith("claude-", [StringComparison]::OrdinalIgnoreCase)
$litellmProvider = if ($isAnthropicModel) { "anthropic" } else { "openai" }
$simulatorApiBase = if ($SimulatorApiBase) { $SimulatorApiBase.TrimEnd("/") } else { $apiBase.TrimEnd("/") }
if ($isAnthropicModel -and $simulatorApiBase.ToLower().EndsWith("/v1")) {
    $simulatorApiBase = $simulatorApiBase.Substring(0, $simulatorApiBase.Length - 3)
}
$simulatorModel = "$litellmProvider/$model"
$configuredSimulatorKey = if ($SimulatorApiKey) { $SimulatorApiKey } else { $apiKey }

# This local, gitignored ADK configuration supplies only evaluator service
# credentials. It is not read by any evaluated backend and contains no task
# data, ground truth, or benchmark-specific behavior.
$content = @(
    "DATASET=lite",
    "PG_HOST=127.0.0.1",
    "PG_PORT=5432",
    "PG_USER=root",
    "PG_PASSWORD=123123",
    "LITELLM_API_BASE=$simulatorApiBase",
    "LITELLM_API_KEY=$configuredSimulatorKey",
    "SYSTEM_AGENT_MODEL=$simulatorModel",
    "USER_SIM_MODEL=$simulatorModel",
    "PROMPT_VERSION=v2",
    "PATIENCE=3"
) -join "`n"

[IO.File]::WriteAllText($envFile, $content + "`n", [Text.UTF8Encoding]::new($false))
Write-Host "Configured the local official BIRD user simulator transport: $envFile"
