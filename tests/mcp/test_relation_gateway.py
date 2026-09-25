import json
from datetime import datetime, timedelta

from conftest import journal_snapshot
from runtime.engine import JournalEngine
from runtime.journal import JournalStore
from runtime.jcs import jcs_sha256_hex
from console_runtime.canonical import CanonicalSession
from console import emh as emh_cli
from console_runtime import relation_work as relation_work_module


def _prepare(gateway_world, relation_type="SUPERSEDES"):
    ids = gateway_world["world"]["ids"]
    return gateway_world["gateway"].relation_work(
        action="prepare",
        request={
            "project_id": "project:sandbox-alpha",
            "from_entity_id": ids["mem_c"],
            "to_entity_id": ids["mem_x"],
            "relation_type": relation_type,
            "provenance_refs": [ids["prov_a"]],
        },
    )


def _confirm_local(gateway, operation, approved_by="LOCAL_TEST_REVIEWER"):
    return gateway.relations.confirm_local(
        operation["operation_id"],
        review_packet_digest_confirm=operation["review_packet_digest"],
        approved_by=approved_by,
    )


def _jsonl_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _canonical_snapshot(root):
    with CanonicalSession(str(root)) as canon:
        return {
            "revision": canon.canonical_revision(),
            "sequence": canon.sequence(),
            "state_digest": canon.state_digest(),
        }


def _parse_utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_high_impact_relation_requires_digest_bound_confirmation(gateway_world):
    gateway = gateway_world["gateway"]
    prepared = _prepare(gateway_world)
    assert prepared["status"] == "READY_FOR_REVIEW", prepared["result"]
    operation = prepared["result"]
    operation_id = operation["operation_id"]
    before = journal_snapshot(gateway_world["canonical"])

    stopped = gateway.relation_work(
        action="commit", request={"operation_id": operation_id})
    assert stopped["status"] == "REQUIRE_CONFIRMATION"
    assert stopped["policy"]["decision"] == "REQUIRE_CONFIRMATION"
    assert journal_snapshot(gateway_world["canonical"]) == before

    wrong = gateway.relation_work(
        action="commit", request={
            "operation_id": operation_id, "confirm": True,
            "review_packet_digest_confirm": "0" * 64,
        })
    assert wrong["status"] == "REQUIRE_CONFIRMATION"
    assert journal_snapshot(gateway_world["canonical"]) == before

    caller_bound_request = {
        "operation_id": operation_id, "confirm": True,
        "review_packet_digest_confirm": operation["review_packet_digest"],
    }
    caller_bound = gateway.relation_work(
        action="commit", request=caller_bound_request)
    assert caller_bound["status"] == "REQUIRE_CONFIRMATION"
    assert caller_bound["policy"]["decision"] == "REQUIRE_CONFIRMATION"
    assert journal_snapshot(gateway_world["canonical"]) == before

    confirmation = _confirm_local(gateway, operation)
    assert confirmation["operation_id"] == operation_id
    assert confirmation["review_packet_digest"] == operation[
        "review_packet_digest"]
    assert confirmation["actor"] == {
        "actor_id": "LOCAL_TEST_REVIEWER", "role": "LOCAL_REVIEWER"}
    assert confirmation["trust_origin"] == "LOCAL_CONSOLE"
    assert confirmation["consumed_at"] is None
    assert _parse_utc(confirmation["expires_at"]) > _parse_utc(
        confirmation["confirmed_at"])
    assert (_parse_utc(confirmation["expires_at"])
            - _parse_utc(confirmation["confirmed_at"])).total_seconds() == 900
    signed_confirmation = dict(confirmation)
    receipt_digest = signed_confirmation.pop("receipt_digest")
    assert receipt_digest == jcs_sha256_hex(signed_confirmation)
    assert gateway.relations.trusted_confirmation(operation_id)[
        "confirmation_id"] == confirmation["confirmation_id"]

    confirmation_path = gateway.relations.confirmations_path
    issued_bytes = confirmation_path.read_bytes()
    issued_rows = _jsonl_rows(confirmation_path)
    assert len(issued_rows) == 1
    assert issued_rows[0]["event"] == "ISSUED"
    assert issued_rows[0]["consumed_at"] is None

    committed = gateway.relation_work(
        action="commit", request=caller_bound_request)
    assert committed["status"] == "COMMITTED_CHECKPOINTED"
    assert committed["actor"]["actor_id"] == "WEB_CHATGPT"
    assert committed["policy"]["confirmation_used"] is True
    assert committed["audit_receipt"]["receipt_digest"]
    assert journal_snapshot(gateway_world["canonical"]) != before
    approval = committed["result"]["approval"]
    assert approval["approved_by"] == "LOCAL_TEST_REVIEWER"
    assert approval["confirmation_id"] == confirmation["confirmation_id"]
    assert approval["confirmation_receipt_digest"] == receipt_digest
    assert approval["confirmation_trust_origin"] == "LOCAL_CONSOLE"

    stored = gateway.relations.get(operation_id)
    assert stored["local_confirmation"]["consumed_at"]
    assert gateway.relations.trusted_confirmation(operation_id) is None
    consumed_bytes = confirmation_path.read_bytes()
    assert consumed_bytes.startswith(issued_bytes)
    assert len(consumed_bytes) > len(issued_bytes)
    confirmation_events = _jsonl_rows(confirmation_path)
    assert [row["event"] for row in confirmation_events] == ["ISSUED", "CONSUMED"]
    assert {row["confirmation_id"] for row in confirmation_events} == {
        confirmation["confirmation_id"]}
    assert {row["operation_id"] for row in confirmation_events} == {operation_id}
    assert {row["review_packet_digest"] for row in confirmation_events} == {
        operation["review_packet_digest"]}
    assert confirmation_events[1]["consumed_at"] == stored[
        "local_confirmation"]["consumed_at"]
    for row in confirmation_events:
        signed_event = dict(row)
        event_digest = signed_event.pop("event_digest")
        assert event_digest == jcs_sha256_hex(signed_event)

    after_commit = journal_snapshot(gateway_world["canonical"])
    consumed_again = gateway.relation_work(
        action="commit", request=caller_bound_request)
    assert consumed_again["status"] == "REQUIRE_CONFIRMATION"
    assert journal_snapshot(gateway_world["canonical"]) == after_commit
    assert confirmation_path.read_bytes() == consumed_bytes


