import json
import sys
from pathlib import Path

import pytest


WORKSPACE = Path(__file__).resolve().parents[2]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))
if str(WORKSPACE / "console") not in sys.path:
    sys.path.insert(0, str(WORKSPACE / "console"))

from console_runtime.receipt_schema import (  # noqa: E402
    RECEIPT_VERSION, ReceiptValidationError, normalize_receipt,
)


def receipt():
    return {
        "receipt_version": RECEIPT_VERSION,
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-1",
        "task_id": "TASK-1",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": None, "starting_state": {"status": "OPEN"}},
        "outcome": {"result": "PASS", "resulting_state": {"status": "DONE"}},
        "facts": [{"new_business_field": {"arbitrary": "accepted"}}],
        "decisions": [], "friction": [], "verification": [],
        "unresolved": [], "next_actions": [], "constraints": [],
        "evidence": [],
        "git": {"before": None, "after": None},
    }


def test_contract_is_content_addressed_and_object_order_invariant():
    first, first_digest = normalize_receipt(receipt())
    reordered = json.loads(json.dumps(receipt(), sort_keys=True))
    second, second_digest = normalize_receipt(reordered)
    assert first_digest == second_digest
    assert first == second
    assert first["receipt_id"] == "EFR-" + first_digest[:32].upper()


def test_unknown_business_content_does_not_require_core_field_changes():
    normalized, _digest = normalize_receipt(receipt())
    assert normalized["facts"][0]["new_business_field"]["arbitrary"] == "accepted"


@pytest.mark.parametrize("field", ["room_id", "canonical_room_id"])
def test_caller_cannot_select_room(field):
    value = receipt()
    value[field] = "ROOM-FORGED"
    with pytest.raises(ReceiptValidationError) as error:
        normalize_receipt(value)
    assert error.value.code == "CALLER_ROOM_FORBIDDEN"


def test_read_only_reviewer_cannot_claim_git_state():
    value = receipt()
    value["actor_role"] = "READ_ONLY_REVIEWER"
    value["receipt_type"] = "READ_ONLY_REVIEW"
    value["outcome"]["result"] = "BLOCKED"
    value["git"]["after"] = {"head": "a" * 40}
    with pytest.raises(ReceiptValidationError) as error:
        normalize_receipt(value)
    assert error.value.code == "ROLE_GIT_CONFLICT"


def test_design_receipt_without_git_is_valid():
    value = receipt()
    value["actor_role"] = "DESIGNER"
    value["receipt_type"] = "ARCHITECTURE_DESIGN"
    value["decisions"] = [{"decision": "Use one shared gateway"}]
    normalized, _digest = normalize_receipt(value)
    assert normalized["git"] == {"before": None, "after": None}


def test_old_or_unknown_version_is_deterministically_rejected():
    value = receipt()
    value["receipt_version"] = "EMH_ENGINEERING_FACT_RECEIPT_V0"
    with pytest.raises(ReceiptValidationError) as error:
        normalize_receipt(value)
    assert error.value.code == "UNSUPPORTED_RECEIPT_VERSION"


def test_docs_publish_contract_frontdoor_and_no_path_c():
    contract = (WORKSPACE / "docs" / "contracts" /
                "ENGINEERING_FACT_RECEIPT_V1.md").read_text(encoding="utf-8")
    protocol = (WORKSPACE / "docs" / "contracts" /
                "EMH_SUBMISSION_PROTOCOL_V1.md").read_text(encoding="utf-8")
    frontdoor = (WORKSPACE / "docs" /
                 "EMH_EXECUTOR_FRONTDOOR_V1.md").read_text(encoding="utf-8")
    field_guide = (WORKSPACE / "docs" / "contracts" /
                   "ENGINEERING_FACT_RECEIPT_FIELD_GUIDE_V1.md").read_text(
                       encoding="utf-8")
    assert RECEIPT_VERSION in contract
    assert "emh_submit_engineering_receipt" in protocol
    assert "禁止路径 C" in protocol
    assert "不得提交或伪造 `room_id`" in frontdoor
    assert "validate-receipt --file" in frontdoor
    assert "SUBMISSION_TIME_HEAD_GUARD" in contract
    assert "HISTORICAL_GIT_EVIDENCE" in contract
    assert "Do not copy a historical evidence commit into `git.after.head`." \
        in frontdoor
    assert "历史事实发生于 commit X" in field_guide
