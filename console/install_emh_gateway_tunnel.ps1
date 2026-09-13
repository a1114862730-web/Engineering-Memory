# Register silent, current-user Task Scheduler carriers for the loopback MCP
# Gateway and the official outbound-only Secure MCP Tunnel client.
param(
    [string]$TunnelClientPath,
    [string]$TunnelProfile,
    [string]$RuntimeKeyFile = (
        Join-Path $env:APPDATA "tunnel-client\secrets\openai-tunnel-runtime.key"),
    [ValidatePattern('^EMH/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')]
    [string]$ActorCredentialTarget = "EMH/WEB_CHATGPT",
    [ValidateSet("MANUAL", "DELEGATED", "CONFIRM_ON_HIGH_IMPACT")]
    [string]$DelegationMode = "CONFIRM_ON_HIGH_IMPACT",
    [string]$RuntimePythonExe,
    [int]$McpPort = 8790,
    [switch]$GatewayOnly,
    [switch]$SkipDoctor
)

$ErrorActionPreference = "Stop"
if ($McpPort -lt 1 -or $McpPort -gt 65535) { throw "McpPort must be in [1,65535]" }
$ConsoleDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RunDir = Join-Path $ConsoleDir "run"
$ResidentDir = Join-Path $RunDir "mcp-resident"
$ConsoleFull = [IO.Path]::GetFullPath($ConsoleDir).TrimEnd([IO.Path]::DirectorySeparatorChar)
$RunFull = [IO.Path]::GetFullPath($RunDir)
if (-not [StringComparer]::OrdinalIgnoreCase.Equals(
        [IO.Path]::GetDirectoryName($RunFull), $ConsoleFull)) {
    throw "Refusing unexpected runtime path: $RunFull"
}
foreach ($ControlledDir in @($RunDir, $ResidentDir)) {
    if (Test-Path -LiteralPath $ControlledDir) {
        $ControlledItem = Get-Item -LiteralPath $ControlledDir -Force
        if (-not $ControlledItem.PSIsContainer -or
            ($ControlledItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Refusing unsafe runtime directory: $ControlledDir"
        }
    }
}
New-Item -ItemType Directory -Force -Path $ResidentDir | Out-Null
$User = "$env:USERDOMAIN\$env:USERNAME"
$UserXml = [Security.SecurityElement]::Escape($User)
$AuthorXml = [Security.SecurityElement]::Escape($env:USERNAME)

# The Gateway needs the dependency environment of the selected python.exe.
$PythonExeCandidate = if ($RuntimePythonExe) {
    $RuntimePythonExe
} else {
    (Get-Command python.exe -CommandType Application -ErrorAction Stop).Source
}
$PythonExeItem = Get-Item -LiteralPath $PythonExeCandidate -ErrorAction Stop
if ($PythonExeItem.PSIsContainer -or
    -not [System.IO.Path]::IsPathRooted($PythonExeItem.FullName)) {
    throw "Selected python.exe must resolve to an absolute file"
}
$PythonExe = $PythonExeItem.FullName
& $PythonExe -c "import mcp, uvicorn, jsonschema, referencing"
if ($LASTEXITCODE -ne 0) { throw "Selected Python lacks console/requirements-mcp.txt" }
$RuntimePythonDir = Split-Path -Parent $PythonExe
$RuntimePythonRoot = Split-Path -Parent $RuntimePythonDir
$RuntimeVenvConfig = Join-Path $RuntimePythonRoot "pyvenv.cfg"
$RuntimeSitePackages = $null
if (Test-Path -LiteralPath $RuntimeVenvConfig -PathType Leaf) {
    $RuntimeHomeLines = @(Get-Content -LiteralPath $RuntimeVenvConfig | Where-Object {
        $_ -match '^\s*home\s*='
    })
    if ($RuntimeHomeLines.Count -ne 1) {
        throw "Selected venv must declare exactly one interpreter home"
    }
    $RuntimeHome = ($RuntimeHomeLines[0] -replace '^\s*home\s*=\s*', '').Trim()
    if (-not [System.IO.Path]::IsPathRooted($RuntimeHome)) {
        $RuntimeHome = Join-Path $RuntimePythonRoot $RuntimeHome
    }
    $RuntimePythonwCandidate = Join-Path $RuntimeHome "pythonw.exe"
    $RuntimeSitePackagesItem = Get-Item -LiteralPath (
        Join-Path $RuntimePythonRoot "Lib\site-packages") -ErrorAction Stop
    if (-not $RuntimeSitePackagesItem.PSIsContainer) {
        throw "Selected venv site-packages must be a directory"
    }
    $RuntimeSitePackages = $RuntimeSitePackagesItem.FullName
} else {
    $RuntimePythonwCandidate = Join-Path $RuntimePythonDir "pythonw.exe"
}
$RuntimePythonwItem = Get-Item -LiteralPath $RuntimePythonwCandidate -ErrorAction Stop
if ($RuntimePythonwItem.PSIsContainer) { throw "pythonw.exe must be a file" }
$RuntimePythonw = $RuntimePythonwItem.FullName
if (-not [System.IO.Path]::IsPathRooted($RuntimePythonw)) {
    throw "pythonw.exe must resolve to an absolute file"
}
if ($RuntimeSitePackages) {
    & $RuntimePythonw -c "import site,sys;site.addsitedir(sys.argv[1]);import mcp,uvicorn,jsonschema,referencing" $RuntimeSitePackages
} else {
    & $RuntimePythonw -c "import mcp,uvicorn,jsonschema,referencing"
}
if ($LASTEXITCODE -ne 0) { throw "Selected pythonw.exe cannot load MCP dependencies" }
$GatewayModule = "console_runtime.mcp_server"
$TunnelResident = (Get-Item -LiteralPath (Join-Path $ConsoleDir "console_runtime\tunnel_resident.py") -ErrorAction Stop).FullName
$GatewaySiteArgs = if ($RuntimeSitePackages) {
    ' --runtime-site-packages "{0}"' -f $RuntimeSitePackages
} else { '' }
$GatewayArgs = '-m {0}{1} --host 127.0.0.1 --port {2} --delegation-mode {3}' -f $GatewayModule, $GatewaySiteArgs, $McpPort, $DelegationMode
$RuntimePythonwXml = [Security.SecurityElement]::Escape($RuntimePythonw)
$GatewayArgsXml = [Security.SecurityElement]::Escape($GatewayArgs)
$ConsoleDirXml = [Security.SecurityElement]::Escape($ConsoleDir)

$GatewayXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Author>$AuthorXml</Author></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>$UserXml</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>$UserXml</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate><StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable><Hidden>true</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit><Enabled>true</Enabled>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>$RuntimePythonwXml</Command><Arguments>$GatewayArgsXml</Arguments><WorkingDirectory>$ConsoleDirXml</WorkingDirectory></Exec></Actions>
</Task>
"@

$GatewayXmlPath = Join-Path $ResidentDir "task-mcp-gateway.xml"
Set-Content -LiteralPath $GatewayXmlPath -Value $GatewayXml -Encoding Unicode

$RegisterTunnel = -not $GatewayOnly
if ($RegisterTunnel) {
    $ExpectedRuntimeKeyFile = [IO.Path]::GetFullPath(
        (Join-Path $env:APPDATA "tunnel-client\secrets\openai-tunnel-runtime.key"))
    $RuntimeKeyFileFull = [IO.Path]::GetFullPath($RuntimeKeyFile)
    if (-not [StringComparer]::OrdinalIgnoreCase.Equals(
            $RuntimeKeyFileFull, $ExpectedRuntimeKeyFile)) {
        throw "RuntimeKeyFile must reuse the existing tunnel runtime key file"
    }
    $RuntimeKeyItem = Get-Item -LiteralPath $RuntimeKeyFileFull -Force -ErrorAction Stop
    if ($RuntimeKeyItem.PSIsContainer -or
        ($RuntimeKeyItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "RuntimeKeyFile must be a regular file"
    }
    if (-not $TunnelClientPath) { throw "TunnelClientPath is required unless -GatewayOnly is used" }
    if ($TunnelProfile -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') {
        throw "TunnelProfile is invalid"
    }
    $TunnelClientItem = Get-Item -LiteralPath $TunnelClientPath -ErrorAction Stop
    if ($TunnelClientItem.PSIsContainer) { throw "tunnel-client must be a file" }
    $TunnelClient = $TunnelClientItem.FullName
    if (-not [System.IO.Path]::IsPathRooted($TunnelClient)) {
        throw "tunnel-client must resolve to an absolute file"
    }
    if (-not $SkipDoctor) {
        & $PythonExe $TunnelResident --tunnel-client $TunnelClient --profile $TunnelProfile --runtime-key-file $RuntimeKeyFileFull --actor-credential-target $ActorCredentialTarget --run-dir $RunDir --doctor
        if ($LASTEXITCODE -ne 0) { throw "tunnel-client doctor failed; no task was registered" }
    }
    $TunnelArgs = '"{0}" --tunnel-client "{1}" --profile "{2}" --runtime-key-file "{3}" --actor-credential-target "{4}" --run-dir "{5}"' -f $TunnelResident, $TunnelClient, $TunnelProfile, $RuntimeKeyFileFull, $ActorCredentialTarget, $RunDir
    $TunnelArgsXml = [Security.SecurityElement]::Escape($TunnelArgs)
    $TunnelXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Author>$AuthorXml</Author></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled><Delay>PT15S</Delay><UserId>$UserXml</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>$UserXml</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate><StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable><Hidden>true</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit><Enabled>true</Enabled>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>$RuntimePythonwXml</Command><Arguments>$TunnelArgsXml</Arguments><WorkingDirectory>$ConsoleDirXml</WorkingDirectory></Exec></Actions>
</Task>
"@
    $TunnelXmlPath = Join-Path $ResidentDir "task-mcp-tunnel.xml"
    Set-Content -LiteralPath $TunnelXmlPath -Value $TunnelXml -Encoding Unicode
}

$LegacyTunnelTaskNames = @(
    "EMH-Tunnel-Watchdog",
    "EMH-Tunnel-Autostart"
)
foreach ($LegacyTaskName in $LegacyTunnelTaskNames) {
    schtasks.exe /Query /TN $LegacyTaskName 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        schtasks.exe /End /TN $LegacyTaskName 2>$null | Out-Null
        schtasks.exe /Delete /TN $LegacyTaskName /F 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to retire legacy tunnel task: $LegacyTaskName"
        }
    }
}

