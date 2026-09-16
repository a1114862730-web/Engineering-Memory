# EMH Resident Runtime 安装（GOAL-EMH-10 §16-§18）
#
# 注册两个 Windows Task Scheduler 任务（仅当前用户登录触发）：
#   1. EMH-Console-Autostart : ONLOGON -> runtime pythonw.exe -m console_runtime.server
#      （无 shell 中转、不自动打开浏览器、loopback 由 server 强制）
#   2. EMH-Console-Watchdog  : 每 5 分钟 -> base pythonw.exe resident.py
#      （无 shell 中转的薄健康守护；失败时受控恢复 Runtime）
#
# 可逆：uninstall_emh_autostart.ps1 只移除运行机制，不碰 Memory Data。
# 不做 Windows Service（当前真实需求 = 用户登录后 EMH 可用）。
param(
    [switch]$Force,
    [string]$RuntimePythonExe
)

$ErrorActionPreference = "Stop"
# This legacy installer must refuse before creating even its resident directory.
try {
    $InstallationProfile = [Environment]::GetFolderPath([Environment+SpecialFolder]::UserProfile)
    if ([string]::IsNullOrWhiteSpace($InstallationProfile) -or
        -not [System.IO.Path]::IsPathRooted($InstallationProfile) -or
        -not (Test-Path -LiteralPath $InstallationProfile -PathType Container)) {
        throw "EMH_INSTALLATION_PROFILE_UNRESOLVED"
    }
    $InstallationProfile = (Resolve-Path -LiteralPath $InstallationProfile -ErrorAction Stop).ProviderPath
    if ([string]::IsNullOrWhiteSpace($InstallationProfile) -or
        -not [System.IO.Path]::IsPathRooted($InstallationProfile)) {
        throw "EMH_INSTALLATION_PROFILE_UNRESOLVED"
    }
} catch {
    throw "EMH_INSTALLATION_PROFILE_UNRESOLVED"
}
$InstallationControlRoots = @((Join-Path $InstallationProfile ".emh-installation"))
if (Test-Path Env:EMH_CONTROL_ROOT) {
    if ([string]::IsNullOrWhiteSpace($env:EMH_CONTROL_ROOT) -or
        -not [System.IO.Path]::IsPathRooted($env:EMH_CONTROL_ROOT)) {
        throw "EMH_INSTALLATION_CONTROL_ROOT_INVALID"
    }
    $InstallationControlRoots += $env:EMH_CONTROL_ROOT
}
foreach ($InstallationControlRoot in $InstallationControlRoots) {
    if (Test-Path -LiteralPath $InstallationControlRoot) {
        throw "EMH_PROTECTED_INSTALLATION_ACTIVE_LEGACY_INSTALLER_REFUSED"
    }
}
$ConsoleDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RunDir = Join-Path $ConsoleDir "run"
$ResidentDir = Join-Path $RunDir "resident"
New-Item -ItemType Directory -Force -Path $ResidentDir | Out-Null

$User = "$env:USERDOMAIN\$env:USERNAME"
$ResidentScript = Join-Path $ConsoleDir "console_runtime\resident.py"

