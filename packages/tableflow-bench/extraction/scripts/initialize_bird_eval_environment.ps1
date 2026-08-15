param(
    [switch]$ResetApiKey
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
Set-UserAndProcessEnvironmentVariable -Name "BIRD_API_BASE" -Value "http://123.129.219.111:3000/v1"
Set-UserAndProcessEnvironmentVariable -Name "BIRD_CODEX_API_BASE" -Value "http://127.0.0.1:4011/v1"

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
