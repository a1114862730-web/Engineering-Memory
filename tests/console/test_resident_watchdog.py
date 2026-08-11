"""Resident Runtime watchdog targeted tests（GOAL-EMH-10 §16-§27 增补）。

覆盖 §27 清单：
- RW1 watchdog healthy -> no-op（不触发 restart、不写 state）
- RW2 watchdog failure -> 单次 restart（bounded recovery 成功路径）
- RW3 backoff：重启窗口内跳过（禁止快速重启循环）
- RW4 restart 失败 -> restart_failed + failure_count 可见性
- RW5 health contract 字段判定（缺 sequence / sqlite ERROR / fts ERROR / 网络异常）
- RW6 静态契约：Task registration（LogonTrigger/PT5M/pythonw/Hidden/loopback）
  + duplicate start protection（start 脚本端口占用检查）
- RW7 静态契约：uninstall 可逆性（/Delete + 只移除 resident 机制文件）
- RW8 canonical zero-side-effect：watchdog 只写 run_dir，data_dir 字节级零触碰
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime import resident  # noqa: E402

CONSOLE_DIR = Path(__file__).resolve().parents[2] / "console"


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _fake_health(ok, report=None):
    def _check(url, timeout=3):
        return ok, report if report is not None else {}
    return _check


# ---------------------------------------------------------------------------
# RW1-RW4：watchdog 判定逻辑（monkeypatch health + restart，不触真实服务）
# ---------------------------------------------------------------------------
def test_RW1_healthy_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(resident, "check_health", _fake_health(True, {
        "canonical": {"sequence": 49},
        "sqlite": "CURRENT_AT_CHECKPOINT", "fts": "CURRENT_AT_PROJECTION"}))
    calls = []
    monkeypatch.setattr(resident, "restart_runtime",
                        lambda s, timeout=90: calls.append(str(s)) or 0)
    start = tmp_path / "start_emh_console.ps1"
    start.write_text("# stub", encoding="utf-8")
    action = resident.watchdog_check_once(tmp_path, start)
    assert action == "healthy"
    assert calls == []
    assert not (tmp_path / resident.STATE_FILE).exists()
    log = (tmp_path / resident.LOG_FILE).read_text(encoding="utf-8")
    assert "HEALTHY sequence=49" in log


def test_RW2_restart_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(resident, "check_health",
                        _fake_health(False, {"error": "conn refused"}))
    calls = []
    monkeypatch.setattr(resident, "restart_runtime",
                        lambda s, timeout=90: calls.append(str(s)) or 0)
    start = tmp_path / "start_emh_console.ps1"
    start.write_text("# stub", encoding="utf-8")
    action = resident.watchdog_check_once(tmp_path, start, now=2000.0)
    assert action == "restarted"
    assert calls == [str(start)]
    state = json.loads((tmp_path / resident.STATE_FILE)
                       .read_text(encoding="utf-8"))
    assert state["last_restart_at"] == 2000.0
    assert state["restart_count"] == 1


def test_RW3_backoff_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(resident, "check_health",
                        _fake_health(False, {"error": "conn refused"}))
    calls = []
    monkeypatch.setattr(resident, "restart_runtime",
                        lambda s, timeout=90: calls.append(1) or 0)
    start = tmp_path / "start_emh_console.ps1"
    start.write_text("# stub", encoding="utf-8")
    (tmp_path / resident.STATE_FILE).write_text(
        json.dumps({"last_restart_at": 1000.0}), encoding="utf-8")
    # 距上次重启仅 60s（< 10min backoff）-> 跳过，不触发 restart
    action = resident.watchdog_check_once(tmp_path, start, now=1060.0)
    assert action == "skipped_backoff"
    assert calls == []
    log = (tmp_path / resident.LOG_FILE).read_text(encoding="utf-8")
    assert "SKIPPED_BACKOFF" in log


def test_RW4_restart_failed_visibility(tmp_path, monkeypatch):
    monkeypatch.setattr(resident, "check_health",
                        _fake_health(False, {"error": "boom"}))
    monkeypatch.setattr(resident, "restart_runtime",
                        lambda s, timeout=90: 1)
    start = tmp_path / "start_emh_console.ps1"
    start.write_text("# stub", encoding="utf-8")
    action = resident.watchdog_check_once(tmp_path, start, now=3000.0)
    assert action == "restart_failed"
    state = json.loads((tmp_path / resident.STATE_FILE)
                       .read_text(encoding="utf-8"))
    assert state["failure_count"] == 1
    log = (tmp_path / resident.LOG_FILE).read_text(encoding="utf-8")
    assert "RESTART_FAILED" in log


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
def test_RW5_health_contract_fields(monkeypatch):
    class _FakeResp:
        status = 200

        def __init__(self, body):
            self._body = body

        def read(self):
            return json.dumps(self._body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def with_body(body):
        monkeypatch.setattr(resident.urllib.request, "urlopen",
                            lambda url, timeout=3: _FakeResp(body))
        return resident.check_health("http://127.0.0.1:8787/api/health")

    ok, report = with_body({"canonical": {"sequence": 49},
                            "sqlite": "CURRENT_AT_CHECKPOINT",
                            "fts": "CURRENT_AT_PROJECTION"})
    assert ok is True
    # 缺 sequence -> 不健康
    assert with_body({"canonical": {}, "sqlite": "OK", "fts": "OK"})[0] is False
    # sqlite ERROR -> 不健康
    assert with_body({"canonical": {"sequence": 49},
                      "sqlite": "ERROR: x", "fts": "OK"})[0] is False
    # fts ERROR（dict 形态）-> 不健康
    assert with_body({"canonical": {"sequence": 49}, "sqlite": "OK",
                      "fts": {"health": "ERROR"}})[0] is False
    # 网络异常 -> fail-closed
    def boom(url, timeout=3):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(resident.urllib.request, "urlopen", boom)
    assert resident.check_health("http://127.0.0.1:1/api/health")[0] is False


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
    assert resident.health_url(8787) == "http://127.0.0.1:8787/api/health"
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
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "events.jsonl").write_text(
        '{"sequence": 49}\n', encoding="utf-8")
    (data_dir / "checkpoint_head.json").write_text(
        '{"revision": "journal:x"}\n', encoding="utf-8")
    before = {str(p.relative_to(data_dir)): p.read_bytes()
              for p in data_dir.rglob("*") if p.is_file()}

    monkeypatch.setattr(resident, "check_health",
                        _fake_health(False, {"error": "boom"}))
    monkeypatch.setattr(resident, "restart_runtime",
                        lambda s, timeout=90: 1)
    start = tmp_path / "start_emh_console.ps1"
    start.write_text("# stub", encoding="utf-8")
    run_dir = tmp_path / "run"
    action = resident.watchdog_check_once(run_dir, start, now=4000.0)
    assert action == "restart_failed"

    after = {str(p.relative_to(data_dir)): p.read_bytes()
             for p in data_dir.rglob("*") if p.is_file()}
    assert before == after  # 数据目录字节级零触碰
    # watchdog 只写 run 目录机械状态
    assert (run_dir / resident.STATE_FILE).exists()
    assert (run_dir / resident.LOG_FILE).exists()
    assert (run_dir / resident.STATE_FILE).read_text(encoding="utf-8")  # 非空
