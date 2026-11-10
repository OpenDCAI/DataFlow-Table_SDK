param(
    [string]$LiteLLMExecutable = "litellm",
    [int]$Port = 4011,
    [string[]]$Models = @($env:BIRD_MODEL)
)

$ErrorActionPreference = "Stop"

if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) {
    throw "Set BIRD_API_BASE and BIRD_API_KEY before starting the proxy."
}
if ($Models.Count -eq 0 -or $Models | Where-Object { [string]::IsNullOrWhiteSpace($_) }) {
    throw "Provide at least one model with -Models or set BIRD_MODEL."
}

$upstreamBase = $env:BIRD_API_BASE.TrimEnd("/")
if ($upstreamBase.ToLower().EndsWith("/v1")) {
    $upstreamBase = $upstreamBase.Substring(0, $upstreamBase.Length - 3)
}

$allowedModels = @("claude-sonnet-5", "gpt-5.6-terra", "deepseek-v4-flash")
$unknown = @($Models | Where-Object { $_ -notin $allowedModels })
if ($unknown.Count -gt 0) {
    throw "Unsupported gateway model(s): $($unknown -join ', ')."
}

$env:ANTHROPIC_API_KEY = $env:BIRD_API_KEY
$env:OPENAI_API_KEY = $env:BIRD_API_KEY
$openAiBase = $env:BIRD_API_BASE.TrimEnd("/")
$configPath = Join-Path $env:TEMP "tableflow-codex-proxy-$Port.yaml"
$entries = foreach ($model in $Models | Select-Object -Unique) {
    if ($model -like "claude-*") {
        @"
  - model_name: $model
    litellm_params:
      model: anthropic/$model
      api_base: $upstreamBase
      api_key: os.environ/ANTHROPIC_API_KEY
"@
    }
    else {
        @"
  - model_name: $model
    litellm_params:
      model: openai/$model
      api_base: $openAiBase
      api_key: os.environ/OPENAI_API_KEY
"@
    }
}
# LiteLLM reads the first YAML key literally.  A PowerShell UTF-8 BOM turns
# it into ``\ufeffmodel_list`` and silently leaves the proxy with no models.
$yamlLines = [System.Collections.Generic.List[string]]::new()
$yamlLines.Add("model_list:")
foreach ($entry in $entries) {
    $yamlLines.Add([string]$entry)
}
$yaml = ($yamlLines -join [Environment]::NewLine) + [Environment]::NewLine
# Windows PowerShell 5.1 does not support the utf8NoBOM encoding label. Use the
# .NET encoder explicitly so the YAML key never receives a BOM on either shell.
[System.IO.File]::WriteAllText(
    $configPath,
    $yaml,
    [System.Text.UTF8Encoding]::new($false)
)

Write-Host "Starting localhost-only Codex protocol bridge on 127.0.0.1:$Port"
Write-Host "Upstream host: $(([Uri]$upstreamBase).Authority)"
Write-Host "Models: $($Models -join ', ')"

& $LiteLLMExecutable `
    --config $configPath `
    --host 127.0.0.1 `
    --port $Port `
    --drop_params `
    --telemetry False
