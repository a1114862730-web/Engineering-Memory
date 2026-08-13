"""Red-Team Remediation 受控失败测试（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §28）。

覆盖（EMH 侧机器事实；hook 层 PowerShell 场景见 Quant
tests/test_memory_natural_wiring.py）：
- corrupt pending -> quarantine（UNPARSEABLE / INVALID_PENDING_CONTRACT）
- flush CLI exit code：全成功 -> 0；partial/permanent failure -> 2（§12）
- submit unavailable -> PENDING durable 保留（DURABLY_PENDING 语义）
- 绝对路径 guard ref -> SECRET_BLOCKED（证据：为何必须 opaque / repo-relative）
- opaque / repo-relative ref -> 零 secret-gate 冲突（§6/§7 整改验证）
- 空 goal/task（omit）-> contract 合法（trap 场景 fail-closed 基础，§8/§9）
- capture-git-closeout：BLOCKED -> exit 3；dry-run 成功 -> exit 0（§15/§16）

全部 isolated tmp world；CLI 级测试通过 monkeypatch _capture_bridge 注入
可控 submitter，不触碰真实 EMH 环境。
"""
import argparse
import json
import sys
from pathlib import Path

import pytest

_WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_WORKSPACE))
sys.path.insert(0, str(_WORKSPACE / "console"))

import emh as emh_mod  # noqa: E402
from console_runtime.runtime_capture.bridge import (  # noqa: E402
    RuntimeCaptureBridge)
from console_runtime.runtime_capture.outbox import (  # noqa: E402
    DurableOutbox, STATUS_ACKNOWLEDGED, STATUS_PENDING, STATUS_QUARANTINED)
from console_runtime.runtime_capture.sensor_contract import (  # noqa: E402
    build_guard_started_event)
from console_runtime.runtime_events.contract import (  # noqa: E402
    validate_event)
from console_runtime.runtime_events.dedup import stable_event_key  # noqa: E402


def valid_event(**overrides):
    event = {
        "runtime_event_version": "0.1",
        "event_type": "TASK_STARTED",
        "source_type": "MACHINE_GENERATED",
        "occurred_at": "2026-08-12T00:00:00.000Z",
        "summary": "synthetic task started",
        "project_id": "project:quant",
        "goal_id": "GOAL-REMED",
        "task_id": "TASK-REMED-1",
        "source_ref": "remed://bridge/unit-1",
    }
    event.update(overrides)
    return event


class OkSubmitter:
    def __init__(self):
        self.calls = 0

    def submit(self, event):
        self.calls += 1
        return {"accepted": True, "reason": "CANDIDATE_CREATED",
                "duplicate": False, "candidate_id": "c-1",
                "event_key": stable_event_key(event),
                "mapped_candidate_type": "X"}


class UnavailableSubmitter:
    def submit(self, event):
        raise RuntimeError("simulated intake outage")


@pytest.fixture()
def outbox(tmp_path):
    return DurableOutbox(str(tmp_path / "outbox"))


def _patch_bridge(monkeypatch, bridge):
    monkeypatch.setattr(emh_mod, "_capture_bridge", lambda: bridge)


# ---------------------------------------------------------------------------
# §10/§11：corrupt pending -> quarantine（status 诚实）
# ---------------------------------------------------------------------------
def test_invalid_pending_contract_quarantined(outbox):
    """合法 JSON 但缺 event 字段 -> INVALID_PENDING_CONTRACT quarantine。"""
    key = "broken-contract-file"
    outbox.pending_dir.mkdir(parents=True, exist_ok=True)
    (outbox.pending_dir / (key + ".json")).write_text(
        json.dumps({"schema_version": 1, "stable_event_key": key}),
        encoding="utf-8")
    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=OkSubmitter()).flush()
    quarantined = [r for r in result["results"]
                   if r["outbox_status"] == STATUS_QUARANTINED]
    assert len(quarantined) == 1
    assert "INVALID_PENDING_CONTRACT" in quarantined[0]["reason"]
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["quarantine_count"] == 1
    # Final Closure §2（P0）：contract-invalid pending（非 {event: dict} 结构）
    # 走 quarantine_unreadable -> unreadable-<stem>-<stamp>.json（sanitized
    # record：hash/size/白名单元数据，不复制 raw payload）
    sidecar = json.loads([
        p for p in outbox.quarantine_dir.glob("unreadable-*.json")
    ][0].read_text(encoding="utf-8"))
    assert sidecar["reason_code"] == "INVALID_PENDING_CONTRACT"
    assert "event" not in sidecar
    # unreadable 分支无安全上下文（未知内容不进入白名单），且不复制 payload
    assert sidecar["safe_context"] is None
    assert sidecar["source_filename"].startswith("pending/opaque-")
    assert sidecar["source_sha256"] != "" and sidecar["source_size"] > 0


