param(
    [string]$LiteLLMExecutable = "litellm",
    [int]$Port = 4011
)

$ErrorActionPreference = "Stop"

if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY -or -not $env:BIRD_MODEL) {
    throw "Set BIRD_API_BASE, BIRD_API_KEY, and BIRD_MODEL before starting the proxy."
}

$upstreamBase = $env:BIRD_API_BASE.TrimEnd("/")
if ($upstreamBase.ToLower().EndsWith("/v1")) {
    $upstreamBase = $upstreamBase.Substring(0, $upstreamBase.Length - 3)
}

$env:ANTHROPIC_API_KEY = $env:BIRD_API_KEY

Write-Host "Starting localhost-only Codex protocol bridge on 127.0.0.1:$Port"
Write-Host "Upstream host: $(([Uri]$upstreamBase).Authority)"

& $LiteLLMExecutable `
    --model "anthropic/$env:BIRD_MODEL" `
    --alias $env:BIRD_MODEL `
    --api_base $upstreamBase `
    --host 127.0.0.1 `
    --port $Port `
    --drop_params `
    --telemetry False
