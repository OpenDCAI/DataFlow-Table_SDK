param(
    [switch]$ResetApiKey,
    [string]$SpiderRoot = "D:\projects\Dataflow-Table\Spider2",
    [string]$BigQueryCredential = "C:\Users\Zhu_yehang\Downloads\dataflow-table-a8d70d59b06e.json"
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

foreach ($path in @($SpiderRoot, $BigQueryCredential)) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Required local Spider resource is missing: $path"
    }
}

Set-UserAndProcessEnvironmentVariable -Name "SPIDER2_ROOT" -Value (Resolve-Path $SpiderRoot).Path
Set-UserAndProcessEnvironmentVariable -Name "SPIDER2_BIGQUERY_CREDENTIAL" -Value (Resolve-Path $BigQueryCredential).Path
Set-UserAndProcessEnvironmentVariable -Name "SPIDER2_API_BASE" -Value "http://123.129.219.111:3000/v1"
Set-UserAndProcessEnvironmentVariable -Name "SPIDER2_CODEX_API_BASE" -Value "http://127.0.0.1:4011/v1"

if ($ResetApiKey -or [string]::IsNullOrWhiteSpace($env:SPIDER2_API_KEY)) {
    $secureKey = Read-Host "Enter the current team Spider API key (input hidden)" -AsSecureString
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
    try {
        $apiKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
        if ([string]::IsNullOrWhiteSpace($apiKey)) {
            throw "SPIDER2_API_KEY cannot be empty."
        }
        Set-UserAndProcessEnvironmentVariable -Name "SPIDER2_API_KEY" -Value $apiKey
    }
    finally {
        if ($pointer -ne [IntPtr]::Zero) {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
        }
        Remove-Variable apiKey -ErrorAction SilentlyContinue
    }
}

Write-Host "Spider 2.0 evaluation variables are saved for this Windows user and ready in this PowerShell session."
Write-Host "After Snowflake access arrives, save its credential JSON outside the repository and set SPIDER2_SNOWFLAKE_CREDENTIAL to that path."
