"""Resident Runtime watchdog 核心（GOAL-EMH-10 §16-§17 增补）。

薄、机械、无业务判断：只守进程，不管记忆业务。
- 只消费已有 /api/health 契约：HTTP reachable、canonical readable、
  sqlite/fts projection current（非 ERROR）；
- 健康 -> no-op（仅追加机械 heartbeat 日志）；
- 不健康 -> bounded recovery：backoff 窗口内跳过，否则用 CREATE_NO_WINDOW
  触发已注册的 EMH-Console-Autostart Task；该 Task 直接运行 pythonw，
  不经 PowerShell / cmd / python.exe；
- 只写 <run_dir>/watchdog_state.json + watchdog.log（机械状态），
  永不触碰 canonical / candidates / memory / readmodel。
"""
import argparse
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

# 引导：console/ 与工作区根加入 sys.path（与 server.py 同款模式）
_CONSOLE = str(Path(__file__).resolve().parents[1])
_WORKSPACE = str(Path(__file__).resolve().parents[2])
for _p in (_CONSOLE, _WORKSPACE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

DEFAULT_PORT = 8787
AUTOSTART_TASK_NAME = "EMH-Console-Autostart"
HEALTH_TIMEOUT_SECONDS = 3
BACKOFF_SECONDS = 10 * 60  # 重启后 10 分钟内不再尝试（禁止快速重启循环）
STATE_FILE = "watchdog_state.json"
LOG_FILE = "watchdog.log"


def health_url(port=DEFAULT_PORT):
    """Health endpoint 固定 loopback（与 server 绑定边界一致）。"""
    return "http://127.0.0.1:%d/api/health" % port


def check_health(url, timeout=HEALTH_TIMEOUT_SECONDS):
    """消费正式 Health Contract；返回 (ok, report)。

    ok = HTTP 200 且 canonical.sequence 可读且 sqlite/fts 非 ERROR。
    任何异常视为不健康（fail-closed）。
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return False, {"error": repr(exc)}
    canon = body.get("canonical") or {}
    sqlite = str(body.get("sqlite") or "")
    fts = str(body.get("fts") or "")
    ok = bool(canon.get("sequence")) and "ERROR" not in sqlite.upper() \
        and "ERROR" not in fts.upper()
    return ok, body


def _load_state(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _log(run_dir, line):
    log_path = Path(run_dir) / LOG_FILE
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")


def restart_runtime(task_name=AUTOSTART_TASK_NAME, timeout=30):
    """无窗口触发 Runtime 的已注册 Task；返回 ``schtasks /Run`` 退出码。

    Autostart Task 的 Action 是经过安装期校验的绝对 ``pythonw.exe``；恢复
    不再启动 PowerShell wrapper，也不会生成需要事后隐藏的 Console 子进程。
    ``IgnoreNew`` 由 Task Scheduler 提供重复启动保护。
    """
    try:
        run_options = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "timeout": timeout,
        }
        if sys.platform == "win32":
            run_options["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.run(
            ["schtasks.exe", "/Run", "/TN", str(task_name)],
            **run_options)
        return proc.returncode
    except Exception:
        return 1


def watchdog_check_once(run_dir, task_name=AUTOSTART_TASK_NAME, port=DEFAULT_PORT,
                        backoff_seconds=BACKOFF_SECONDS, now=None):
    """单次 watchdog 判定；返回 action 之一：
    healthy / restarted / skipped_backoff / restart_failed。

    只写 <run_dir>/ 下的机械状态文件；绝不写 canonical 数据。
    """
    now = now if now is not None else time.time()
    run_dir = Path(run_dir)
    state_path = run_dir / STATE_FILE

    ok, report = check_health(health_url(port))
    if ok:
        _log(run_dir, "HEALTHY sequence=%s sqlite=%s fts=%s" % (
            report.get("canonical", {}).get("sequence"),
            report.get("sqlite"), report.get("fts")))
        return "healthy"

    state = _load_state(state_path)
    last = state.get("last_restart_at") or 0
    if now - float(last) < backoff_seconds:
        _log(run_dir, "SKIPPED_BACKOFF (last_restart %.0fs ago) %s"
             % (now - float(last), report.get("error") or "health check failed"))
        return "skipped_backoff"

    rc = restart_runtime(task_name)
    state["last_restart_at"] = now
    state.setdefault("restart_count", 0)
    state.setdefault("failure_count", 0)
    if rc == 0:
        state["restart_count"] += 1
        state["last_ok_restart_at"] = now
        _log(run_dir, "RESTARTED (rc=0)")
    else:
        state["failure_count"] += 1
        _log(run_dir, "RESTART_FAILED rc=%s error=%s"
             % (rc, report.get("error") or "health check failed"))
    _save_state(state_path, state)
    return "restarted" if rc == 0 else "restart_failed"


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="emh-resident", description="EMH Resident watchdog (loopback)")
    parser.add_argument("--console-dir", default=None)
    parser.add_argument("--runtime-root", default=None)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--backoff-seconds", type=int, default=BACKOFF_SECONDS)
    parser.add_argument("--autostart-task", default=AUTOSTART_TASK_NAME)
    args = parser.parse_args(argv)

    console_dir = Path(args.console_dir or Path(__file__).resolve().parents[1])
    runtime = Path(args.runtime_root) if args.runtime_root else console_dir / "run"
    action = watchdog_check_once(
        runtime, args.autostart_task, port=args.port,
        backoff_seconds=args.backoff_seconds)
    print("WATCHDOG_ACTION=%s" % action)
    # restart_failed 非 0 退出：计划任务/日志失败可见性
    if action == "restart_failed":
        sys.exit(3)


if __name__ == "__main__":
    main()
