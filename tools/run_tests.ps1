param(
    [string]$Python,
    [ValidateSet("targeted", "full")]
    [string]$Suite = "full"
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot

if ([string]::IsNullOrWhiteSpace($Python)) {
    $Python = $env:EMH_TEST_PYTHON
}
if ([string]::IsNullOrWhiteSpace($Python)) {
    $localPython = Join-Path $repoRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $localPython -PathType Leaf) {
        $Python = $localPython
    }
}
if ([string]::IsNullOrWhiteSpace($Python)) {
    Write-Error "EMH_TEST_PYTHON_REQUIRED: pass -Python <python.exe>, set EMH_TEST_PYTHON, or provide .venv\Scripts\python.exe"
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    Write-Error "EMH_TEST_PYTHON_NOT_FOUND: $Python"
}
$pythonPath = (Resolve-Path -LiteralPath $Python).Path

function Invoke-CheckedPython {
    param([string[]]$Arguments)
    & $pythonPath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "EMH_TEST_COMMAND_FAILED: python $($Arguments -join ' ') exit=$LASTEXITCODE"
    }
}

Push-Location -LiteralPath $repoRoot
try {
    $env:PYTHONDONTWRITEBYTECODE = "1"
    Invoke-CheckedPython -Arguments @(
        "-c",
        "import sys, pytest, jsonschema; assert sys.version_info >= (3, 11); print(sys.executable)"
    )
    if ($Suite -eq "targeted") {
        Invoke-CheckedPython -Arguments @(
            "-m", "unittest",
            "tests.ingestion.test_material_intake",
            "tests.ingestion.test_git_file_adapter",
            "tests.ingestion.test_router"
        )
        Invoke-CheckedPython -Arguments @(
            "-m", "pytest", "-p", "no:cacheprovider",
            "tests/console/test_material_mainline.py",
            "tests/runtime/test_readmodel_publish_gate.py",
            "tests/runtime/test_readmodel_windows_rename.py"
        )
    }

    if ($Suite -eq "full") {
        Invoke-CheckedPython -Arguments @(
            "-m", "unittest", "discover", "-s", "tests/ingestion",
            "-p", "test_*.py"
        )
        Invoke-CheckedPython -Arguments @(
            "-m", "unittest", "discover", "-s", "tests/runtime",
            "-p", "test_*.py"
        )
        $pytestFiles = @(
            Get-ChildItem -LiteralPath "tests/console" -Filter "test_*.py" |
                Sort-Object Name | ForEach-Object FullName
        ) + @(
            (Resolve-Path -LiteralPath "tests/ingestion/test_structured_secret_classification.py").Path
        ) + @(
            Get-ChildItem -LiteralPath "tests/mcp" -Filter "test_*.py" |
                Sort-Object Name | ForEach-Object FullName
        ) + @(
            Get-ChildItem -LiteralPath "tests/goal_ledger" -Filter "test_*.py" |
                Sort-Object Name | ForEach-Object FullName
        ) + @(
            Get-ChildItem -LiteralPath "tests/contracts" -Filter "test_*.py" |
                Sort-Object Name | ForEach-Object FullName
        ) + @(
            (Resolve-Path -LiteralPath "tests/runtime/test_readmodel_publish_gate.py").Path
            (Resolve-Path -LiteralPath "tests/runtime/test_readmodel_windows_rename.py").Path
        )
        Invoke-CheckedPython -Arguments (@(
            "-m", "pytest", "-p", "no:cacheprovider"
        ) + $pytestFiles)
        Invoke-CheckedPython -Arguments @("tests/schema/validate_schema_v0_1.py")
        Invoke-CheckedPython -Arguments @("tests/goal0/validate.py")
        Invoke-CheckedPython -Arguments @("tests/goal0/validate_readmodel.py")
        Invoke-CheckedPython -Arguments @("console/emh.py", "--help")
        Invoke-CheckedPython -Arguments @("console/emh.py", "material-batch", "--help")
    }
}
finally {
    Pop-Location
}
