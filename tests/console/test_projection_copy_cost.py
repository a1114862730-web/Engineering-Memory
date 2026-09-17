"""Differential and adversarial coverage for read-side snapshot copying."""
from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace

import pytest

from ingestion.adapters.agent_report import AgentReportAdapter
from ingestion.receipt import save_envelope
from runtime.jcs import canonical_json, jcs_sha256_hex
from runtime.writer_lock import WriterAlreadyActiveError
from console.console_runtime import candidate_store as store_module
from console.console_runtime import goal_ledger as ledger_module
from console.console_runtime.bootstrap import _ready_response
from console.console_runtime.candidate_store import CandidateStore, candidate_digest
from console.console_runtime.current_context_projection import build_current_context_projection
from console.console_runtime.goal_ledger import GoalLedgerStore
from console.console_runtime.goal_projection import GoalTreeProjection
from console.console_runtime.orchestrator import OrchestratorGateway, _ProjectionInputSnapshot
from console.console_runtime.receipt_schema import normalize_receipt

PROJECT = "project:engineering-memory"
GOAL = "GOAL-COPY-TEST"
REVISION = "journal:" + "a" * 64


def legacy_copy(value):
    return json.loads(canonical_json(value))


def new_copy(value):
    from console.console_runtime.json_snapshot import detach_json_snapshot
    return detach_json_snapshot(value)


def shape(value):
    """Include dict insertion order and exact builtin types in the oracle."""
    if isinstance(value, dict):
        return (type(value), [(shape(k), shape(v)) for k, v in value.items()])
    if isinstance(value, list):
        return (type(value), [shape(x) for x in value])
    return (type(value), value)


@pytest.mark.parametrize("value", [
    {"z": [None, True, False, 0, -(2**53 - 1), 2**53 - 1], "a": {"b": (1, 2)}},
    {"\ue000": "BMP", "\U00010000": "astral", "a": "汉字\\\"\b\f\n\r\t\x00"},
    [{"a": ["long receipt payload " * 10000]}, {"a": [1, 2, 3]}],
    {"value": "\ud800", "pair": "\ud800\udc00"},
])
def test_snapshot_preserves_json_values_types_order_and_digest(value):
    expected = legacy_copy(value)
    actual = new_copy(value)
    assert shape(actual) == shape(expected)
    assert canonical_json(actual) == canonical_json(expected)
    if "\ud800" not in repr(value):
        # Unicode surrogate values are compared above without an UTF-8 encoder.
        try:
            assert jcs_sha256_hex(actual) == jcs_sha256_hex(expected)
        except UnicodeEncodeError:
            assert any("\\ud800" in repr(x) for x in (actual, expected))


@pytest.mark.parametrize("bad", [1.0, float("nan"), float("inf"), 2**53,
                                -(2**53), {1: "key"}, b"bytes", {1, 2}, object()])
def test_snapshot_preserves_rejection_class_and_message(bad):
    with pytest.raises(Exception) as old:
        legacy_copy({"nested": [bad]})
    with pytest.raises(type(old.value)) as new:
        new_copy({"nested": [bad]})
    assert str(new.value) == str(old.value)


def test_snapshot_breaks_aliases_instead_of_memoizing_mutable_values():
    shared = {"resulting_state": {"blockers": [{"values": [1, None]}]}}
    actual = new_copy([shared, shared])
    actual[0]["resulting_state"]["blockers"][0]["values"].append("attack")
    assert actual[1] == shared
    assert actual[0] != shared
    assert actual[1] is not shared


def test_scalar_and_container_subclasses_keep_legacy_normalization():
    class Text(str):
        pass
    class Number(int):
        pass
    class Mapping(dict):
        pass
    class Sequence(list):
        pass
    value = Mapping({Text("key"): Sequence([Text("text"), Number(3), (1, 2)])})
    assert shape(new_copy(value)) == shape(legacy_copy(value))


