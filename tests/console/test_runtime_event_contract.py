"""Runtime Event Contract V0.1 契约校验测试（GOAL-EMH-NMF-1 Package A）。

覆盖：白名单完整性 / required 字段 / fail closed（未知 event_type、
未知 source_type、未知字段、非法时间戳、空 summary、optional 类型错误）。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime.runtime_events.contract import (  # noqa: E402
    EVENT_TYPES, EVENT_TYPES_SET, RUNTIME_EVENT_CONTRACT_ID,
    RUNTIME_EVENT_VERSION, SOURCE_TYPES, SOURCE_TYPES_SET,
    RuntimeEventError, validate_event)

T0 = "2026-08-12T00:00:00.000Z"


def valid_event(**overrides):
    event = {
        "runtime_event_version": RUNTIME_EVENT_VERSION,
        "event_type": "TASK_STARTED",
        "source_type": "MACHINE_GENERATED",
        "occurred_at": T0,
        "summary": "valid synthetic event",
    }
    event.update(overrides)
    return event


def test_contract_id_and_version():
    assert RUNTIME_EVENT_CONTRACT_ID == "EMH_RUNTIME_EVENT_V0_1"
    assert RUNTIME_EVENT_VERSION == "0.1"


def test_event_type_whitelist_complete():
    """任务卡 §5 首版 domain event types 必须全部在白名单。"""
    expected = {
        "TASK_STARTED", "TASK_BLOCKED", "TASK_RESUMED",
        "SCOPE_CHANGE_REQUESTED", "SCOPE_CHANGED",
        "TASK_COMPLETED",
        "READONLY_VERDICT", "REDTEAM_VERDICT",
        "DECISION",
        "BASELINE_VERIFIED", "WORKTREE_VERIFIED",
        "GIT_CLOSEOUT",
        "GOAL_CLOSED", "GOAL_REOPENED",
    }
    assert expected == set(EVENT_TYPES)
    assert len(EVENT_TYPES) == len(expected), "白名单不得重复"


def test_source_classification_four_classes():
    assert set(SOURCE_TYPES) == {
        "MACHINE_GENERATED", "AGENT_REPORTED", "HUMAN_RULING", "DERIVED"}
    assert set(SOURCE_TYPES) == SOURCE_TYPES_SET


def test_valid_event_passes():
    event = valid_event()
    assert validate_event(event) is event


def test_valid_event_with_all_optional_fields():
    event = valid_event(
        project_id="synthetic-project", room_id="room:synthetic",
        goal_id="GOAL-SYNTHETIC-1", task_id="TASK-SYNTHETIC-1",
        actor="emh-fixture", source_ref="synthetic://x/1",
        evidence_refs=["synthetic://x/evidence-1"],
        metadata={"fixture": True})
    assert validate_event(event) is event


@pytest.mark.parametrize("event_type", [
    "TASK_FINISHED", "GOAL_COMPLETED", "SUPERSEDE", "", None])
def test_unknown_event_type_fail_closed(event_type):
    with pytest.raises(RuntimeEventError, match="未知 event_type"):
        validate_event(valid_event(event_type=event_type))


@pytest.mark.parametrize("source_type", [
    "AI_GENERATED", "AGENT", "HUMAN", "SYSTEM", "", None])
def test_unknown_source_type_fail_closed(source_type):
    with pytest.raises(RuntimeEventError, match="未知 source_type"):
        validate_event(valid_event(source_type=source_type))


@pytest.mark.parametrize("field", [
    "runtime_event_version", "event_type", "source_type",
    "occurred_at", "summary"])
def test_missing_required_field_fail_closed(field):
    event = valid_event()
    del event[field]
    with pytest.raises(RuntimeEventError, match="缺 required 字段"):
        validate_event(event)


def test_unknown_field_fail_closed():
    event = valid_event(supersedes="MEM-XXX")  # supersedes 不得作为普通字段
    with pytest.raises(RuntimeEventError, match="未知字段"):
        validate_event(event)


@pytest.mark.parametrize("occurred_at", [
    "not-a-timestamp", "2026-13-45T99:00:00.000Z", 12345, None, ""])
def test_invalid_occurred_at_fail_closed(occurred_at):
    with pytest.raises(RuntimeEventError, match="occurred_at"):
        validate_event(valid_event(occurred_at=occurred_at))


@pytest.mark.parametrize("summary", ["", "   ", "\t\n", None, 42])
def test_empty_summary_fail_closed(summary):
    with pytest.raises(RuntimeEventError, match="summary"):
        validate_event(valid_event(summary=summary))


@pytest.mark.parametrize("field", ["project_id", "goal_id", "task_id",
                                   "actor", "source_ref"])
def test_optional_string_field_type_fail_closed(field):
    with pytest.raises(RuntimeEventError):
        validate_event(valid_event(**{field: 42}))


def test_optional_empty_string_fail_closed():
    with pytest.raises(RuntimeEventError):
        validate_event(valid_event(goal_id=""))


def test_evidence_refs_must_be_string_list():
    with pytest.raises(RuntimeEventError):
        validate_event(valid_event(evidence_refs=["ok", 42]))
    with pytest.raises(RuntimeEventError):
        validate_event(valid_event(evidence_refs="synthetic://x"))


def test_metadata_must_be_object():
    with pytest.raises(RuntimeEventError):
        validate_event(valid_event(metadata=["not", "dict"]))


def test_wrong_version_fail_closed():
    with pytest.raises(RuntimeEventError, match="runtime_event_version"):
        validate_event(valid_event(runtime_event_version="0.2"))


def test_non_dict_fail_closed():
    with pytest.raises(RuntimeEventError):
        validate_event(["not", "a", "dict"])


@pytest.mark.parametrize("field,value", [
    ("runtime_event_version", ["0.1"]),
    ("event_type", ["TASK_STARTED"]),
    ("source_type", {"MACHINE_GENERATED": True}),
])
def test_unhashable_enum_values_raise_only_runtime_event_error(field, value):
    with pytest.raises(RuntimeEventError):
        validate_event(valid_event(**{field: value}))


def test_non_string_top_level_key_raise_only_runtime_event_error():
    event = valid_event()
    event[1] = "hostile"
    with pytest.raises(RuntimeEventError) as caught:
        validate_event(event)
    assert caught.value.error_code == "INVALID_FIELD_TYPE"
