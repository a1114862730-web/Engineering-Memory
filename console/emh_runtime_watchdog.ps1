# EMH Resident Watchdog 薄包装（GOAL-EMH-10 §17）
#
# 由 Task Scheduler 每 5 分钟触发（EMH-Console-Watchdog）。
# 核心判定在 console_runtime/resident.py（可测试、无业务判断）：
#   - 健康 -> no-op（heartbeat 日志）
#   - 不健康 -> bounded recovery（backoff 内跳过；否则单次触发
#     start_emh_console.ps1 -NoBrowser）
# 本脚本只负责：Hidden 运行 + 以 console 目录为上下文调用 Python 核心。
$ErrorActionPreference = "Stop"
$ConsoleDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonFile = Join-Path $ConsoleDir "console_runtime\resident.py"

python $PythonFile --console-dir $ConsoleDir
exit $LASTEXITCODE