@pytest.fixture
def history(tmp_path):
    run = tmp_path / "run"
    canonical = tmp_path / "canonical"
    run.mkdir()
    ledger = GoalLedgerStore(run, canonical)
    receipt, receipt_digest = normalize_receipt({
        "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
        "project_id": PROJECT, "goal_id": GOAL, "task_id": "TASK-COPY",
        "actor": "CODEX", "actor_role": "CONSTRUCTOR", "receipt_type": "TASK_COMPLETED",
        "baseline": {"revision": None, "starting_state": {}},
        "outcome": {"result": "PASS", "resulting_state": {
            "current_phase": "COPY_TEST", "latest_decision": "preserve facts",
            "next_action": {"action": "REVIEW", "nested": [None, {"x": [1]}]},
            "blockers": []}},
        "git": {"before": None, "after": None},
        "facts": [{"detail": "history payload " * 2000}], "decisions": [],
        "friction": [], "verification": [], "unresolved": [],
        "next_actions": [{"action": "REVIEW", "nested": [1, 2]}],
        "constraints": [], "evidence": [],
        "extensions": {"goal_node": {"version": "EMH_GOAL_NODE_V1",
            "root_goal_id": GOAL, "parent_goal_id": None, "relation_type": "ROOT"}},
    })
    result = AgentReportAdapter().read_source(
        canonical_json(receipt).encode(), agent_name="CODEX", report_id=receipt["receipt_id"],
        source_revision=receipt["receipt_id"], requested_room_id="ROOM-COPY",
        source_filename=receipt["receipt_id"] + ".json")
    envelope = result.to_envelope()
    envelope["source_revision"] = result.source_revision
    save_envelope(str(canonical / "ingestion"), envelope)
    candidate = {
        "candidate_id": "CAND-COPY", "candidate_type": "TASK_CLOSEOUT",
        "project_id": PROJECT, "room_id": "ROOM-COPY", "status": "APPROVED",
        "claim": canonical_json(receipt), "claim_domain": "ENGINEERING",
        "evidence": {"source_revision": receipt["receipt_id"], "nested": [1, {"a": [2]}]},
        "created_at": "2026-09-01T00:00:00Z", "prepared_at": "2026-09-01T00:01:00Z",
        "approved_at": "2026-09-01T00:02:00Z", "review_packet_digest": "b" * 64,
        "intake_source": {"fetch": {"report_id": receipt["receipt_id"], "ingestion_id": envelope["ingestion_id"]}},
        "canonical_refs": {"checkpoint_id": "CHK-COPY", "canonical_revision": REVISION,
                           "provenance_ids": ["PROV-A", "PROV-B"]},
        "envelope": envelope,
    }
    candidate["candidate_digest"] = candidate_digest(candidate)
    (run / "candidates.jsonl").write_text(canonical_json(candidate) + "\n", encoding="utf-8")
    for kind in ("RECEIPT_ACCEPTED", "CANDIDATE_READY", "CANDIDATE_APPROVED"):
        ledger.emit(kind, candidate=candidate, receipt=receipt)
    return ledger, CandidateStore(run / "candidates.jsonl"), receipt, receipt_digest


def test_store_all_isolation_filters_and_persistent_identity(history):
    ledger, store, receipt, receipt_digest = history
    before = ledger.candidates_path.read_bytes()
    expected = store.get("CAND-COPY")
    first, second = store.all(), store.all()
    assert first == second == [expected]
    assert shape(first) == shape(legacy_copy(first))
    first[0]["evidence"]["nested"][1]["a"].append("attack")
    first[0]["canonical_refs"]["provenance_ids"].clear()
    first[0]["envelope"]["payload"].clear()
    assert second == store.all() == [expected]
    # 直接读私有 `store._candidates` 是**基线既有缺陷**：`CandidateStore.__init__`
    # 自 `a22e576`（`dc0c34d` 之前）起不再调用 `_load()`，读表面改走
    # `_read_snapshot()`，因此 `_candidates` 恒为空，该断言必然 KeyError。
    # 在基线 `dc0c34d` 上已复现同样失败（见
    # .repair/correction1/CAND_COPY_BASELINE_COMPARISON.txt）。
    # 改用公共 API 表达**同一个不变量**：改写返回的快照不得影响存储。
    assert store.all() == [expected]
    assert store.get("CAND-COPY") == expected
    retained = store.all()
    retained[0]["evidence"]["nested"].append("before-next-load")
    assert store.all() == [expected]
    assert store.get("CAND-COPY") == expected
    assert candidate_digest(second[0]) == expected["candidate_digest"]
    assert normalize_receipt(receipt)[1] == receipt_digest
    assert store.all(status="REJECTED") == []
    assert store.all(candidate_type="DECISION") == []
    assert store.all(status="APPROVED", candidate_type="TASK_CLOSEOUT") == [expected]
    assert ledger.candidates_path.read_bytes() == before


