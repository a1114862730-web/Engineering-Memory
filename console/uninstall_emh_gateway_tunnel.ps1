# Remove only MCP Gateway/Tunnel runtime carriers. Canonical memory and the
# Credential Manager entry are intentionally preserved.
$ErrorActionPreference = "Stop"
$ConsoleDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RunDir = Join-Path $ConsoleDir "run"
$ConsoleFull = [IO.Path]::GetFullPath($ConsoleDir).TrimEnd([IO.Path]::DirectorySeparatorChar)
$RunFull = [IO.Path]::GetFullPath($RunDir)
if (-not [StringComparer]::OrdinalIgnoreCase.Equals(
        [IO.Path]::GetDirectoryName($RunFull), $ConsoleFull)) {
    throw "Refusing unexpected runtime path: $RunFull"
}
if (Test-Path -LiteralPath $RunDir) {
    $RunItem = Get-Item -LiteralPath $RunDir -Force
    if (-not $RunItem.PSIsContainer -or
        ($RunItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Refusing unsafe runtime directory: $RunFull"
    }
}

$FormalMcpTaskNames = @("EMH-MCP-Tunnel", "EMH-MCP-Gateway")
$LegacyTunnelTaskNames = @("EMH-Tunnel-Watchdog", "EMH-Tunnel-Autostart")
foreach ($TaskName in @($LegacyTunnelTaskNames + $FormalMcpTaskNames)) {
    schtasks.exe /End /TN $TaskName 2>$null | Out-Null
    schtasks.exe /Delete /TN $TaskName /F 2>$null | Out-Null
}

foreach ($Name in @("mcp-gateway.pid", "mcp-resident.json")) {
    $Path = Join-Path $RunDir $Name
    if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Force }
}
$ResidentDir = Join-Path $RunDir "mcp-resident"
if (Test-Path -LiteralPath $ResidentDir) {
    $ResidentFull = [IO.Path]::GetFullPath($ResidentDir)
    $ResidentItem = Get-Item -LiteralPath $ResidentFull -Force
    $ExpectedParent = [IO.Path]::GetDirectoryName($ResidentFull)
    if (-not [StringComparer]::OrdinalIgnoreCase.Equals($ExpectedParent, $RunFull) -or
        -not $ResidentItem.PSIsContainer -or
        $ResidentItem.Name -ne "mcp-resident" -or
        ($ResidentItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Refusing to remove unexpected resident path: $ResidentFull"
    }
    $AllowedXmlNames = @("task-mcp-gateway.xml", "task-mcp-tunnel.xml")
    $Unexpected = @(Get-ChildItem -LiteralPath $ResidentFull -Force |
        Where-Object { $_.Name -notin $AllowedXmlNames })
    if ($Unexpected.Count -ne 0) {
        throw "Refusing to remove resident directory with unexpected content"
    }
    foreach ($XmlName in $AllowedXmlNames) {
        $XmlPath = Join-Path $ResidentFull $XmlName
        if (Test-Path -LiteralPath $XmlPath) {
            Remove-Item -LiteralPath $XmlPath -Force
        }
    }
    Remove-Item -LiteralPath $ResidentFull -Force
}
Write-Host "EMH MCP Gateway/Tunnel runtime carriers removed. Canonical data and tunnel credential preserved."