if ($RegisterTunnel) {
    $LegacyRuntimeJson = & $TunnelClient runtimes status emh --json 2>$null
    if ($LASTEXITCODE -eq 0) {
        try {
            $LegacyRuntimeStatus = $LegacyRuntimeJson | ConvertFrom-Json
        } catch {
            throw "Legacy tunnel runtime status could not be parsed"
        }
        if ($LegacyRuntimeStatus.process_running -eq $true) {
            throw "Legacy tunnel runtime alias emh must be retired before formal registration"
        }
    }
}

schtasks.exe /Create /XML $GatewayXmlPath /TN "EMH-MCP-Gateway" /F
if ($LASTEXITCODE -ne 0) { throw "Failed to register EMH-MCP-Gateway" }
try {
    if ($RegisterTunnel) {
        schtasks.exe /Create /XML $TunnelXmlPath /TN "EMH-MCP-Tunnel" /F
        if ($LASTEXITCODE -ne 0) { throw "Failed to register EMH-MCP-Tunnel" }
    }
} catch {
    schtasks.exe /Delete /TN "EMH-MCP-Gateway" /F 2>$null | Out-Null
    throw
}

$Tasks = @("EMH-MCP-Gateway")
if ($RegisterTunnel) { $Tasks += "EMH-MCP-Tunnel" }
$State = [ordered]@{
    registered_at = (Get-Date).ToString("o")
    tasks = $Tasks
    endpoint = "http://127.0.0.1:$McpPort/mcp"
    delegation_mode = $DelegationMode
    tunnel_profile = $(if ($RegisterTunnel) { $TunnelProfile } else { $null })
    tunnel_runtime_carrier = $(if ($RegisterTunnel) { "EXISTING_FILE_REFERENCE" } else { $null })
    actor_credential_target = $(if ($RegisterTunnel) { $ActorCredentialTarget } else { $null })
    inbound_firewall_required = $false
    visible_terminal = $false
    mechanism = "WINDOWS_TASK_SCHEDULER"
} | ConvertTo-Json
Set-Content -LiteralPath (Join-Path $RunDir "mcp-resident.json") -Value $State -Encoding UTF8
Write-Host "EMH MCP Gateway task registered on loopback: http://127.0.0.1:$McpPort/mcp"
if ($RegisterTunnel) { Write-Host "Official outbound tunnel task registered for profile: $TunnelProfile" }
