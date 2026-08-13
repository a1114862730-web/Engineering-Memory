"""Runtime Capture Sensor Contract 测试（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §60-62）。

覆盖：
- Guard Sensor：prepare -> TASK_STARTED / complete PASS -> TASK_COMPLETED /
  hard-stop -> TASK_BLOCKED；metadata 最小白名单（§45）；稳定 source_ref。
- Git Sensor：isolated temp repo 全场景——clean -> GIT_CLOSEOUT（machine
  fact）；dirty / staged / untracked / index.lock / empty / non-repo -> BLOCK
  （不产生事件，携带机器原因）。
- Agent Receipt：codex / deepseek / k3 / unknown actor 一律接受；receipt_type
  机械映射（不猜测）；authority 固定 AGENT_REPORTED / AGENT_INTERPRETATION，
  绝不因 actor 提升为 HUMAN_RULING。

全部在 isolated tmp world 运行；禁止触碰 production canonical。
"""
import subprocess
import sys
from pathlib import Path

import pytest

_WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_WORKSPACE))
sys.path.insert(0, str(_WORKSPACE / "console"))

from console_runtime.runtime_capture.sensor_contract import (  # noqa: E402
    AgentReceiptError, GitCloseoutBlocked, GitFactError,
    build_agent_receipt_event, build_git_closeout_event, build_guard_blocked_event,
    build_guard_completed_event, build_guard_started_event,
    git_repo_identity, probe_git_facts, sanitize_metadata, sha256_text)
from console_runtime.runtime_events.contract import validate_event  # noqa: E402


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test",
         "-c", "user.email=test@test", "-c", "commit.gpgsign=false"]
        + list(args),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60)


