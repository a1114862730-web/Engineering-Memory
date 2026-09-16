"""Console watchdog evidence contract and isolated Windows carrier regression.

Covers bounded request dispatch, same/new process recovery, fresh readiness
binding, IgnoreNew outcomes, historical counter preservation, corrupt-state
fail-closed behavior and disposable pythonw Task execution. Production tasks
are never operated. Existing install/uninstall static guards remain covered.
"""
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime import resident  # noqa: E402

CONSOLE_DIR = Path(__file__).resolve().parents[2] / "console"


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell installer logic")
@pytest.mark.parametrize("scenario", ["spoof", "explicit", "empty", "relative", "invalid", "missing", "locator-failure", "resolution-failure", "allow"])
def test_installer_locator_and_scope_safe_side_effect_spies(tmp_path, scenario):
    profile = tmp_path / "os-profile"
    profile.mkdir()
    fake = tmp_path / "fake-profile"
    fake.mkdir()
    control = profile / ".emh-installation"
    if scenario in ("spoof", "explicit"):
        control.mkdir()
        (control / "selection.json").write_text('{"synthetic":true}')
    source = (CONSOLE_DIR / "install_emh_autostart.ps1").read_text("utf-8-sig")
    locator = "[Environment]::GetFolderPath([Environment+SpecialFolder]::UserProfile)"
    assert source.count(locator) == 1
    # Replace only the OS API boundary in the executed copy. The spoof case
    # executes the unmodified locator and redirects its read-only filesystem
    # observations to the real isolated fixture, never the production profile.
    if scenario != "spoof":
        expression = {"empty": "''", "relative": "'relative'", "invalid": "[string][char]0", "missing": "(Join-Path $env:EMH_TEST_PROFILE missing)",
            "locator-failure": "$(throw 'OS_LOCATOR_FAILED')"}.get(
            scenario, "$env:EMH_TEST_PROFILE")
        source = source.replace(locator, expression)
    installer = tmp_path / "installer.ps1"
    installer.write_text(source, encoding="utf-8-sig")
    script = r'''
$ErrorActionPreference = 'Stop'
$global:effects = @{directory_creation=0; process_spawn=0; content_write=0; task_mutation=0}
function global:New-Item { $global:effects.directory_creation++; throw 'SPY_DIRECTORY' }
function global:Set-Content { $global:effects.content_write++; throw 'SPY_CONTENT' }
function global:Start-Process { $global:effects.process_spawn++; throw 'SPY_PROCESS' }
function global:schtasks.exe { $global:effects.task_mutation++; throw 'SPY_TASK' }
$global:actualProfile = [Environment]::GetFolderPath([Environment+SpecialFolder]::UserProfile)
function global:Test-Path {
    param($LiteralPath, $Path, $PathType)
    if ($env:EMH_TEST_SCENARIO -eq 'spoof' -and $LiteralPath -eq (Join-Path $global:actualProfile '.emh-installation')) {
        return Microsoft.PowerShell.Management\Test-Path -LiteralPath (Join-Path $env:EMH_TEST_PROFILE '.emh-installation')
    }
    if ($LiteralPath) {
        if ($PathType) { return Microsoft.PowerShell.Management\Test-Path -LiteralPath $LiteralPath -PathType $PathType }
        return Microsoft.PowerShell.Management\Test-Path -LiteralPath $LiteralPath
    }
    return Microsoft.PowerShell.Management\Test-Path $Path
}
function global:Resolve-Path {
    param($LiteralPath, $ErrorAction)
    if ($env:EMH_TEST_SCENARIO -eq 'resolution-failure') { throw 'OS_RESOLUTION_FAILED' }
    Microsoft.PowerShell.Management\Resolve-Path -LiteralPath $LiteralPath -ErrorAction Stop
}
try { & $env:EMH_TEST_INSTALLER; throw 'INSTALLER_DID_NOT_STOP' }
catch {
    if ($_.Exception.Message -ne $env:EMH_TEST_EXPECTED) { throw }
}
$global:effects | ConvertTo-Json -Compress
'''
    expected = ("SPY_DIRECTORY" if scenario == "allow" else
        "EMH_PROTECTED_INSTALLATION_ACTIVE_LEGACY_INSTALLER_REFUSED" if scenario in ("spoof", "explicit") else
        "EMH_INSTALLATION_PROFILE_UNRESOLVED")
    environment = dict(os.environ, USERPROFILE=str(fake), EMH_TEST_PROFILE=str(profile),
        EMH_TEST_INSTALLER=str(installer), EMH_TEST_SCENARIO=scenario, EMH_TEST_EXPECTED=expected)
    environment.pop("EMH_CONTROL_ROOT", None)
    if scenario == "explicit":
        environment["EMH_CONTROL_ROOT"] = str(control)
    carrier = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "'CARRIER_READY'"],
        env=environment, capture_output=True, text=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert carrier.returncode == 0 and carrier.stdout.strip() == "CARRIER_READY"
    before = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        env=environment, capture_output=True, text=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"directory_creation": int(scenario == "allow"),
        "process_spawn": 0, "content_write": 0, "task_mutation": 0}
    assert before == sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _observation(pid=100, created=1000, **kw):
    value = {"status": "MATCH", "identity": {"pid": pid,
             "creation_time": int((created + 11644473600) * 10000000)},
             "listener_owned": True, "console_root": str(CONSOLE_DIR),
             "run_root": "C:/fixture/run", "canonical_root": "C:/fixture/data"}
    value.update(kw)
    return value