def test_routine_relation_auto_commit_still_binds_prepared_digest(gateway_world):
    gateway = gateway_world["gateway"]
    prepared = _prepare(gateway_world, relation_type="RELATES_TO")
    assert prepared["status"] == "READY_FOR_REVIEW", prepared["result"]
    committed = gateway.relation_work(
        action="commit",
        request={"operation_id": prepared["result"]["operation_id"]})
    assert committed["status"] == "COMMITTED_CHECKPOINTED"
    approval = committed["result"]["approval"]
    assert approval["review_packet_digest"] \
        == prepared["result"]["review_packet_digest"]


def test_local_cli_is_the_production_confirmation_entry(
        gateway_world, monkeypatch, capsys):
    gateway = gateway_world["gateway"]
    operation = _prepare(gateway_world)["result"]
    monkeypatch.setattr(emh_cli, "_relations", lambda: gateway.relations)
    # The synthetic gateway exercises CLI confirmation routing; production
    # generation admission is covered by test_cli_generation_admission.py.
    monkeypatch.setattr(emh_cli, "_require_cli_generation_admission", lambda: None)

    # Bind the CLI's own route roots to this test's synthetic world. Without
    # this, `emh_cli.main` builds a root_routes-less gateway from `paths.run_dir()`
    # and the generation-admission probe classifies that store against whatever
    # production installation this host happens to carry -- so the test's result
    # would depend on host state (legacy V1 -> PRODUCTION_GUARD_NOT_ESTABLISHED,
    # other carrier -> STORE_ROLE_UNRESOLVED). `EMH_RUN_DIR` is the declared test
    # isolation seam in console_runtime/paths.py; with it the store resolves under
    # TEMP and stays a NON_PRODUCTION_STORE. No product behaviour is changed.
    monkeypatch.setenv("EMH_RUN_DIR", str(gateway_world["run_dir"]))
    monkeypatch.setenv("EMH_READMODEL_DIR", str(gateway_world["readmodel_dir"]))

    exit_code = emh_cli.main([
        "relation", "confirm-local", operation["operation_id"],
        "--review-packet-digest-confirm", operation["review_packet_digest"],
        "--approved-by", "LOCAL_CLI_REVIEWER",
        "--approval-note", "reviewed through local production entry",
    ])

    assert exit_code == 0
    issued = json.loads(capsys.readouterr().out)
    assert issued["status"] == "CONFIRMATION_ISSUED"
    assert issued["confirmation"]["operation_id"] == operation["operation_id"]
    assert issued["next_action"] == {
        "tool": "emh_relation_work",
        "action": "commit",
        "request": {"operation_id": operation["operation_id"]},
    }
    committed = gateway.relation_work(
        action="commit", request={"operation_id": operation["operation_id"]})
    assert committed["status"] == "COMMITTED_CHECKPOINTED"
    assert committed["result"]["approval"]["approved_by"] \
        == "LOCAL_CLI_REVIEWER"


