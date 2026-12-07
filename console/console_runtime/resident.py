"""Resident Runtime watchdog 核心（GOAL-EMH-10 §16-§17 增补）。

薄、机械、无业务判断：只守进程，不管记忆业务。
- /api/ready 只证明同一 Console 的响应能力；完整业务 health 独立保留。
- 启动请求、Scheduler 结果和正确新实例就绪分别记录；不强杀进程。
- 健康 -> no-op（仅追加机械 heartbeat 日志）；
- 不健康 -> bounded recovery：backoff 窗口内跳过，否则用 CREATE_NO_WINDOW
  触发已注册的 EMH-Console-Autostart Task；该 Task 直接运行 pythonw，
  不经 PowerShell / cmd / python.exe；
- 只写 <run_dir>/watchdog_state.json + watchdog.log（机械状态），
  永不触碰 canonical / candidates / memory / readmodel。
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
import uuid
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
RECOVERY_WAIT_SECONDS = 12


def health_url(port=DEFAULT_PORT):
    """Health endpoint 固定 loopback（与 server 绑定边界一致）。"""
    return "http://127.0.0.1:%d/api/ready" % port


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def check_health(url, timeout=HEALTH_TIMEOUT_SECONDS, *, expected=None):
    """Nonce-bound response AND independently observed process/listener identity."""
    if not expected or expected.get("status") != "MATCH" or not expected.get("listener_owned"):
        return False, {"error": "EXPECTED_CONSOLE_NOT_BOUND"}
    nonce = uuid.uuid4().hex
    target = url + "?nonce=" + nonce
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        with opener.open(target, timeout=timeout) as resp:
            raw = resp.read(8193)
            if resp.status != 200 or resp.geturl() != target or len(raw) > 8192:
                return False, {"error": "PROBE_RESPONSE_INVALID"}
            body = json.loads(raw.decode("utf-8"))
        ok = (isinstance(body, dict) and body.get("service") == "EMH_CONSOLE"
              and body.get("status") == "RESPONSIVE" and body.get("nonce") == nonce
              and type(body.get("pid")) is int
              and body["pid"] == expected["identity"]["pid"]
              and isinstance(body.get("incarnation"), str)
              and len(body["incarnation"]) == 32
              and all(c in "0123456789abcdef" for c in body["incarnation"])
              and all(_path_key(body.get(key, "")) == _path_key(expected[key])
                      for key in ("console_root", "run_root", "canonical_root")))
        return bool(ok), {"error": None if ok else "PROBE_IDENTITY_MISMATCH"}
    except Exception as exc:
        return False, {"error": type(exc).__name__}


def _path_key(value):
    return os.path.normcase(os.path.abspath(value))


def observe_console(run_dir, task_name, port):
    """Read-only Windows adapters; UNKNOWN never grants a start or recovery claim."""
    from console_runtime.paths import canonical_root
    from console_runtime.windows_installation import (
        ProcessHandle, ProcessNotRunning, Scheduler, listener_pids, process_details,
        split_command, account_sid)
    try:
        task = Scheduler().task(task_name)
        if task is None:
            return {"status": "UNKNOWN", "reason": "TASK_MISSING"}
        definition = task.Definition
        actions = list(definition.Actions)
        if len(actions) != 1 or actions[0].Type != 0:
            return {"status": "WRONG", "reason": "TASK_ACTION_MISMATCH"}
        action = actions[0]
        argv = split_command('"placeholder" ' + action.Arguments)[1:]
        source = Path(__file__).resolve().parents[1]
        if (argv[:2] != ["-m", "console_runtime.server"]
                or _path_key(action.WorkingDirectory) != _path_key(source)
                or definition.Settings.MultipleInstances != 2):
            return {"status": "WRONG", "reason": "TASK_TARGET_MISMATCH"}

        def option(name, default):
            return argv[argv.index(name) + 1] if name in argv else default

        if (option("--host", "127.0.0.1") != "127.0.0.1"
                or int(option("--port", "8787")) != port
                or _path_key(option("--run-dir", source / "run")) != _path_key(run_dir)):
            return {"status": "WRONG", "reason": "TASK_ENDPOINT_MISMATCH"}
        observed = {"console_root": str(source), "run_root": str(Path(run_dir).resolve()),
                    "canonical_root": str(Path(option("--canonical-root", canonical_root())).resolve()),
                    "scheduler_result": int(task.LastTaskResult) & 0xffffffff,
                    "scheduler_last_run": task.LastRunTime.timestamp(),
                    "task_running": int(task.State) == 4, "ignore_new": True,
                    "task_enabled": bool(task.Enabled),
                    "target_binding": hashlib.sha256(json.dumps([
                        _path_key(action.Path), argv, _path_key(action.WorkingDirectory),
                        account_sid(definition.Principal.UserId),
                    ], ensure_ascii=True).encode("utf-8")).hexdigest()}
        listeners = listener_pids(port)
        pid_file = Path(run_dir) / "console.pid"
        pid = int(pid_file.read_text(encoding="ascii")) if pid_file.exists() else None
        if pid is None:
            observed["status"] = "ABSENT" if not listeners and not observed["task_running"] else "UNKNOWN"
            return observed
        try:
            with ProcessHandle(pid) as process:
                identity = process.identity()
                actual = process_details(pid)["argv"]
                checks = {
                    # Scheduler may use a short path or filesystem alias; bind
                    # the actual executable file, not its spelling.
                    "EXECUTABLE": os.path.samefile(identity["executable"], action.Path),
                    "OWNER": identity["owner_sid"] == account_sid(definition.Principal.UserId),
                    "ARGUMENTS": actual[1:] == argv,
                    "LISTENER": not listeners or listeners == [pid],
                }
                if not all(checks.values()):
                    return {**observed, "status": "WRONG", "reason": "PROCESS_IDENTITY_MISMATCH",
                            "mismatched_fields": [key for key, value in checks.items() if not value]}
                return {**observed, "status": "MATCH", "identity": identity,
                        "listener_owned": listeners == [pid]}
        except ProcessNotRunning:
            observed["status"] = "ABSENT" if not listeners and not observed["task_running"] else "UNKNOWN"
            return observed
    except Exception as exc:
        return {"status": "UNKNOWN", "reason": type(exc).__name__}


def _load_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("WATCHDOG_STATE_INVALID")
        return state
    except FileNotFoundError:
        return {}


def _save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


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


def _probe(run_dir, task_name, port, timeout=HEALTH_TIMEOUT_SECONDS):
    before = observe_console(run_dir, task_name, port)
    ok, report = check_health(health_url(port), timeout, expected=before)
    if ok:
        after = observe_console(run_dir, task_name, port)
        ok = (after.get("status") == "MATCH" and after.get("listener_owned")
              and after.get("identity") == before.get("identity"))
        if not ok:
            report = {"error": "INSTANCE_CHANGED_DURING_PROBE"}
        return ok, after, report
    return False, before, report


def _recovery_outcome(before, after, requested_at):
    if before.get("target_binding") != after.get("target_binding"):
        return "result_unknown"
    if before.get("status") not in ("ABSENT", "MATCH"):
        return "result_unknown"
    if before.get("identity") == after.get("identity"):
        return "original_instance_recovered"
    # Windows process creation FILETIME is independent of PID-file discovery.
    # Discovering an older process after a request cannot prove a new start.
    created = after.get("identity", {}).get("creation_time")
    if type(created) is not int or not isinstance(requested_at, (int, float)):
        return "result_unknown"
    if (created - 116444736000000000) / 10000000 < requested_at:
        return "existing_instance_discovered"
    return "new_instance_ready" if before["status"] == "ABSENT" else "restart_confirmed"


def _record_observation(state, observed):
    state["last_scheduler_result"] = observed.get("scheduler_result")
    state["last_observation"] = {key: observed[key] for key in
                                 ("status", "reason", "mismatched_fields", "identity",
                                  "target_binding") if key in observed}


def _record_outcome(state, outcome):
    state["last_outcome"] = outcome
    counts = state.setdefault("outcome_counts", {})
    counts[outcome] = counts.get(outcome, 0) + 1
    if outcome == "restart_confirmed":
        state["confirmed_restart_count"] += 1
    if outcome == "new_instance_ready":
        state["confirmed_start_count"] += 1
    if outcome in ("restart_confirmed", "new_instance_ready", "original_instance_recovered",
                   "existing_instance_discovered"):
        state.pop("pending_request", None)


def watchdog_check_once(run_dir, task_name=AUTOSTART_TASK_NAME, port=DEFAULT_PORT,
                        backoff_seconds=BACKOFF_SECONDS, now=None,
                        recovery_wait_seconds=RECOVERY_WAIT_SECONDS):
    """One demand-start at most, bounded observation, no termination authority."""
    now = now if now is not None else time.time()
    run_dir = Path(run_dir)
    state_path = run_dir / STATE_FILE

    try:
        state = _load_state(state_path)
        last = float(state.get("last_start_request_at", state.get("last_restart_at", 0)))
    except (OSError, ValueError, TypeError):
        _log(run_dir, "STATE_UNKNOWN no_start_request")
        return "state_unknown"
    ok, before, report = _probe(run_dir, task_name, port)
    if ok:
        if state.get("pending_request"):
            _record_observation(state, before)
            outcome = _recovery_outcome(state["pending_request"]["before"], before,
                                        state["pending_request"].get("requested_at"))
            _record_outcome(state, outcome)
            _save_state(state_path, state)
            _log(run_dir, outcome.upper())
            return outcome
        _log(run_dir, "HEALTHY application_responsive pid=%s" % before["identity"]["pid"])
        return "healthy"
    if before.get("status") not in ("MATCH", "ABSENT"):
        _log(run_dir, "TARGET_UNKNOWN no_start_request")
        return "target_unknown"
    if before.get("task_enabled") is False:
        _log(run_dir, "SCHEDULER_DISABLED no_start_request")
        return "scheduler_disabled"
    if now - float(last) < backoff_seconds:
        _log(run_dir, "SKIPPED_BACKOFF target=%s application_unresponsive" % before["status"])
        return "skipped_backoff"
    if "counter_semantics" not in state:
        state.update(counter_semantics="V2_LEGACY_RESTART_COUNT_FROZEN_START_REQUESTS",
                     historical_actual_restart_count=None, evidence_started_at=now,
                     confirmed_restart_count=0, confirmed_start_count=0,
                     start_request_count=0, accepted_start_request_count=0)
    state["last_start_request_at"] = now
    state["start_request_count"] += 1
    state["pending_request"] = {"requested_at": now, "before": before,
                                "dispatch": "INTENT_RECORDED"}
    # Persist intent before the external operation; a crash cannot enable a blind retry.
    _save_state(state_path, state)
    _log(run_dir, "START_REQUEST_INTENT_RECORDED")
    rc = restart_runtime(task_name)
    state["last_start_request_rc"] = rc
    state["pending_request"]["dispatch"] = "COMMAND_RETURNED"
    _log(run_dir, "START_REQUEST_RETURNED rc=%s" % rc)
    if rc == 0:
        state["accepted_start_request_count"] += 1
    else:
        state["start_request_failure_count"] = state.get("start_request_failure_count", 0) + 1
    _save_state(state_path, state)
    deadline = time.monotonic() + recovery_wait_seconds
    outcome = "result_unknown"
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        ok, after, _report = _probe(run_dir, task_name, port,
                                  timeout=min(HEALTH_TIMEOUT_SECONDS, remaining))
        _record_observation(state, after)
        if ok:
            outcome = _recovery_outcome(before, after, now)
            break
        if after.get("status") == "WRONG":
            outcome = "wrong_instance"
            break
        if (after.get("scheduler_last_run", 0) >= now
                and after.get("scheduler_result") == 0x800710E0):
            outcome = "scheduler_ignored"
        elif before.get("identity") and before.get("identity") == after.get("identity"):
            outcome = "existing_instance_unresponsive"
        elif rc != 0:
            outcome = "start_request_failed"
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    _record_outcome(state, outcome)
    _save_state(state_path, state)
    _log(run_dir, outcome.upper())
    return outcome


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
    if action not in ("healthy", "original_instance_recovered", "restart_confirmed",
                      "new_instance_ready", "existing_instance_discovered", "skipped_backoff"):
        sys.exit(3)


if __name__ == "__main__":
    main()