def _scenario(monkeypatch, before, after, ready=False, rc=0):
    observations = iter([(False, before, {}), (ready, after, {})])
    monkeypatch.setattr(resident, "_probe", lambda *a, **k:
                        next(observations, (ready, after, {})))
    calls = []
    monkeypatch.setattr(resident, "restart_runtime", lambda *a, **k: calls.append(1) or rc)
    return calls


def test_healthy_does_not_start_or_write_state(tmp_path, monkeypatch):
    monkeypatch.setattr(resident, "_probe", lambda *a, **k: (True, _observation(), {}))
    monkeypatch.setattr(resident, "restart_runtime", lambda *a: pytest.fail("unexpected start"))
    assert resident.watchdog_check_once(tmp_path) == "healthy"
    assert not (tmp_path / resident.STATE_FILE).exists()


@pytest.mark.parametrize("before,after,ready,expected", [
    (_observation(), _observation(), False, "existing_instance_unresponsive"),
    (_observation(), _observation(), True, "original_instance_recovered"),
    (_observation(), _observation(pid=101, created=2001), True, "restart_confirmed"),
    (_observation(), _observation(created=2002), True, "restart_confirmed"),
    ({"status": "ABSENT"}, _observation(created=2001), True, "new_instance_ready"),
    ({"status": "ABSENT"}, _observation(), True, "existing_instance_discovered"),
    (_observation(), _observation(pid=101), True, "existing_instance_discovered"),
    ({"status": "ABSENT"}, {"status": "WRONG"}, False, "wrong_instance"),
    ({"status": "ABSENT"}, {"status": "UNKNOWN"}, False, "result_unknown"),
    (_observation(), _observation(scheduler_result=0x800710E0,
                    scheduler_last_run=2000), False, "scheduler_ignored"),
])
def test_recovery_requires_instance_and_readiness(tmp_path, monkeypatch, before, after, ready, expected):
    calls = _scenario(monkeypatch, before, after, ready)
    assert resident.watchdog_check_once(tmp_path, now=2000, recovery_wait_seconds=.01) == expected
    state = json.loads((tmp_path / resident.STATE_FILE).read_text())
    assert calls == [1]
    assert state["accepted_start_request_count"] == 1
    assert state["confirmed_restart_count"] == int(expected == "restart_confirmed")
    assert state["confirmed_start_count"] == int(expected == "new_instance_ready")
    assert state["historical_actual_restart_count"] is None


