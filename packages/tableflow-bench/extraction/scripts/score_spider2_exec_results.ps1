param(
    [string]$PythonExecutable = "python",
    [Parameter(Mandatory = $true)][string]$ResultCsvDirectory,
    [Parameter(Mandatory = $true)][string]$Backend,
    [Parameter(Mandatory = $true)][string]$Model,
    [Parameter(Mandatory = $true)][string]$RunId,
    [int]$MaxWorkers = 8
)

$ErrorActionPreference = "Stop"
if (-not $env:SPIDER2_ROOT) {
    throw "Set SPIDER2_ROOT before scoring."
}
$suite = Join-Path $env:SPIDER2_ROOT "spider2-lite/evaluation_suite"
$evaluator = Join-Path $suite "evaluate.py"
if (-not (Test-Path -LiteralPath $evaluator)) {
    throw "Official Spider evaluator is missing: $evaluator"
}
$resultDirectory = (Resolve-Path $ResultCsvDirectory).Path
if (-not (Get-ChildItem -LiteralPath $resultDirectory -Filter "*.csv" -File)) {
    throw "No prediction CSV files found in $resultDirectory"
}

Push-Location $suite
try {
    # The official scorer alone reads its local gold directory. The generation
    # and execution layers never receive that path.
    $lines = @(& $PythonExecutable evaluate.py --mode exec_result --result_dir $resultDirectory --max_workers $MaxWorkers 2>&1)
    $lines | ForEach-Object { Write-Host $_ }
    if ($LASTEXITCODE -ne 0) {
        throw "Official Spider exec_result scorer failed with exit code $LASTEXITCODE."
    }
    $finalLine = $lines | Where-Object { $_ -match '^Final score:' } | Select-Object -Last 1
    $realLine = $lines | Where-Object { $_ -match '^Real score:' } | Select-Object -Last 1
    if (-not $finalLine -or -not $realLine) {
        throw "Official Spider scorer completed without its required score summary lines."
    }
    $finalMatch = [regex]::Match($finalLine, 'Final score: ([0-9.]+), Correct examples: (\d+), Total examples: (\d+)')
    $realMatch = [regex]::Match($realLine, 'Real score: ([0-9.]+), Correct examples: (\d+), Total examples: (\d+)')
    if (-not $finalMatch.Success -or -not $realMatch.Success) {
        throw "Could not parse the official Spider score summary."
    }
    $score = [ordered]@{
        backend = $Backend
        model = $Model
        run_id = $RunId
        scorer = "official_spider2_lite_evaluate_py_exec_result"
        result_csv_directory = $resultDirectory
        covered_task_count = [int]$finalMatch.Groups[3].Value
        correct_count = [int]$realMatch.Groups[2].Value
        score_on_covered_tasks = [double]$finalMatch.Groups[1].Value
        score_on_full_547 = [double]$realMatch.Groups[1].Value
    }
    $scorePath = "$resultDirectory-official-score.json"
    $score | ConvertTo-Json | Set-Content -LiteralPath $scorePath -Encoding utf8
    Write-Host "Official score metadata saved: $scorePath"
}
finally {
    Pop-Location
}