def test_projection_input_event_and_repeat_call_isolation(history):
    ledger, store, _receipt, _digest = history
    before = ledger.candidates_path.read_bytes(), ledger.path.read_bytes()
    expected = ledger.projection_inputs(PROJECT)
    retained = ledger.projection_inputs(PROJECT)
    assert len(expected) == 3
    for row in retained:
        row["event"]["goal_id"] = "GOAL-ATTACK"
        row["receipt"]["outcome"]["resulting_state"]["next_action"]["nested"].append("attack")
        if row["candidate"]:
            row["candidate"]["canonical_refs"]["provenance_ids"].append("attack")
    assert ledger.projection_inputs(PROJECT) == expected
    rows = ledger.projection_inputs(PROJECT)
    rows[0]["receipt"]["next_actions"][0]["nested"].append("attack")
    assert rows[1]["receipt"] == expected[1]["receipt"]
    rows[1]["candidate"]["evidence"]["nested"].append("attack")
    assert rows[2]["candidate"] == expected[2]["candidate"]
    assert store.all() == [expected[1]["candidate"]]
    assert before == (ledger.candidates_path.read_bytes(), ledger.path.read_bytes())


@pytest.mark.parametrize("legacy", [True, False])
def test_parallel_readers_cannot_contaminate_store_or_each_other(history, monkeypatch, legacy):
    ledger, store, _receipt, _digest = history
    if legacy:
        monkeypatch.setattr(ledger_module, "detach_json_snapshot", legacy_copy)
        monkeypatch.setattr(store_module, "detach_json_snapshot", legacy_copy)
    expected = ledger.projection_inputs(PROJECT)
    candidate = store.get("CAND-COPY")
    def attack(_):
        reader = GoalLedgerStore(ledger.path.parent, ledger.canonical_root)
        try:
            rows = reader.projection_inputs(PROJECT)
        except WriterAlreadyActiveError:
            status = "EXISTING_BUSY_REJECTION"
        else:
            assert rows == expected
            rows[0]["receipt"]["outcome"]["resulting_state"]["blockers"].append({"attack": [1]})
            status = "ISOLATED"
        candidates = store.all()
        assert candidates == [candidate]
        candidates[0]["evidence"]["nested"].append("attack")
        return status
    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(attack, range(12)))
    assert "ISOLATED" in statuses
    assert set(statuses) <= {"ISOLATED", "EXISTING_BUSY_REJECTION"}
    assert ledger.projection_inputs(PROJECT) == expected
    assert store.all() == [candidate]


def consumer_outputs(records):
    projection = GoalTreeProjection(_ProjectionInputSnapshot(records))
    evidence = projection.goal_evidence(PROJECT, GOAL)
    exact = OrchestratorGateway._exact_goal_lookup_result(GOAL, evidence, limit=1)
    candidates = [row["candidate"] for row in records if row["candidate"]]
    receipts = {row["receipt"]["receipt_id"]: row["receipt"] for row in records if row["receipt"]}
    current = build_current_context_projection(
        recall={}, project_id=PROJECT, canonical_revision=REVISION,
        candidates=candidates, receipt_loader=lambda _, c: receipts[c["intake_source"]["fetch"]["report_id"]])
    return {"current": projection.goal_current(PROJECT),
            "history": projection.goal_history(PROJECT, GOAL), "evidence": evidence,
            "exact": exact, "context": current,
            "missing": projection.goal_evidence(PROJECT, "GOAL-ABSENT")}