def test_history_preserved_and_late_original_recovery(tmp_path, monkeypatch):
    old = {"restart_count": 1522, "last_restart_at": 1000,
           "last_ok_restart_at": 1000, "failure_count": 7}
    path = tmp_path / resident.STATE_FILE
    path.write_text(json.dumps(old))
    calls = _scenario(monkeypatch, _observation(), _observation())
    assert resident.watchdog_check_once(tmp_path, now=2000, recovery_wait_seconds=.01) == "existing_instance_unresponsive"
    state = json.loads(path.read_text())
    assert all(state[k] == v for k, v in old.items())
    assert resident.watchdog_check_once(tmp_path, now=2010) == "skipped_backoff"
    assert calls == [1]
    monkeypatch.setattr(resident, "_probe", lambda *a, **k: (True, _observation(), {}))
    assert resident.watchdog_check_once(tmp_path, now=2020) == "original_instance_recovered"
    state = json.loads(path.read_text())
    assert "pending_request" not in state
    assert state["confirmed_restart_count"] == 0


def test_failed_request_not_restart(tmp_path, monkeypatch):
    _scenario(monkeypatch, {"status": "ABSENT"}, {"status": "ABSENT"}, rc=1)
    assert resident.watchdog_check_once(tmp_path, now=2000, recovery_wait_seconds=.01) == "start_request_failed"
    state = json.loads((tmp_path / resident.STATE_FILE).read_text())
    assert state["accepted_start_request_count"] == state["confirmed_restart_count"] == 0


@pytest.mark.parametrize("status", ["UNKNOWN", "WRONG"])
def test_unbound_target_never_started(tmp_path, monkeypatch, status):
    calls = _scenario(monkeypatch, {"status": status}, {})
    assert resident.watchdog_check_once(tmp_path, now=2000) == "target_unknown"
    assert not calls


def test_corrupt_state_never_reset(tmp_path, monkeypatch):
    path = tmp_path / resident.STATE_FILE
    path.write_text("{invalid")
    monkeypatch.setattr(resident, "restart_runtime", lambda *a: pytest.fail("start"))
    assert resident.watchdog_check_once(tmp_path) == "state_unknown"
    assert path.read_text() == "{invalid"


def test_RW9_restart_triggers_pythonw_task_without_console(monkeypatch):
    """恢复只无窗口触发直接 pythonw 的 Autostart Task，不经 wrapper。"""
    captured = {}
    command = []

    class _Proc:
        returncode = 0

    def fake_run(cmd, **kw):
        command.extend(cmd)
        captured.update(kw)
        return _Proc()

    monkeypatch.setattr(resident.subprocess, "run", fake_run)
    rc = resident.restart_runtime("EMH-Console-Autostart")
    assert rc == 0
    assert command == ["schtasks.exe", "/Run", "/TN",
                       "EMH-Console-Autostart"]
    assert not any("powershell" in part.lower() or "cmd.exe" in part.lower()
                   or "python.exe" in part.lower() for part in command)
    assert captured.get("capture_output") in (None, False)
    assert captured.get("stdout") is resident.subprocess.DEVNULL
    assert captured.get("stderr") is resident.subprocess.DEVNULL
    if resident.sys.platform == "win32":
        assert captured.get("creationflags") == resident.subprocess.CREATE_NO_WINDOW


# ---------------------------------------------------------------------------
# RW5：Health Contract 字段判定（fail-closed）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("change", [None, {"pid": 999}, {"service": "OTHER"},
    {"run_root": "C:/wrong"}, {"canonical_root": "C:/wrong"}, {"console_root": "C:/wrong"},
    {"nonce": "old"}, {"status": "OK"}, {"incarnation": ""}])
