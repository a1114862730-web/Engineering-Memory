# EMH Console V1 启动脚本（GOAL-EMH-9 §47 启停）
#
# 用法:
#   .\start_emh_console.ps1            # 启动服务并打开浏览器
#   .\start_emh_console.ps1 -NoBrowser # 只启动服务（不打开浏览器）
#   .\start_emh_console.ps1 -Port 9000
#
# 行为:
#   - 端口占用检查（已有实例 -> 复用，不重复启动）
#   - 服务以隐藏窗口后台运行，日志写 console/run/console.log
#   - 强制 loopback（127.0.0.1）；write token 自动生成于 console/run/write_token
#   - 等待 /api/health 就绪后输出访问信息
param(
    [int]$Port = 8787,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$ConsoleDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RunDir = Join-Path $ConsoleDir "run"
$PidFile = Join-Path $RunDir "console.pid"
$Url = "http://127.0.0.1:$Port"

# ---- 1. 端口占用检查 ------------------------------------------------------
$existing = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($existing) {
    $pid0 = $existing[0].OwningProcess
    Write-Host "EMH Console 已在运行 (pid=$pid0, $Url) —— 复用现有实例" -ForegroundColor Yellow
    if (-not $NoBrowser) {
        Start-Process $Url
    }
    exit 0
}

# ---- 2. 启动服务（隐藏窗口 + 日志重定向）-----------------------------------
New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
$outLog = Join-Path $RunDir "console.log"
$errLog = Join-Path $RunDir "console.err.log"
$proc = Start-Process -WindowStyle Hidden python `
    -ArgumentList "-m", "console_runtime.server", "--port", "$Port" `
    -WorkingDirectory $ConsoleDir `
    -RedirectStandardOutput $outLog `
    -RedirectStandardError $errLog `
    -PassThru

# ---- 3. 等待健康检查 -------------------------------------------------------
$ready = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    if ($proc.HasExited) {
        Write-Host "启动失败：进程退出 code=$($proc.ExitCode)" -ForegroundColor Red
        if (Test-Path $errLog) { Get-Content $errLog -Tail 20 }
        exit 1
    }
    try {
        $health = Invoke-RestMethod -Uri "$Url/api/health" -TimeoutSec 2
        if ($health.canonical.sequence) { $ready = $true; break }
    } catch {
        # 尚未就绪，继续等待
    }
}
if (-not $ready) {
    Write-Host "等待超时：服务未就绪（查看 $errLog）" -ForegroundColor Red
    exit 1
}

# ---- 4. 输出访问信息 --------------------------------------------------------
$token = (Get-Content (Join-Path $RunDir "write_token") -ErrorAction SilentlyContinue).Trim()
Write-Host ""
Write-Host "EMH Console V1 已就绪: $Url" -ForegroundColor Green
Write-Host "  sequence   : $($health.canonical.sequence)  sqlite: $($health.sqlite)  fts: $($health.fts)"
Write-Host "  write token: $RunDir\write_token  (浏览器首次写入请在 Settings 粘贴)"
Write-Host "  pid        : $($proc.Id)  (stop 脚本: .\stop_emh_console.ps1)"
Write-Host ""
if (-not $NoBrowser) {
    Start-Process $Url
}