# ---------------------------------------------------------------------------
# §12：capture-flush CLI exit code
# ---------------------------------------------------------------------------
def test_flush_empty_outbox_exit_zero(monkeypatch, tmp_path, capsys):
    """空队列（无 pending 可 flush）-> exit 0。"""
    _patch_bridge(monkeypatch, RuntimeCaptureBridge(
        outbox=DurableOutbox(str(tmp_path / "outbox")),
        submitter=OkSubmitter()))
    rc = emh_mod.cmd_capture_flush(argparse.Namespace())
    assert rc == 0
    output = json.loads(capsys.readouterr().out)
    assert output["flush_ok"] is True


def test_flush_all_acknowledged_exit_zero(monkeypatch, tmp_path, capsys):
    """全部成功投递 -> exit 0（§12：成功 flush 不得误报失败）。"""
    outbox = DurableOutbox(str(tmp_path / "outbox"))
    event = valid_event(source_ref="remed://flush/ok")
    outbox.persist_pending(event, stable_event_key(event))
    _patch_bridge(monkeypatch, RuntimeCaptureBridge(
        outbox=outbox, submitter=OkSubmitter()))
    rc = emh_mod.cmd_capture_flush(argparse.Namespace())
    assert rc == 0
    output = json.loads(capsys.readouterr().out)
    assert output["flush_ok"] is True
    assert output["results"][0]["outbox_status"] == STATUS_ACKNOWLEDGED


def test_flush_submit_unavailable_exit_two(monkeypatch, tmp_path, capsys):
    """submit 不可用 -> PENDING 保留（durable，不丢失）-> exit 2 显式 partial。"""
    outbox = DurableOutbox(str(tmp_path / "outbox"))
    event = valid_event(source_ref="remed://flush/unavailable")
    outbox.persist_pending(event, stable_event_key(event))
    _patch_bridge(monkeypatch, RuntimeCaptureBridge(
        outbox=outbox, submitter=UnavailableSubmitter()))
    rc = emh_mod.cmd_capture_flush(argparse.Namespace())
    assert rc == 2  # 非零：机器调用不得误判成功
    output = json.loads(capsys.readouterr().out)
    assert output["flush_ok"] is False
    assert output["results"][0]["outbox_status"] == STATUS_PENDING
    assert outbox.status()["pending_count"] == 1  # 事件未丢失


def test_flush_unreadable_quarantine_exit_two(monkeypatch, tmp_path, capsys):
    """永久失败（损坏 pending quarantine）-> exit 2。"""
    outbox = DurableOutbox(str(tmp_path / "outbox"))
    outbox.pending_dir.mkdir(parents=True, exist_ok=True)
    (outbox.pending_dir / "corrupt.json").write_text(
        "{broken", encoding="utf-8")
    _patch_bridge(monkeypatch, RuntimeCaptureBridge(
        outbox=outbox, submitter=OkSubmitter()))
    rc = emh_mod.cmd_capture_flush(argparse.Namespace())
    assert rc == 2
    output = json.loads(capsys.readouterr().out)
    assert output["flush_ok"] is False
    assert output["results"][0]["outbox_status"] == STATUS_QUARANTINED
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["quarantine_count"] == 1


# ---------------------------------------------------------------------------
# §6/§7：绝对路径 / opaque ref 与 secret gate 冲突
# ---------------------------------------------------------------------------
def test_absolute_path_guard_ref_secret_blocked(outbox):
    """证据：绝对 Windows 路径 guard_session_ref -> SECRET_BLOCKED（零持久化）。

    这正是 Sensor 必须规范化 ref 的原因（红队 §6）；修复在 hook 层
    （Resolve-GuardSessionRef），本测试固化冲突事实，防止回归。
    """
    event = build_guard_started_event(
        task_id="TASK-REMED-P", goal_id="GOAL-REMED",
        project_id="project:quant", baseline_head="abc123",
        approved_write_count=1,
        guard_session_ref="D:\\Users\\alice\\execution_guard\\runtime"
                           "\\TASK-REMED-P\\session.json",
        research_only=True, session_digest="d1",
        occurred_at="2026-08-12T00:00:00.000Z")
    result = RuntimeCaptureBridge(outbox=outbox,
                                  submitter=OkSubmitter()).capture(
                                      event, commit=True, submit=False)
    assert result["accepted"] is False
    assert result["outbox_status"] == "REJECT"
    assert "SECRET_BLOCKED" in result["reason"]
    assert outbox.status()["pending_count"] == 0  # 零 durable write


