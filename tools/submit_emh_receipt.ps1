param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^project:.+')]
    [string]$ProjectId,

    [string]$GoalId,
    [string]$TaskId,
    [string]$Actor = "CODEX",

    [ValidateSet("CONSTRUCTOR", "READ_ONLY_REVIEWER", "DESIGNER", "ORCHESTRATOR", "OTHER")]
    [string]$ActorRole = "CONSTRUCTOR",

    [ValidatePattern('^[A-Z][A-Z0-9_]{0,63}$')]
    [string]$ReceiptType = "CONSTRUCTION",

    [ValidateSet("PASS", "PARTIAL", "FAILED", "BLOCKED", "NO_CHANGE", "EVIDENCE_GAP")]
    [string]$OutcomeResult = "NO_CHANGE",

    [string]$TemplatePath = (Join-Path $PSScriptRoot "emh_receipt.template.json"),
    [string]$OutputPath = (Join-Path (Get-Location) "emh-receipt.json"),
    [string]$Python,
    [switch]$Force,
    [switch]$Submit
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot

if ([string]::IsNullOrWhiteSpace($GoalId) -and [string]::IsNullOrWhiteSpace($TaskId)) {
    throw "TASK_IDENTITY_REQUIRED: pass -GoalId or -TaskId"
}
if (-not (Test-Path -LiteralPath $TemplatePath -PathType Leaf)) {
    throw "RECEIPT_TEMPLATE_NOT_FOUND: $TemplatePath"
}

$outputFullPath = [IO.Path]::GetFullPath($OutputPath)
if ((Test-Path -LiteralPath $outputFullPath) -and -not $Force) {
    throw "RECEIPT_OUTPUT_EXISTS: pass -Force to replace $outputFullPath"
}
$outputDirectory = Split-Path -Parent $outputFullPath
if (-not (Test-Path -LiteralPath $outputDirectory -PathType Container)) {
    throw "RECEIPT_OUTPUT_DIRECTORY_NOT_FOUND: $outputDirectory"
}

$receipt = Get-Content -LiteralPath $TemplatePath -Raw -Encoding UTF8 | ConvertFrom-Json
$receipt.project_id = $ProjectId
$receipt.goal_id = if ([string]::IsNullOrWhiteSpace($GoalId)) { $null } else { $GoalId }
$receipt.task_id = if ([string]::IsNullOrWhiteSpace($TaskId)) { $null } else { $TaskId }
$receipt.actor = $Actor
$receipt.actor_role = $ActorRole
$receipt.receipt_type = $ReceiptType
$receipt.outcome.result = $OutcomeResult

$gitEvidenceGap = $false
if ($ActorRole -eq "READ_ONLY_REVIEWER") {
    $receipt.git.before = $null
    $receipt.git.after = $null
    $receipt.evidence = @($receipt.evidence) + @([pscustomobject][ordered]@{
        source_type = "GIT"
        result = "NOT_APPLICABLE_FOR_READ_ONLY_REVIEWER"
    })
} else {
    $gitHead = $null
    $gitStatus = @()
    $gitFailure = $null
    try {
        $headOutput = @(& git -C $repoRoot rev-parse HEAD 2>&1)
        $headExit = $LASTEXITCODE
        if ($headExit -ne 0) {
            throw "git rev-parse HEAD exit=$headExit"
        }
        $gitHead = [string]$headOutput[0]

        $statusOutput = @(& git -C $repoRoot status --porcelain 2>&1)
        $statusExit = $LASTEXITCODE
        if ($statusExit -ne 0) {
            throw "git status --porcelain exit=$statusExit"
        }
        $gitStatus = @($statusOutput | ForEach-Object { [string]$_ })
    } catch {
        $gitEvidenceGap = $true
        $gitFailure = $_.Exception.Message
    }

    if ($gitEvidenceGap) {
        $receipt.git.before = $null
        $receipt.git.after = $null
        $receipt.outcome.result = "EVIDENCE_GAP"
        $receipt.friction = @($receipt.friction) + @([pscustomobject][ordered]@{
            area = "git_machine_fact"
            status = "EVIDENCE_GAP"
            reason = $gitFailure
        })
        $receipt.evidence = @($receipt.evidence) + @([pscustomobject][ordered]@{
            source_type = "MACHINE_PROBE"
            commands = @("git rev-parse HEAD", "git status --porcelain")
            result = "EVIDENCE_GAP"
        })
    } else {
        $receipt.git.before = $null
        $receipt.git.after = [pscustomobject][ordered]@{
            head = $gitHead.Trim()
            status_porcelain = $gitStatus
        }
        $receipt.evidence = @($receipt.evidence) + @([pscustomobject][ordered]@{
            source_type = "MACHINE_PROBE"
            commands = @("git rev-parse HEAD", "git status --porcelain")
            result = "CAPTURED"
        })
    }
}

$json = $receipt | ConvertTo-Json -Depth 20
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText($outputFullPath, $json + [Environment]::NewLine, $utf8NoBom)

Write-Output ([pscustomobject][ordered]@{
    status = "RECEIPT_GENERATED"
    path = $outputFullPath
    git_evidence = if ($ActorRole -eq "READ_ONLY_REVIEWER") {
        "NOT_APPLICABLE"
    } elseif ($gitEvidenceGap) {
        "EVIDENCE_GAP"
    } else {
        "CAPTURED"
    }
    submitted = $false
} | ConvertTo-Json -Compress)

if ($Submit) {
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
        throw "EMH_PYTHON_REQUIRED: pass -Python or set EMH_TEST_PYTHON"
    }
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        throw "EMH_PYTHON_NOT_FOUND: $Python"
    }
    $pythonPath = (Resolve-Path -LiteralPath $Python).Path
    $emhCli = Join-Path $repoRoot "console\emh.py"
    & $pythonPath $emhCli submit-receipt --file $outputFullPath
    if ($LASTEXITCODE -ne 0) {
        throw "EMH_RECEIPT_SUBMIT_FAILED: exit=$LASTEXITCODE"
    }
}
