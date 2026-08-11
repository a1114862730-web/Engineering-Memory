# EMH Resident Runtime 卸载（GOAL-EMH-10 §26 可逆性要求）
#
# 只移除运行机制（Task Scheduler 注册 + 安装状态文件），
# 绝不删除 canonical / write_token / candidates / readmodel / 用户记忆。
# 卸载后回到原手工 start_emh_console.ps1 / stop_emh_console.ps1 模式。
param()

$ErrorActionPreference = "Continue"
$ConsoleDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RunDir = Join-Path $ConsoleDir "run"

# ---- 1. 删除计划任务（不存在的任务忽略失败）----
schtasks.exe /Delete /TN "EMH-Console-Autostart" /F | Out-Null
schtasks.exe /Delete /TN "EMH-Console-Watchdog" /F | Out-Null

# ---- 2. 移除安装状态与 XML 残留（仅运行机制；不碰 Memory Data）----
Remove-Item (Join-Path $RunDir "resident.json") -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $RunDir "resident") -Recurse -Force -ErrorAction SilentlyContinue

Write-Host "EMH Resident Runtime 已卸载（回到手工 start/stop 模式）" -ForegroundColor Green
Write-Host "  已移除: EMH-Console-Autostart / EMH-Console-Watchdog 计划任务"
Write-Host "  保留  : canonical 记忆、write_token、candidates（Memory Data 未动）"