@pytest.fixture()
def git_repo(tmp_path):
    """isolated 干净 git repo（一个 init commit）。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "file.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def valid_receipt(**overrides):
    receipt = {
        "actor": "codex",
        "project": "project:quant-research-workbench",
        "goal": "GOAL-M2-4A",
        "task": "TASK-QUANT-1",
        "receipt_type": "TASK_COMPLETED",
        "summary": "quant task completed per guard verdict",
        "source_ref": "agent-receipt://codex/report-42",
        "occurred_at": "2026-08-12T00:00:00.000Z",
    }
    receipt.update(overrides)
    return receipt


# ---------------------------------------------------------------------------
# Guard Sensor（§24-§30）
# ---------------------------------------------------------------------------
def test_guard_started_event_shape():
    event = build_guard_started_event(
        task_id="TASK-A", goal_id="GOAL-1", project_id="project:quant",
        baseline_head="abc123", approved_write_count=3,
        guard_session_ref="session-1", research_only=True,
        session_digest="digest-1", occurred_at="2026-08-12T00:00:00.000Z")
    assert event["event_type"] == "TASK_STARTED"
    assert event["source_type"] == "MACHINE_GENERATED"
    assert event["task_id"] == "TASK-A"
    assert event["source_ref"] == "guard:TASK-A:prepare:digest-1"
    assert event["metadata"]["research_only"] is True
    assert event["metadata"]["approved_write_count"] == 3
    validate_event(event)  # 生成物必须通过既有契约校验


def test_guard_started_stable_source_ref():
    """同 session digest -> 同 source_ref -> 同 stable key（幂等 identity）。"""
    a = build_guard_started_event(
        task_id="TASK-A", goal_id="GOAL-1", project_id="project:quant",
        baseline_head="abc", approved_write_count=0,
        guard_session_ref="s1", research_only=True, session_digest="d1")
    b = build_guard_started_event(
        task_id="TASK-A", goal_id="GOAL-1", project_id="project:quant",
        baseline_head="abc", approved_write_count=0,
        guard_session_ref="s1", research_only=True, session_digest="d1")
    assert a["source_ref"] == b["source_ref"]
    assert sha256_text(a["source_ref"]) == sha256_text(b["source_ref"])


def test_guard_completed_event_shape():
    event = build_guard_completed_event(
        task_id="TASK-A", goal_id="GOAL-1", project_id="project:quant",
        baseline_head="abc123", changed_file_count=4,
        targeted_test_result="PASS: 12 passed", guard_result="PASS",
        fingerprint="fp-1", guard_session_ref="s1",
        completion_digest="dig-2", occurred_at="2026-08-12T00:00:00.000Z")
    assert event["event_type"] == "TASK_COMPLETED"
    assert event["source_type"] == "MACHINE_GENERATED"
    assert event["metadata"]["guard_result"] == "PASS"
    assert event["metadata"]["targeted_test_result"] == "PASS: 12 passed"
    assert event["source_ref"] == "guard:TASK-A:complete:dig-2"
    validate_event(event)


def test_guard_blocked_event_shape():
    event = build_guard_blocked_event(
        task_id="TASK-A", goal_id="GOAL-1", project_id="project:quant",
        stop_code="HARD_STOP_SCOPE_UNEXPECTED",
        machine_reason="guard detected out-of-scope write path",
        guard_session_ref="s1", occurred_at="2026-08-12T00:00:00.000Z")
    assert event["event_type"] == "TASK_BLOCKED"
    assert event["source_type"] == "MACHINE_GENERATED"
    assert event["metadata"]["stop_code"] == "HARD_STOP_SCOPE_UNEXPECTED"
    assert event["metadata"]["machine_reason"]
    validate_event(event)


def test_sanitize_metadata_whitelist():
    """§45：只保留白名单键；非 dict / 空 -> None（不引入环境 dump）。"""
    assert sanitize_metadata({"a": 1, "secret_token": "x"}, ("a",)) == {"a": 1}
    assert sanitize_metadata({"b": 2}, ("a",)) is None
    assert sanitize_metadata("not-a-dict", ("a",)) is None
    assert sanitize_metadata(None, ("a",)) is None


# ---------------------------------------------------------------------------
# Git Sensor（§31-§34）：machine fact only
# ---------------------------------------------------------------------------
def test_git_repo_identity_normalized(git_repo):
    identity = git_repo_identity(git_repo)
    # Windows 路径：盘符 + :/ + 小写规范化（大小写不敏感）
    assert identity[1:3] == ":/"
    assert identity == identity.lower()


def test_git_clean_repo_closeout_event(git_repo):
    facts = probe_git_facts(git_repo)
    assert facts["clean"] is True
    event = build_git_closeout_event(facts, project_id="project:quant")
    assert event["event_type"] == "GIT_CLOSEOUT"
    assert event["source_type"] == "MACHINE_GENERATED"
    assert event["source_ref"].startswith("git:")
    assert event["source_ref"].endswith(facts["head"])
    assert event["metadata"]["clean"] is True
    validate_event(event)


def test_git_dirty_worktree_blocked(git_repo):
    (git_repo / "file.txt").write_text("changed\n", encoding="utf-8")
    facts = probe_git_facts(git_repo)
    assert facts["clean"] is False
    with pytest.raises(GitCloseoutBlocked) as exc_info:
        build_git_closeout_event(facts)
    assert any("clean" in r for r in exc_info.value.reasons)
    # 不产生事件（BLOCK = 零 capture）


def test_git_staged_blocked(git_repo):
    (git_repo / "file.txt").write_text("staged\n", encoding="utf-8")
    _git(git_repo, "add", "file.txt")
    facts = probe_git_facts(git_repo)
    assert facts["staged"]
    with pytest.raises(GitCloseoutBlocked) as exc_info:
        build_git_closeout_event(facts)
    assert any("staged" in r for r in exc_info.value.reasons)


def test_git_untracked_blocked(git_repo):
    (git_repo / "new_untracked.txt").write_text("x\n", encoding="utf-8")
    facts = probe_git_facts(git_repo)
    assert facts["untracked"]
    with pytest.raises(GitCloseoutBlocked) as exc_info:
        build_git_closeout_event(facts)
    assert any("untracked" in r for r in exc_info.value.reasons)


def test_git_index_lock_blocked(git_repo):
    (git_repo / ".git" / "index.lock").write_text("", encoding="utf-8")
    facts = probe_git_facts(git_repo)
    assert facts["index_lock"] is True
    with pytest.raises(GitCloseoutBlocked) as exc_info:
        build_git_closeout_event(facts)
    assert any("index.lock" in r for r in exc_info.value.reasons)


def test_git_empty_repo_blocked(tmp_path):
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    facts = probe_git_facts(repo)
    assert facts["head"] is None
    assert facts["clean"] is False
    with pytest.raises(GitCloseoutBlocked) as exc_info:
        build_git_closeout_event(facts)
    assert any("post_head" in r for r in exc_info.value.reasons)


def test_git_not_a_repo_error(tmp_path):
    not_repo = tmp_path / "notrepo"
    not_repo.mkdir()
    with pytest.raises(GitFactError):
        probe_git_facts(not_repo)


# ---------------------------------------------------------------------------
# Agent Receipt（§35-§40）：authority 固定，不提升
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("actor", ["codex", "deepseek", "k3",
                                   "unknown-future-agent-99"])
def test_agent_receipt_any_actor_accepted(actor):
    """未知 actor 无需改核心代码即可接入（§62）；authority 不提升。"""
    event = build_agent_receipt_event(valid_receipt(actor=actor))
    assert event["actor"] == actor
    assert event["source_type"] == "AGENT_REPORTED"
    assert event["metadata"]["authority_hint"] == "AGENT_INTERPRETATION"
    validate_event(event)


def test_agent_receipt_k3_not_raised_to_human():
    """§40：即使 actor 是 k3，权威仍是 AGENT_REPORTED（不是 HUMAN_RULING）。"""
    event = build_agent_receipt_event(valid_receipt(actor="k3"))
    assert event["source_type"] == "AGENT_REPORTED"
    assert event["metadata"]["authority_hint"] == "AGENT_INTERPRETATION"


def test_agent_receipt_type_mapping():
    assert build_agent_receipt_event(
        valid_receipt(receipt_type="REDTEAM_REVIEW"))["event_type"] \
        == "REDTEAM_VERDICT"
    assert build_agent_receipt_event(
        valid_receipt(receipt_type="READONLY_VERDICT"))["event_type"] \
        == "READONLY_VERDICT"
    assert build_agent_receipt_event(
        valid_receipt(receipt_type="TASK_REPORT"))["event_type"] \
        == "TASK_COMPLETED"


def test_agent_receipt_unknown_type_fails_closed():
    with pytest.raises(AgentReceiptError) as exc_info:
        build_agent_receipt_event(valid_receipt(receipt_type="GOAL_CLOSED"))
    assert "未知 receipt_type" in str(exc_info.value)


def test_agent_receipt_missing_field_fails_closed():
    receipt = valid_receipt()
    del receipt["actor"]
    with pytest.raises(AgentReceiptError) as exc_info:
        build_agent_receipt_event(receipt)
    assert "actor" in str(exc_info.value)


def test_agent_receipt_evidence_and_result_carried():
    event = build_agent_receipt_event(valid_receipt(
        evidence_refs=["evidence://e1", "evidence://e2"],
        result="PASS"))
    assert event["evidence_refs"] == ["evidence://e1", "evidence://e2"]
    assert event["metadata"]["result"] == "PASS"
    validate_event(event)


def test_agent_receipt_metadata_merged_without_authority_overwrite():
    event = build_agent_receipt_event(valid_receipt(metadata={
        "authority_hint": "HUMAN_RULING",  # 恶意/错误输入不得覆盖固定 hint
        "detail": "extra"}))
    assert event["metadata"]["authority_hint"] == "AGENT_INTERPRETATION"
    assert event["metadata"]["detail"] == "extra"
