param(
    [Parameter(Mandatory = $true)]
    [string]$TaskResult,

    [Parameter(Mandatory = $true)]
    [string]$OutputPath,

    [string]$Python,
    [switch]$Force,
    [switch]$Submit
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot

if ([string]::IsNullOrWhiteSpace($Python)) {
    $Python = $env:EMH_TEST_PYTHON
}
if ([string]::IsNullOrWhiteSpace($Python)) {
    $Python = Join-Path $repoRoot ".venv\Scripts\python.exe"
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "EMH_PYTHON_NOT_FOUND: $Python"
}

$arguments = @(
    (Join-Path $repoRoot "console\emh.py"),
    "produce-receipt",
    "--task-result", ([IO.Path]::GetFullPath($TaskResult)),
    "--output", ([IO.Path]::GetFullPath($OutputPath)),
    "--repo-root", $repoRoot
)
if ($Force) {
    $arguments += "--force"
}
if ($Submit) {
    $arguments += "--submit"
}

& ([IO.Path]::GetFullPath($Python)) @arguments
if ($LASTEXITCODE -ne 0) {
    throw "EMH_RECEIPT_PRODUCER_FAILED: exit=$LASTEXITCODE"
}
