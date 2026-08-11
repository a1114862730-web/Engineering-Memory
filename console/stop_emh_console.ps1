# EMH Console V1 停止脚本（GOAL-EMH-9 §47 启停）
#
# 用法: .\stop_emh_console.ps1
#   - 读取 console/run/console.pid，优雅终止服务进程
#   - 无 pid 文件或进程已退出 -> 提示无运行实例
param()

$ErrorActionPreference = "Stop"
$ConsoleDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PidFile = Join-Path $ConsoleDir "run\console.pid"

if (-not (Test-Path $PidFile)) {
    Write-Host "EMH Console 未在运行（无 pid 文件）" -ForegroundColor Yellow
    exit 0
}

$pid0 = (Get-Content $PidFile).Trim()
$proc = Get-Process -Id $pid0 -ErrorAction SilentlyContinue
if (-not $proc) {
    Write-Host "EMH Console 未在运行（pid=$pid0 已退出）——清理 pid 文件" -ForegroundColor Yellow
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
    exit 0
}

# 端口归属二次确认（pid 文件指向的进程确实在监听 8787 才停）
$conn = Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.OwningProcess -eq $pid0 }
if (-not $conn) {
    Write-Host "pid=$pid0 未监听 8787（可能是陈旧 pid 文件）——跳过" -ForegroundColor Yellow
    exit 0
}

Stop-Process -Id $pid0 -Force
Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
Write-Host "EMH Console 已停止 (pid=$pid0, http://127.0.0.1:8787)" -ForegroundColor Green