def test_ready_contract_identity(monkeypatch, change):
    from urllib.parse import parse_qs, urlsplit
    expected = _observation()
    class Response:
        status = 200
        def __init__(self, url): self.url = url
        def geturl(self): return self.url
        def read(self, n):
            body = {"service": "EMH_CONSOLE", "status": "RESPONSIVE", "pid": 100,
                    "incarnation": "a" * 32, "nonce": parse_qs(urlsplit(self.url).query)["nonce"][0],
                    **{k: expected[k] for k in ("run_root", "console_root", "canonical_root")}}
            body.update(change or {})
            return json.dumps(body).encode()[:n]
        def __enter__(self): return self
        def __exit__(self, *a): pass
    class Opener:
        def open(self, url, timeout): return Response(url)
    monkeypatch.setattr(resident.urllib.request, "build_opener", lambda *a: Opener())
    ok, _ = resident.check_health(resident.health_url(), expected=expected)
    assert ok is (change is None)


def test_unbound_probe_and_network_failure(monkeypatch):
    assert not resident.check_health(resident.health_url())[0]
    class Opener:
        def open(self, *a, **k): raise TimeoutError()
    monkeypatch.setattr(resident.urllib.request, "build_opener", lambda *a: Opener())
    assert not resident.check_health(resident.health_url(), expected=_observation())[0]


def test_process_changes_during_probe(monkeypatch, tmp_path):
    seq = iter([_observation(), _observation(created=2)])
    monkeypatch.setattr(resident, "observe_console", lambda *a: next(seq))
    monkeypatch.setattr(resident, "check_health", lambda *a, **k: (True, {}))
    assert resident._probe(tmp_path, "fixture", 18787)[0] is False


@pytest.mark.skipif(sys.platform != "win32" or os.environ.get("EMH_B2_DISPOSABLE_TASK_TEST") != "1",
                    reason="Explicit isolated Windows Task validation only")
def test_disposable_windows_task_actual_carrier(world, tmp_path, monkeypatch):
    """Real pythonw Task, demand-start, PID/listener identity, IgnoreNew; no production names."""
    import socket
    from console_runtime.windows_installation import Scheduler, current_sid, listener_pids
    name = "EMH-B2-DISPOSABLE-" + uuid.uuid4().hex
    scheduler = Scheduler()
    assert scheduler.task(name) is None
    run = tmp_path / "run"
    run.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port not in (8787, 8790)
    executable = Path(sys.base_prefix) / "pythonw.exe"
    assert executable.is_file()
    definition = scheduler.service.NewTask(0)
    sid = current_sid()
    definition.Principal.UserId = sid
    definition.Principal.LogonType = 3
    definition.Settings.MultipleInstances = 2
    definition.Settings.Hidden = True
    definition.Settings.ExecutionTimeLimit = "PT0S"
    action = definition.Actions.Create(0)
    action.Path = str(executable)
    action.WorkingDirectory = str(CONSOLE_DIR)
    action.Arguments = subprocess.list2cmdline([
        "-m", "console_runtime.server", "--runtime-site-packages",
        str(Path(sys.prefix) / "Lib/site-packages"), "--host", "127.0.0.1",
        "--port", str(port), "--canonical-root", str(world["data_dir"]),
        "--run-dir", str(run), "--readmodel-dir", str(tmp_path / "readmodel"), "--no-static"])
    task = scheduler.folder.RegisterTaskDefinition(name, definition, 2, sid, None, 3)
    try:
        assert resident.observe_console(run, name, port)["status"] == "ABSENT"
        result = resident.watchdog_check_once(run, name, port=port)
        assert result == "new_instance_ready", resident.observe_console(run, name, port)
        observed = resident.observe_console(run, name, port)
        assert observed["status"] == "MATCH" and observed["listener_owned"]
        assert resident.check_health(resident.health_url(port), expected=observed)[0]
        # The actual GUI-subsystem carrier must also start/finish the isolated
        # deep-health child; source pytest alone cannot prove this entry path.
        import httpx
        with httpx.Client(timeout=8, trust_env=False) as client:
            full = client.get("http://127.0.0.1:%d/api/health" % port)
            assert full.status_code == 200 and full.json()["canonical"]["sequence"] > 0
        assert resident.observe_console(run, name, port + 1)["status"] == "WRONG"
        before = observed["identity"]
        pid_path = run / "console.pid"
        saved_pid = pid_path.read_bytes()
        try:
            pid_path.write_text(str(os.getpid()), encoding="ascii")
            assert resident.observe_console(run, name, port)["status"] == "WRONG"
            assert resident.watchdog_check_once(run, name, port=port) == "target_unknown"
        finally:
            pid_path.write_bytes(saved_pid)
        original_probe = resident._probe
        first = [True]
        def transient(*args, **kwargs):
            if first.pop() if first else False:
                return False, observed, {"error": "injected transient timeout"}
            return original_probe(*args, **kwargs)
        monkeypatch.setattr(resident, "_probe", transient)
        assert resident.watchdog_check_once(run, name, port=port, backoff_seconds=0) == "original_instance_recovered"
        after = resident.observe_console(run, name, port)
        assert after["identity"] == before
        assert int(task.LastTaskResult) & 0xffffffff == 0x800710E0
        state = json.loads((run / resident.STATE_FILE).read_text())
        assert state["last_scheduler_result"] == 0x800710E0
        assert state["confirmed_start_count"] == 1
        assert state["confirmed_restart_count"] == 0
        assert state["start_request_count"] == 2
        print("DISPOSABLE_TASK_BOUND", name, "same_pid", before["pid"], "IgnoreNew", hex(after["scheduler_result"]))
    finally:
        assert name.startswith("EMH-B2-DISPOSABLE-")
        task.Stop(0)
        deadline = time.monotonic() + 5
        # Scheduler's Ready transition can precede kernel listener teardown.
        while (int(task.State) == 4 or listener_pids(port)) and time.monotonic() < deadline:
            time.sleep(.05)
        assert int(task.State) != 4
        assert not listener_pids(port)
        scheduler.folder.DeleteTask(name, 0)
        assert scheduler.task(name) is None