def test_expired_local_confirmation_cannot_commit(gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    operation = _prepare(gateway_world)["result"]
    confirmation = _confirm_local(gateway, operation)
    expired_now = _parse_utc(confirmation["expires_at"]) + timedelta(seconds=1)
    monkeypatch.setattr(relation_work_module, "_utc_now", lambda: expired_now)

    assert gateway.relations.trusted_confirmation(operation["operation_id"]) is None
    stopped = gateway.relation_work(
        action="commit", request={"operation_id": operation["operation_id"]})
    assert stopped["status"] == "REQUIRE_CONFIRMATION"


def test_operation_mismatched_confirmation_is_not_trusted(gateway_world):
    gateway = gateway_world["gateway"]
    first = _prepare(gateway_world)["result"]
    second = _prepare(gateway_world)["result"]
    confirmation = _confirm_local(gateway, first)
    operations = json.loads(gateway.relations.store_path.read_text(encoding="utf-8"))
    operations[second["operation_id"]]["local_confirmation"] = confirmation
    gateway.relations.store_path.write_text(
        json.dumps(operations, sort_keys=True), encoding="utf-8")

    assert gateway.relations.trusted_confirmation(second["operation_id"]) is None
    stopped = gateway.relation_work(
        action="commit", request={"operation_id": second["operation_id"]})
    assert stopped["status"] == "REQUIRE_CONFIRMATION"


def test_contradicts_relation_requires_confirmation(gateway_world):
    operation = _prepare(gateway_world, relation_type="CONTRADICTS")["result"]
    stopped = gateway_world["gateway"].relation_work(
        action="commit", request={"operation_id": operation["operation_id"]})
    assert stopped["status"] == "REQUIRE_CONFIRMATION"


def test_routine_relation_with_incomplete_evidence_requires_confirmation(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    prepared = _prepare(gateway_world, relation_type="RELATES_TO")
    monkeypatch.setattr(gateway, "_relation_evidence_complete", lambda _refs: False)
    before = journal_snapshot(gateway_world["canonical"])
    stopped = gateway.relation_work(
        action="commit",
        request={"operation_id": prepared["result"]["operation_id"]})
    assert stopped["status"] == "REQUIRE_CONFIRMATION"
    assert stopped["policy"]["evidence_complete"] is False
    assert journal_snapshot(gateway_world["canonical"]) == before


def test_relation_prepare_rejects_out_of_scope_endpoint_and_provenance(gateway_world):
    gateway = gateway_world["gateway"]
    ids = gateway_world["world"]["ids"]
    before = journal_snapshot(gateway_world["canonical"])
    endpoint = gateway.relation_work(
        action="prepare", request={
            "project_id": "project:sandbox-alpha",
            "from_entity_id": ids["mem_c"], "to_entity_id": ids["mem_cl"],
            "relation_type": "RELATES_TO", "provenance_refs": [ids["prov_a"]],
        })
    assert endpoint["status"] == "ERROR"
    provenance = gateway.relation_work(
        action="prepare", request={
            "project_id": "project:sandbox-alpha",
            "from_entity_id": ids["mem_c"], "to_entity_id": ids["mem_x"],
            "relation_type": "RELATES_TO", "provenance_refs": [ids["prov_cl"]],
        })
    assert provenance["status"] == "ERROR"
    assert journal_snapshot(gateway_world["canonical"]) == before


def test_checkpoint_failure_retry_heals_without_duplicate_relation_event(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    prepared = _prepare(gateway_world)
    operation = prepared["result"]
    confirmation = _confirm_local(gateway, operation)
    root = str(gateway_world["canonical"])
    events_before, _head, _stats = JournalStore(root).load(read_only=True)

    real_create_checkpoint = JournalEngine.create_checkpoint
    calls = {"count": 0}

    def fail_once(engine):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("injected checkpoint failure")
        return real_create_checkpoint(engine)

    monkeypatch.setattr(JournalEngine, "create_checkpoint", fail_once)
    request = {"operation_id": operation["operation_id"]}
    first = gateway.relation_work(action="commit", request=request)
    assert first["status"] == "COMMITTED_UNCHECKPOINTED"
    assert first["policy"]["confirmation_used"] is True
    assert first["canonical_revision"] is None
    assert first["audit_receipt"]["receipt_digest"]
    assert len(first["result"]["event_ids"]) == 1
    relation_event_id = first["result"]["event_ids"][0]
    events_ahead, _head, _stats = JournalStore(root).load(read_only=True)
    assert len(events_ahead) == len(events_before) + 1
    assert [event["event_id"] for event in events_ahead].count(
        relation_event_id) == 1
    continuation_confirmation = gateway.relations.trusted_confirmation(
        operation["operation_id"])
    assert continuation_confirmation["confirmation_id"] == confirmation[
        "confirmation_id"]
    assert continuation_confirmation["consumed_at"]

    retried = gateway.relation_work(action="commit", request=request)
    assert retried["status"] == "COMMITTED_CHECKPOINTED"
    assert retried["policy"]["confirmation_used"] is True
    assert retried["result"]["event_ids"] == [relation_event_id]
    assert retried["result"]["approval"]["approved_by"] \
        == "LOCAL_TEST_REVIEWER"
    assert retried["result"]["approval"]["confirmation_id"] \
        == confirmation["confirmation_id"]
    assert retried["result"]["downstream"]["projection"]["health"] \
        == "CURRENT_AT_CHECKPOINT"
    assert retried["audit_receipt"]["receipt_digest"]

    events_after, _head, _stats = JournalStore(root).load(read_only=True)
    assert len(events_after) == len(events_before) + 1
    assert [event["event_id"] for event in events_after].count(
        relation_event_id) == 1
    assert gateway.relations.trusted_confirmation(
        operation["operation_id"]) is None
    confirmation_events = _jsonl_rows(gateway.relations.confirmations_path)
    assert [row["event"] for row in confirmation_events] == ["ISSUED", "CONSUMED"]
    assert {row["confirmation_id"] for row in confirmation_events} == {
        confirmation["confirmation_id"]}
    with CanonicalSession(root) as canon:
        relation_id = operation["relation"]["relation_id"]
        stored = canon.get_entity(relation_id)
        assert {key: stored.get(key) for key in operation["relation"]} \
            == operation["relation"]
        assert stored["entity_digest"]
        assert canon.sequence() == len(events_before) + 1


def test_relation_audit_outcome_failure_records_continuation_without_relabeling(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    prepared = _prepare(gateway_world)
    operation = prepared["result"]
    confirmation = _confirm_local(gateway, operation)
    before = _canonical_snapshot(gateway_world["canonical"])

    real_outcome = gateway.audit.outcome
    calls = {"count": 0}

    def fail_once(**kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("injected audit outcome failure")
        return real_outcome(**kwargs)

    monkeypatch.setattr(gateway.audit, "outcome", fail_once)
    committed = gateway.relation_work(
        action="commit", request={"operation_id": operation["operation_id"]})
    after = _canonical_snapshot(gateway_world["canonical"])

    assert calls["count"] == 1
    assert committed["status"] == "COMMITTED_CHECKPOINTED"
    assert committed["result"]["status"] == "COMMITTED_CHECKPOINTED"
    assert committed["canonical_revision"] == after["revision"]
    assert committed["result"]["approval"]["confirmation_id"] \
        == confirmation["confirmation_id"]
    assert after["sequence"] == before["sequence"] + 1
    assert after["revision"] != before["revision"]
    assert after["state_digest"] != before["state_digest"]
    assert committed["audit_receipt"]["phase"] == "OUTCOME_CONTINUATION"
    assert committed["audit_receipt"]["audit_pending"] is False
    assert committed["audit_receipt"]["attempt_audit_id"]
    assert any("continuation recorded" in warning
               for warning in committed["warnings"])

    audit_rows = gateway.audit.recent(200)
    continuation = next(
        row for row in audit_rows
        if row["receipt_digest"]
        == committed["audit_receipt"]["receipt_digest"])
    attempt_id = committed["audit_receipt"]["attempt_audit_id"]
    intent = next(row for row in audit_rows if row["audit_id"] == attempt_id)
    assert intent["metadata"]["audit_phase"] == "INTENT"
    assert intent["canonical_before"] == before
    assert intent["canonical_after"] == before
    assert continuation["metadata"] == {
        "audit_phase": "OUTCOME_CONTINUATION",
        "attempt_audit_id": attempt_id,
        "failed_phase": "RuntimeError",
    }
    assert continuation["canonical_before"] == before
    assert continuation["canonical_after"] == after
    assert continuation["result"]["status"] == "COMMITTED_CHECKPOINTED"
    assert [
        row["metadata"]["audit_phase"] for row in audit_rows
        if (row.get("metadata") or {}).get("attempt_audit_id") == attempt_id
    ] == ["OUTCOME_CONTINUATION"]

    relation_id = operation["relation"]["relation_id"]
    with CanonicalSession(str(gateway_world["canonical"])) as canon:
        assert canon.get_entity(relation_id) is not None
        assert canon.canonical_revision() == committed["canonical_revision"]
