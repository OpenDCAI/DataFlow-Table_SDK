param(
    [switch]$ResetApiKey,
    [string]$ApiBase = "https://api.zcloudapi.com/v1"
)

$ErrorActionPreference = "Stop"

function Set-UserAndProcessEnvironmentVariable {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Value
    )

    [Environment]::SetEnvironmentVariable($Name, $Value, "User")
    Set-Item -Path "Env:$Name" -Value $Value
}

Set-UserAndProcessEnvironmentVariable -Name "BIRD_MODEL" -Value "claude-sonnet-5"
Set-UserAndProcessEnvironmentVariable -Name "BIRD_API_BASE" -Value $ApiBase.TrimEnd("/")
Set-UserAndProcessEnvironmentVariable -Name "BIRD_CODEX_API_BASE" -Value "http://127.0.0.1:4011/v1"
Set-UserAndProcessEnvironmentVariable -Name "BIRD_CLAUDE_API_BASE" -Value "http://127.0.0.1:4013/v1"
Set-UserAndProcessEnvironmentVariable -Name "BIRD_CODEX_DEEPSEEK_API_BASE" -Value "http://127.0.0.1:4019/v1"
# This provider capability applies only to the interactive action protocol.
# Keeping it model-scoped preserves the normal Sonnet and GPT request paths.
Set-UserAndProcessEnvironmentVariable -Name "BIRD_DISABLE_REASONING_MODELS" -Value "deepseek-v4-flash"

if ($ResetApiKey -or [string]::IsNullOrWhiteSpace($env:BIRD_API_KEY)) {
    $secureKey = Read-Host "Enter the current team BIRD API key (input hidden)" -AsSecureString
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
    try {
        $apiKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
        if ([string]::IsNullOrWhiteSpace($apiKey)) {
            throw "BIRD_API_KEY cannot be empty."
        }
        Set-UserAndProcessEnvironmentVariable -Name "BIRD_API_KEY" -Value $apiKey
    }
    finally {
        if ($pointer -ne [IntPtr]::Zero) {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
        }
        Remove-Variable apiKey -ErrorAction SilentlyContinue
    }
}

Write-Host "BIRD evaluation variables are saved for this Windows user and ready in this PowerShell session."
Write-Host "Restart PowerShell only if you want another already-open terminal to inherit them."