# ---------------------------------------------------------------------------
# RW6/RW7：静态契约（脚本文本审查；不执行安装/卸载，避免污染系统任务）
# ---------------------------------------------------------------------------
def test_RW6_registration_and_loopback_contract_static():
    install = (CONSOLE_DIR / "install_emh_autostart.ps1").read_text(
        encoding="utf-8")
    start = (CONSOLE_DIR / "start_emh_console.ps1").read_text(
        encoding="utf-8")
    # 登录触发 + 每 5 分钟 watchdog
    assert "LogonTrigger" in install and "UserId" in install
    assert "PT5M" in install
    # 登录任务与 Watchdog 均直接使用 base pythonw，任务本身 Hidden。
    autostart_xml = install.split('$autostartXml = @"', 1)[1].split('"@', 1)[0]
    assert "<Hidden>true</Hidden>" in autostart_xml
    assert "<Command>$RuntimePythonwXml</Command>" in autostart_xml
    assert "-m console_runtime.server" in install
    assert "--host 127.0.0.1" in install
    for forbidden in ("powershell.exe", "cmd.exe", "python.exe"):
        assert forbidden not in autostart_xml.lower()
    watchdog_xml = install.split('$watchdogXml = @"', 1)[1].split('"@', 1)[0]
    assert "<Hidden>true</Hidden>" in watchdog_xml
    # 两个 action 共用 sys.base_prefix 下的真 pythonw.exe；
    # venv 依赖只通过显式 site-packages 引导，不得经 console launcher。
    assert "sys.base_prefix" in install
    assert '$PythonPrefixes = ConvertFrom-Json -InputObject (' in install
    assert '$PythonPrefixes = @(ConvertFrom-Json' not in install
    assert '$RuntimePythonwCandidate = Join-Path $BasePrefix "pythonw.exe"' in install
    assert '$WatchdogPythonw = $RuntimePythonw' in install
    assert r'Join-Path $RuntimePrefix "Lib\site-packages"' in install
    assert '--runtime-site-packages' in install
    assert "__import__('site').addsitedir(__import__('sys').argv[1])" in install
    assert '(Split-Path -Parent $PythonExe) "pythonw.exe"' not in install
    probe_block = install.split('$RuntimePythonw = $RuntimePythonwItem.FullName', 1)[
        1].split('$AutostartSiteArgs =', 1)[0]
    assert 'Start-Process -FilePath $RuntimePythonw' in probe_block
    assert '-WindowStyle Hidden -Wait -PassThru' in probe_block
    assert '$PythonwProbe.ExitCode -ne 0' in probe_block
    assert '& $RuntimePythonw -c' not in probe_block
    assert '$LASTEXITCODE' not in probe_block
    assert "<Command>$WatchdogPythonwXml</Command>" in watchdog_xml
    assert "<Arguments>$WatchdogArgumentsXml</Arguments>" in watchdog_xml
    assert 'console_runtime\\resident.py' in install
    assert '--console-dir' in install
    assert '--autostart-task "EMH-Console-Autostart"' in install
    for forbidden in ("powershell.exe", "cmd.exe", "python.exe"):
        assert forbidden not in watchdog_xml.lower()
    resident_source = (CONSOLE_DIR / "console_runtime" / "resident.py").read_text(
        encoding="utf-8")
    assert '["schtasks.exe", "/Run", "/TN", str(task_name)]' in resident_source
    assert "CREATE_NO_WINDOW" in resident_source
    assert "powershell.exe" not in resident_source.lower()
    # loopback：start 脚本 URL 固定 127.0.0.1，全链路无 0.0.0.0
    assert "http://127.0.0.1:$Port" in start
    assert "0.0.0.0" not in start
    assert "0.0.0.0" not in install
    assert resident.health_url(8787) == "http://127.0.0.1:8787/api/ready"
    # duplicate start protection：start 脚本端口占用检查（复用现有实例）
    assert "Get-NetTCPConnection" in start
    assert "复用现有实例" in start


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 contract")
def test_RW10_powershell51_prefix_json_remains_two_items():
    """PS 5.1 must not wrap ConvertFrom-Json's Object[] in another array."""
    script = (
        "$p=ConvertFrom-Json -InputObject "
        "'[\"C:\\\\base\",\"C:\\\\runtime\"]';"
        "if($p.Count -ne 2){exit 17};"
        "if([string]$p[0] -ne 'C:\\base'){exit 18};"
        "if([string]$p[1] -ne 'C:\\runtime'){exit 19}"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", script],
        check=False, capture_output=True, text=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stderr


def test_RW7_uninstall_reversibility_static():
    uninstall = (CONSOLE_DIR / "uninstall_emh_autostart.ps1").read_text(
        encoding="utf-8")
    assert "/Delete" in uninstall
    assert "EMH-Console-Autostart" in uninstall
    assert "EMH-Console-Watchdog" in uninstall
    # 卸载只移除 resident 机制文件，绝不触碰 canonical/记忆数据
    removals = [ln.strip() for ln in uninstall.splitlines()
                if ln.strip().startswith("Remove-Item")]
    assert len(removals) == 2
    assert all("resident" in r for r in removals)


# ---------------------------------------------------------------------------
# RW8：Canonical Zero-Side-Effect（watchdog 不触碰数据目录）
# ---------------------------------------------------------------------------
def test_RW8_canonical_zero_side_effect(tmp_path, monkeypatch):
    data = tmp_path / "canonical"
    data.mkdir()
    (data / "events.jsonl").write_bytes(b"fixture")
    before = {p.name: p.read_bytes() for p in data.iterdir()}
    _scenario(monkeypatch, _observation(), _observation())
    resident.watchdog_check_once(tmp_path / "run", now=2000, recovery_wait_seconds=.01)
    assert before == {p.name: p.read_bytes() for p in data.iterdir()}
