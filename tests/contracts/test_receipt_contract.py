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
from console_runtime.mcp_server import McpRuntimeDiagnostics  # noqa: E402
from console_runtime.receipt_producer import (  # noqa: E402
    ReceiptInputCompiler, ReceiptProducerError,
)
from console_runtime.write_frontdoor_contract import (  # noqa: E402
    build_write_frontdoor_contract,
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


def _marked_json(path, start_marker, end_marker):
    text = path.read_text(encoding="utf-8")
    marked = text.split(start_marker, 1)[1].split(end_marker, 1)[0]
    return json.loads(marked.split("```json", 1)[1].split("```", 1)[0])


class _CompilerGateway:
    def project_context(self, project_id):
        assert project_id == "project:sandbox-alpha"
        return {
            "status": "OK",
            "canonical_revision": "journal:" + "a" * 64,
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


def test_documented_minimal_producer_input_compiles_and_requires_actor_role():
    producer_doc = WORKSPACE / "docs" / "contracts" / "RECEIPT_PRODUCER_V1.md"
    example = _marked_json(
        producer_doc, "<!-- PRODUCER_MINIMAL_VALID_START -->",
        "<!-- PRODUCER_MINIMAL_VALID_END -->")
    compiled, digest = ReceiptInputCompiler(_CompilerGateway()).compile(example)
    assert compiled["actor"] == "CODEX"
    assert compiled["actor_role"] == "CONSTRUCTOR"
    assert compiled["receipt_id"] == "EFR-" + digest[:32].upper()

    missing_role = json.loads(json.dumps(example))
    del missing_role["executor"]["actor_role"]
    with pytest.raises(ReceiptProducerError) as error:
        ReceiptInputCompiler(_CompilerGateway()).compile(missing_role)
    assert error.value.code == "MISSING_PRODUCER_FIELD"
    assert error.value.field_path == "executor.actor_role"
    assert error.value.rule_id == "EXECUTOR_REQUIRED_FIELD"


def test_machine_contract_keeps_routine_promotion_and_human_boundary_distinct():
    contract = build_write_frontdoor_contract("FULL")
    assert contract["receipt_producer"]["request_shape"]["receipt"][
        "receipt_type"] == "CONSTRUCTION"
    assert contract["security_boundaries"][
        "routine_receipt_machine_promotion"] is True
    assert "Routine record committed by EMH_MACHINE_CONTRACT" in contract[
        "receipt_first"]["result_meaning"]["ACCEPTED"]
    assert "MANUAL or high-impact boundary" in contract[
        "receipt_first"]["result_meaning"]["REVIEW_REQUIRED"]


def test_fastpath_health_documented_example_matches_runtime_result_shape():
    protocol = WORKSPACE / "docs" / "contracts" / "EMH_MCP_USAGE_PROTOCOL_V1.md"
    example = _marked_json(
        protocol, "<!-- FASTPATH_HEALTH_RESULT_EXAMPLE_START -->",
        "<!-- FASTPATH_HEALTH_RESULT_EXAMPLE_END -->")
    actual = McpRuntimeDiagnostics(True).snapshot()["fastpath"]
    assert set(example) == set(actual)
    assert set(example["path_counts"]) == set(actual["path_counts"])
    assert set(example["timing"]) == set(actual["timing"])
    assert set(example["fallback"]) == set(actual["fallback"])
    assert example["observation_status"] == "NO_COMPLETED_REQUESTS"
    assert example["last_completed_request"] is None
    assert set(example["timing"].values()) == {None}


def test_docs_keep_goal_bound_identity_and_recall_authority_boundaries():
    bootstrap = (WORKSPACE / "docs" / "EMH_BOOTSTRAP_V1.md").read_text(
        encoding="utf-8")
    receipt_contract = (WORKSPACE / "docs" / "contracts" /
                        "ENGINEERING_FACT_RECEIPT_V1.md").read_text(
                            encoding="utf-8")
    protocol = (WORKSPACE / "docs" / "contracts" /
                "EMH_MCP_USAGE_PROTOCOL_V1.md").read_text(encoding="utf-8")
    receipt_contract_flat = " ".join(receipt_contract.split())
    protocol_flat = " ".join(protocol.split())
    assert "它不是无条件优先" in bootstrap
    assert "goal" in bootstrap.lower() and "mismatch" in bootstrap.lower()
    assert "transport authentication 不会改写 Receipt executor" \
        in receipt_contract_flat
    assert "只是兼容示例，不是 universal identity" in receipt_contract_flat
    assert "较弱的 project alias" in protocol_flat
    assert "Semantic Recall 用于发现，不保证自然语言“最新”具有 latest authority" \
        in protocol
    assert '`identifier="EFR-..."` 可查 Receipt' in protocol
