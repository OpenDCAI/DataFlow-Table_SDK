param([switch]$AllArchivedTests)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    $python = Join-Path $root '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python)) { throw 'Run setup_extraction_dev.ps1 first.' }
    $testFiles = @(
        'packages\tableflow-bench\extraction\tests\test_extraction_lightweight.py',
        'packages\tableflow-bench\extraction\tests\test_extraction_generalization.py'
        'packages\tableflow-bench\extraction\tests\test_extraction_runtime_audit.py'
        'packages\tableflow-bench\extraction\tests\test_evidence_quality.py'
        'packages\tableflow-bench\extraction\tests\test_extraction_comparison.py'
        'packages\tableflow-bench\extraction\tests\test_planning_precision.py'
        'packages\tableflow-bench\extraction\tests\test_semantic_review.py'
        'packages\tableflow-bench\extraction\tests\test_semantic_planning.py'
        'packages\tableflow-bench\extraction\tests\test_column_alignment.py'
        'packages\tableflow-bench\extraction\tests\test_population_contract.py'
        'packages\tableflow-bench\extraction\tests\test_repair_join_safety.py'
        'packages\tableflow-bench\extraction\tests\test_role_bridge.py'
        'packages\tableflow-bench\extraction\tests\test_semantic_guard.py'
        'packages\tableflow-bench\extraction\tests\test_result_grain.py'
        'packages\tableflow-bench\extraction\tests\test_property_binding.py'
        'packages\tableflow-bench\extraction\tests\test_case_audit.py'
        'packages\tableflow-bench\extraction\tests\test_extraction_review_export.py'
    )
    if ($AllArchivedTests) { $testFiles = @('packages\tableflow-bench\extraction\tests') }
    & $python -m pytest @testFiles -q --disable-warnings
    $code = $LASTEXITCODE
    if ($code -ne 0) { throw "Offline tests failed (exit $code)." }
}
finally {
    Pop-Location
}
