param(
    [string]$AdkRoot = "D:\projects\Dataflow-Table\BIRD-Interact\BIRD-Interact-ADK"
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

# This local, gitignored ADK configuration supplies only evaluator service
# credentials. It is not read by any evaluated backend and contains no task
# data, ground truth, or benchmark-specific behavior.
$content = @(
    "DATASET=lite",
    "PG_HOST=127.0.0.1",
    "PG_PORT=5432",
    "PG_USER=root",
    "PG_PASSWORD=123123",
    "LITELLM_API_BASE=$apiBase",
    "LITELLM_API_KEY=$apiKey",
    "SYSTEM_AGENT_MODEL=anthropic/$model",
    "USER_SIM_MODEL=anthropic/$model",
    "PROMPT_VERSION=v2",
    "PATIENCE=3"
) -join "`n"

[IO.File]::WriteAllText($envFile, $content + "`n", [Text.UTF8Encoding]::new($false))
Write-Host "Configured the local official BIRD user simulator through the team gateway: $envFile"