# Autostart 与 Watchdog 都必须绑定持久 base Python 的真 pythonw.exe，
# 而不是某些受管 venv 中与 python.exe 相同的 console launcher。
$PythonExeCandidate = if ($RuntimePythonExe) {
    $RuntimePythonExe
} else {
    (Get-Command python.exe -CommandType Application -ErrorAction Stop).Source
}
$PythonExeItem = Get-Item -LiteralPath $PythonExeCandidate -ErrorAction Stop
if ($PythonExeItem.PSIsContainer -or
    -not [System.IO.Path]::IsPathRooted($PythonExeItem.FullName)) {
    throw "Console runtime python.exe 必须是存在的绝对文件路径"
}
$PythonExe = $PythonExeItem.FullName
& $PythonExe -c "import fastapi, uvicorn, jsonschema, referencing"
if ($LASTEXITCODE -ne 0) {
    throw "Console runtime Python 缺少所需依赖（见 console/requirements-mcp.txt）"
}
$PrefixJsonOutput = @(& $PythonExe -c "import json,sys; print(json.dumps([sys.base_prefix, sys.prefix]))")
if ($LASTEXITCODE -ne 0 -or $PrefixJsonOutput.Count -eq 0) {
    throw "无法解析 Python base/runtime prefix"
}
try {
    $PythonPrefixes = ConvertFrom-Json -InputObject (
        [string]($PrefixJsonOutput | Select-Object -Last 1))
} catch {
    throw "Python base/runtime prefix 输出不是有效 JSON"
}
if ($PythonPrefixes.Count -ne 2) {
    throw "Python base/runtime prefix 数量异常"
}
$BasePrefixItem = Get-Item -LiteralPath ([string]$PythonPrefixes[0]) -ErrorAction Stop
$RuntimePrefixItem = Get-Item -LiteralPath ([string]$PythonPrefixes[1]) -ErrorAction Stop
foreach ($PrefixItem in @($BasePrefixItem, $RuntimePrefixItem)) {
    if (-not $PrefixItem.PSIsContainer -or
        -not [System.IO.Path]::IsPathRooted($PrefixItem.FullName)) {
        throw "Python prefix 必须是存在的绝对目录"
    }
}
$BasePrefix = $BasePrefixItem.FullName
$RuntimePrefix = $RuntimePrefixItem.FullName
$RuntimeVenvConfig = Join-Path $RuntimePrefix "pyvenv.cfg"
$RuntimeSitePackages = $null
if (Test-Path -LiteralPath $RuntimeVenvConfig -PathType Leaf) {
    $RuntimeSitePackagesItem = Get-Item -LiteralPath (
        Join-Path $RuntimePrefix "Lib\site-packages") -ErrorAction Stop
    if (-not $RuntimeSitePackagesItem.PSIsContainer) {
        throw "Console runtime venv site-packages 必须是目录"
    }
    $RuntimeSitePackages = $RuntimeSitePackagesItem.FullName
} elseif (-not [System.StringComparer]::OrdinalIgnoreCase.Equals(
        $RuntimePrefix, $BasePrefix)) {
    throw "Console runtime virtual environment 缺少 pyvenv.cfg"
}
$RuntimePythonwCandidate = Join-Path $BasePrefix "pythonw.exe"
$RuntimePythonwItem = Get-Item -LiteralPath $RuntimePythonwCandidate -ErrorAction Stop
if ($RuntimePythonwItem.PSIsContainer -or
    -not [System.IO.Path]::IsPathRooted($RuntimePythonwItem.FullName)) {
    throw "Console base pythonw.exe 必须是存在的绝对文件路径"
}
$RuntimePythonw = $RuntimePythonwItem.FullName
$WatchdogPythonw = $RuntimePythonw
if ($RuntimeSitePackages) {
    # Start-Process joins ArgumentList into a Windows command line.  Keep the
    # Python expression whitespace-free and quote the only path argument.
    $PythonwProbeCode = "__import__('site').addsitedir(__import__('sys').argv[1]);__import__('fastapi');__import__('uvicorn');__import__('jsonschema');__import__('referencing')"
    $PythonwProbeArguments = @("-c", $PythonwProbeCode,
        ('"{0}"' -f $RuntimeSitePackages))
} else {
    $PythonwProbeCode = "__import__('fastapi');__import__('uvicorn');__import__('jsonschema');__import__('referencing')"
    $PythonwProbeArguments = @("-c", $PythonwProbeCode)
}
$PythonwProbe = Start-Process -FilePath $RuntimePythonw `
    -ArgumentList $PythonwProbeArguments -WindowStyle Hidden -Wait -PassThru
if ($PythonwProbe.ExitCode -ne 0) {
    throw "Console base pythonw.exe 无法加载运行时依赖"
}
$AutostartSiteArgs = if ($RuntimeSitePackages) {
    ' --runtime-site-packages "{0}"' -f $RuntimeSitePackages
} else { '' }
$AutostartArguments = '-m console_runtime.server{0} --host 127.0.0.1 --port 8787' -f $AutostartSiteArgs
$RuntimePythonwXml = [System.Security.SecurityElement]::Escape($RuntimePythonw)
$AutostartArgumentsXml = [System.Security.SecurityElement]::Escape($AutostartArguments)
$ConsoleDirXml = [System.Security.SecurityElement]::Escape($ConsoleDir)
$ResidentScriptItem = Get-Item -LiteralPath $ResidentScript -ErrorAction Stop
if ($ResidentScriptItem.PSIsContainer) {
    throw "Watchdog resident.py 路径不是文件: $ResidentScript"
}
$ResidentScript = $ResidentScriptItem.FullName
$WatchdogArguments = '"{0}" --console-dir "{1}" --autostart-task "EMH-Console-Autostart"' -f $ResidentScript, $ConsoleDir
$WatchdogPythonwXml = [System.Security.SecurityElement]::Escape($WatchdogPythonw)
$WatchdogArgumentsXml = [System.Security.SecurityElement]::Escape($WatchdogArguments)

# ---- 1. Autostart 任务 XML（ONLOGON，当前用户；InteractiveToken，LeastPrivilege）----
$autostartXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>$env:USERNAME</Author>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>$User</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$RuntimePythonwXml</Command>
      <Arguments>$AutostartArgumentsXml</Arguments>
      <WorkingDirectory>$ConsoleDirXml</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@

# ---- 2. Watchdog 任务 XML（每 5 分钟；TimeTrigger + Repetition）----
$watchdogXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>$env:USERNAME</Author>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$WatchdogPythonwXml</Command>
      <Arguments>$WatchdogArgumentsXml</Arguments>
    </Exec>
  </Actions>
</Task>
"@

$autostartPath = Join-Path $ResidentDir "task-autostart.xml"
$watchdogPath = Join-Path $ResidentDir "task-watchdog.xml"
Set-Content -Path $autostartPath -Value $autostartXml -Encoding Unicode
Set-Content -Path $watchdogPath -Value $watchdogXml -Encoding Unicode

# ---- 3. 注册（/F 覆盖重装；XML 导入保证 Hidden/User/loopback 参数可审查）----
schtasks.exe /Create /XML $autostartPath /TN "EMH-Console-Autostart" /F
if ($LASTEXITCODE -ne 0) { Write-Host "注册失败: EMH-Console-Autostart" -ForegroundColor Red; exit 1 }
schtasks.exe /Create /XML $watchdogPath /TN "EMH-Console-Watchdog" /F
if ($LASTEXITCODE -ne 0) { Write-Host "注册失败: EMH-Console-Watchdog" -ForegroundColor Red; exit 1 }

# ---- 4. 状态文件（uninstall 依赖；不含敏感信息）----
$state = [ordered]@{
    registered_at = (Get-Date).ToString("o")
    user = $User
    tasks = @("EMH-Console-Autostart", "EMH-Console-Watchdog")
    endpoint = "http://127.0.0.1:8787"
    autostart_trigger = "ONLOGON"
    watchdog_interval = "PT5M"
    visible_terminal = $false
    auto_open_browser = $false
    mechanism = "WINDOWS_TASK_SCHEDULER"
} | ConvertTo-Json
Set-Content -Path (Join-Path $RunDir "resident.json") -Value $state -Encoding UTF8

Write-Host "EMH Resident Runtime 已安装（Task Scheduler，仅当前用户登录触发）" -ForegroundColor Green
Write-Host "  EMH-Console-Autostart : 登录时 pythonw 直启（无 shell / 不开浏览器）"
Write-Host "  EMH-Console-Watchdog  : 每 5 分钟健康检查 + bounded recovery"
Write-Host "  endpoint              : http://127.0.0.1:8787 (loopback only)"
Write-Host "  卸载                  : .\uninstall_emh_autostart.ps1"