@pytest.mark.parametrize("factor", [1, 2, 4])
def test_large_history_consumer_equivalence_and_no_input_mutation(history, factor):
    ledger, _store, _receipt, _digest = history
    records = ledger.projection_inputs(PROJECT)
    # Repeated references are deliberate: legacy round-trip breaks every alias.
    large = records * (factor * 30)
    expected = legacy_copy(large)
    actual = new_copy(large)
    old_outputs = consumer_outputs(expected)
    new_outputs = consumer_outputs(actual)
    assert new_outputs == old_outputs
    assert actual == expected == legacy_copy(large)
    new_outputs["context"]["projection"]["next_action"]["value"]["nested"].append("attack")
    # Current Context may return a slice of its projection-owned input. A caller
    # can change that snapshot, but cannot reach the source or a later query.
    assert legacy_copy(large) == expected
    assert ledger.projection_inputs(PROJECT) == records
    assert consumer_outputs(new_copy(large)) == old_outputs


def test_actual_ledger_output_matches_frozen_roundtrip(history, monkeypatch):
    ledger, _store, _receipt, _digest = history
    actual = ledger.projection_inputs(PROJECT)
    with monkeypatch.context() as patched:
        patched.setattr(ledger_module, "detach_json_snapshot", legacy_copy)
        expected = ledger.projection_inputs(PROJECT)
    assert shape(actual) == shape(expected)
    assert consumer_outputs(actual) == consumer_outputs(expected)


@pytest.mark.parametrize("bad", [1.5, 2**53])
def test_invalid_stored_numeric_values_still_fail_closed(history, monkeypatch, bad):
    ledger, store, _receipt, _digest = history
    candidate = json.loads(ledger.candidates_path.read_text(encoding="utf-8"))
    candidate["unexpected_nested"] = {"array": [bad]}
    ledger.candidates_path.write_text(json.dumps(candidate) + "\n", encoding="utf-8")
    for action, module in ((store.all, store_module),
                           (lambda: ledger.projection_inputs(PROJECT), ledger_module)):
        with monkeypatch.context() as patched:
            patched.setattr(module, "detach_json_snapshot", legacy_copy)
            with pytest.raises(Exception) as old:
                action()
        with pytest.raises(type(old.value)) as new:
            action()
        assert str(new.value) == str(old.value)


def test_bounded_exact_lookup_retains_complete_counts_and_order(history):
    ledger, _store, _receipt, _digest = history
    source = ledger.projection_inputs(PROJECT)[-1]
    records = []
    for number in range(90):
        row = legacy_copy(source)
        cid = "CAND-BOUNDED-%03d" % number
        rid = "EFR-%032X" % number
        row["candidate"]["candidate_id"] = cid
        row["receipt"]["receipt_id"] = rid
        row["event"].update({"candidate_ref": "candidate:" + cid,
                             "receipt_ref": "receipt:" + rid})
        records.append(row)
    expected = consumer_outputs(legacy_copy(records))["exact"]
    actual = consumer_outputs(new_copy(records))["exact"]
    assert actual == expected
    assert actual["bounded"] is True
    assert actual["target"]["history_summary"]["receipt_count"] == 90
    assert actual["target"]["goal_projection"]["receipt_refs_omitted_count"] == 89
    assert actual["target"]["goal_projection"]["candidate_refs_omitted_count"] == 89


def test_bootstrap_composition_equivalence(history, monkeypatch):
    ledger, store, _receipt, _digest = history
    gateway = SimpleNamespace(write_loop=SimpleNamespace(store=store), data_dir=str(ledger.canonical_root))
    context = {"project": {"project_id": PROJECT}, "scope": {"active_project_room_id": "ROOM-COPY"},
               "canonical_revision": REVISION}
    recall = {"result": {"included": {key: [] for key in ("memories", "decisions", "incidents", "constraints")},
                         "excluded": {}, "warnings": []}}
    inspection = {"warnings": []}
    actual = _ready_response(gateway, context, recall, inspection)
    with monkeypatch.context() as patched:
        patched.setattr(store_module, "detach_json_snapshot", legacy_copy)
        expected = _ready_response(gateway, context, recall, inspection)
    assert actual == expected
    assert actual["current_context"]["projection"]["next_action"]["status"] == "AVAILABLE"
    actual["current_context"]["projection"]["next_action"]["value"]["nested"].append("attack")
    assert _ready_response(gateway, context, recall, inspection) == expected
