param(
    [switch]$ResetApiKey,
    [string]$Spider2DbtRoot = "D:\projects\Dataflow-Table\Spider2\spider2-dbt",
    [string]$DbtExecutable = "D:\projects\Dataflow-Table\Spider2\.venv-dbt\Scripts\dbt.exe"
)

$ErrorActionPreference = "Stop"

function Set-UserAndProcessEnvironmentVariable {
    param([string]$Name, [string]$Value)
    [Environment]::SetEnvironmentVariable($Name, $Value, "User")
    Set-Item -Path "Env:$Name" -Value $Value
}

foreach ($path in @($Spider2DbtRoot, $DbtExecutable)) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Required Spider2-DBT resource is missing: $path"
    }
}

Set-UserAndProcessEnvironmentVariable -Name "SPIDER2_DBT_ROOT" -Value (Resolve-Path $Spider2DbtRoot).Path
Set-UserAndProcessEnvironmentVariable -Name "SPIDER2_DBT_EXECUTABLE" -Value (Resolve-Path $DbtExecutable).Path
if (-not $env:SPIDER2_DBT_API_BASE -and $env:BIRD_API_BASE) {
    Set-UserAndProcessEnvironmentVariable -Name "SPIDER2_DBT_API_BASE" -Value $env:BIRD_API_BASE
}
if ($ResetApiKey -or [string]::IsNullOrWhiteSpace($env:SPIDER2_DBT_API_KEY)) {
    $secureKey = Read-Host "Enter the current team API key for Spider2-DBT (input hidden)" -AsSecureString
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
    try {
        $apiKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
        if ([string]::IsNullOrWhiteSpace($apiKey)) { throw "API key cannot be empty." }
        Set-UserAndProcessEnvironmentVariable -Name "SPIDER2_DBT_API_KEY" -Value $apiKey
    }
    finally {
        if ($pointer -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
        Remove-Variable apiKey -ErrorAction SilentlyContinue
    }
}

Write-Host "Spider2-DBT environment is saved for this Windows user and ready in this PowerShell session."