def test_opaque_and_relative_ref_no_secret_collision(outbox):
    """整改后形态：repo-relative 与 opaque:session:<sha256> 零 secret 冲突。"""
    bridge = RuntimeCaptureBridge(outbox=outbox, submitter=OkSubmitter())
    for ref in ("execution_guard/runtime/TASK-REMED-Q/session.json",
                "opaque:session:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"):
        event = build_guard_started_event(
            task_id="TASK-REMED-Q", goal_id="GOAL-REMED",
            project_id="project:quant", baseline_head="abc123",
            approved_write_count=1, guard_session_ref=ref,
            research_only=True, session_digest="d2",
            occurred_at="2026-08-12T00:00:00.000Z")
        result = bridge.capture(event, commit=True, submit=False)
        assert result["outbox_status"] == STATUS_PENDING  # OUTBOX_ONLY 成功
        assert "SECRET_BLOCKED" not in result["reason"]


def test_submit_unavailable_durably_pending(outbox):
    """submit 不可用 -> PENDING durable 保留（DURABLY_PENDING 语义，§3）。"""
    event = valid_event(source_ref="remed://bridge/durable")
    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=UnavailableSubmitter()).capture(
            event, commit=True)
    assert result["outbox_status"] == STATUS_PENDING
    assert "SUBMIT_FAILED" in result["reason"]
    assert outbox.status()["pending_count"] == 1
    assert len(outbox.load_pending()) == 1  # 事件 durable，未丢失


# ---------------------------------------------------------------------------
# §8/§9：empty context fail closed（contract 层基础）
# ---------------------------------------------------------------------------
def test_empty_goal_task_omitted_contract_valid():
    """goal_id / task_id 为空时 omit（不传字段）-> contract 合法。

    hooks trap 场景（session 尚未建立，goal 未知）据此 fail closed 而不
    触发参数绑定异常（红队 §8）。
    """
    event = {
        "runtime_event_version": "0.1",
        "event_type": "TASK_BLOCKED",
        "source_type": "MACHINE_GENERATED",
        "occurred_at": "2026-08-12T00:00:00.000Z",
        "summary": "guard trap blocked: early throw",
        "source_ref": "guard:TASK-REMED-T:block:digest",
        # 无 goal_id / task_id 字段
    }
    assert validate_event(event) is event


# ---------------------------------------------------------------------------
# §15/§16：capture-git-closeout generic sensor（CLI 语义）
# ---------------------------------------------------------------------------
def test_capture_git_closeout_blocked_exit_three(tmp_path, capsys):
    """worktree 非 clean -> 结构化 BLOCKED（exit 3），不产生事件。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t",
             "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
            + list(args), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)

    git("init", "-q", "-b", "main")
    (repo / "a.txt").write_text("x\n", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-q", "-m", "init")
    (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")  # 未提交

    rc = emh_mod.cmd_capture_git_closeout(argparse.Namespace(
        repo_root=str(repo), project_id=None, goal_id=None, task_id=None,
        commit=False, no_submit=True))
    assert rc == 3
    output = json.loads(capsys.readouterr().out)
    assert output["outbox_status"] == "BLOCKED"
    assert output["reason"] == "GIT_CLOSEOUT_BLOCKED"
    assert any("working tree 不 clean" in r for r in output["reasons"])


def test_capture_git_closeout_dry_run_clean_repo(tmp_path, capsys):
    """clean repo + dry-run -> 前置满足，capture 预测成功（exit 0，零写入）。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t",
             "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
            + list(args), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)

    git("init", "-q", "-b", "main")
    (repo / "a.txt").write_text("x\n", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-q", "-m", "init")

    rc = emh_mod.cmd_capture_git_closeout(argparse.Namespace(
        repo_root=str(repo), project_id="project:quant",
        goal_id="GOAL-REMED", task_id="TASK-REMED-G",
        commit=False, no_submit=True))
    assert rc == 0
    output = json.loads(capsys.readouterr().out)
    assert output["accepted"] is True
    assert output["event_type"] == "GIT_CLOSEOUT"
    assert output["dry_run"] is True
