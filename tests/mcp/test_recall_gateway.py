import pytest

from console_runtime.contracts import RECALL_INTENTS
from console_runtime.health import build_health, ingestion_audit
from ingestion.pipeline import IngestionPipeline
from ingestion.receipt import write_receipt
from readmodel_fixture_world import T0, make_memory, make_relation
from runtime.engine import JournalEngine
from runtime.ids import new_event_id, ulid

from conftest import journal_snapshot


REQUIRED_RESPONSE_FIELDS = {
    "status", "actor", "project", "scope", "canonical_revision",
    "evidence", "result", "warnings",
}


def _included_ids(body):
    included = (body.get("result") or {}).get("included") or {}
    return {
        item.get("entity_id")
        for bucket in included.values()
        for item in bucket
        if isinstance(item, dict)
    }


def _append_entities(gateway_world, entities):
    engine = JournalEngine(str(gateway_world["canonical"]))
    engine.open()
    events = []
    try:
        for entity_type, entity_id, entity in entities:
            events.append(engine.append_event(
                event_id=new_event_id(), event_type="ENTITY_CREATED",
                payload={"entity_type": entity_type,
                         "entity_id": entity_id, "entity": entity},
                producer="AGENT", actor="pytest",
                occurred_at=entity.get("created_at") or T0))
        checkpoint = engine.create_checkpoint()
    finally:
        engine.close()
    pipeline = IngestionPipeline(
        str(gateway_world["canonical"]),
        root=str(gateway_world["canonical"] / "ingestion"),
        readmodel_dir=str(gateway_world["readmodel_dir"]))
    pipeline._run_downstream(events, checkpoint)


def test_project_context_is_standardized_fixed_actor_and_read_only(gateway_world):
    gateway = gateway_world["gateway"]
    before = journal_snapshot(gateway_world["canonical"])
    body = gateway.project_context("project:sandbox-alpha")
    after = journal_snapshot(gateway_world["canonical"])
    assert REQUIRED_RESPONSE_FIELDS.issubset(body)
    assert body["status"] == "OK"
    assert body["actor"] == {
        "actor_id": "WEB_CHATGPT", "role": "ENGINEERING_ORCHESTRATOR"}
    assert before == after


def test_all_eight_recall_intents_are_supported_and_read_only(gateway_world):
    gateway = gateway_world["gateway"]
    assert RECALL_INTENTS == (
        "CURRENT_CONTEXT", "HISTORY", "WHY", "DECISION", "INCIDENT",
        "EVIDENCE", "PROVENANCE", "TIMELINE")
    before = journal_snapshot(gateway_world["canonical"])
    for intent in RECALL_INTENTS:
        body = gateway.recall(
            query="sandbox alpha", project_id="project:sandbox-alpha",
            intent=intent, budget=16000)
        assert REQUIRED_RESPONSE_FIELDS.issubset(body), intent
        assert body["status"] in ("OK", "EVIDENCE_GAP"), (intent, body)
        assert body["actor"]["actor_id"] == "WEB_CHATGPT"
    assert journal_snapshot(gateway_world["canonical"]) == before


def test_default_scope_excludes_closed_detail_and_cross_project_detail(gateway_world):
    gateway = gateway_world["gateway"]
    ids = gateway_world["world"]["ids"]
    body = gateway.recall(
        query="sandbox", project_id="project:sandbox-alpha",
        intent="CURRENT_CONTEXT", budget=16000)
    scoped = {room["room_id"] for room in body["result"]["scope"]["rooms"]}
    assert scoped == {ids["global_room"], ids["active_room"]}
    assert ids["closed_room"] not in scoped
    assert ids["mem_cl"] not in _included_ids(body)

    explicit_cross_project = gateway.recall(
        query="sandbox", project_id="project:sandbox-alpha", intent="HISTORY",
        closed_room_ids=[ids["closed_room"]])
    assert explicit_cross_project["status"] == "ERROR"
    assert explicit_cross_project["result"]["error_code"] == "RecallError"


def test_why_reports_evidence_gap_without_inference(gateway_world):
    body = gateway_world["gateway"].explain(
        query="retry budget", project_id="project:sandbox-alpha", budget=16000)
    explanation = body["result"]["explanation"]
    assert body["status"] == "EVIDENCE_GAP"
    assert explanation["evidence_status"] == "EVIDENCE_GAP"
    assert explanation["missing_chain_elements"]
    assert any("no causal fact was inferred" in item
               for item in body["warnings"])


def test_why_cannot_splice_an_unrelated_complete_component(gateway_world):
    ids = gateway_world["world"]["ids"]
    noncausal = make_relation(
        "REL-" + ulid(), "DECISION", ids["dec_b"], "RELATES_TO",
        "INCIDENT", ids["inc_1"], [ids["prov_b"]])
    _append_entities(gateway_world, [
        ("RELATION", noncausal["relation_id"], noncausal)])
    noncausal_body = gateway_world["gateway"].explain(
        query="WAL lock contention", project_id="project:sandbox-alpha",
        budget=16000)
    assert noncausal_body["status"] == "EVIDENCE_GAP"
    assert noncausal_body["result"]["explanation"]["evidence_status"] \
        == "EVIDENCE_GAP"
    assert "CAUSAL_RELATION" in noncausal_body["result"]["explanation"][
        "missing_chain_elements"]

    relation = make_relation(
        "REL-" + ulid(), "DECISION", ids["dec_b"], "TRIGGERED_BY",
        "INCIDENT", ids["inc_1"], [ids["prov_b"]])
    _append_entities(gateway_world, [
        ("RELATION", relation["relation_id"], relation)])

    body = gateway_world["gateway"].explain(
        query="retry budget", project_id="project:sandbox-alpha", budget=16000)
    explanation = body["result"]["explanation"]
    assert body["status"] == "EVIDENCE_GAP"
    assert explanation["evidence_status"] == "EVIDENCE_GAP"
    node_ids = {item["entity_id"] for item in explanation["nodes"]}
    relation_ids = {item["relation_id"] for item in explanation["relations"]}
    assert ids["mem_x"] in node_ids and ids["mem_y"] in node_ids
    assert ids["dec_b"] not in node_ids and ids["inc_1"] not in node_ids
    assert relation["relation_id"] not in relation_ids
    assert all(component["evidence_status"] == "EVIDENCE_GAP"
               for component in explanation["components"])

    connected = gateway_world["gateway"].explain(
        query="WAL lock contention", project_id="project:sandbox-alpha",
        budget=16000)
    assert connected["status"] == "OK"
    assert connected["result"]["explanation"]["evidence_status"] \
        == "EVIDENCE_COMPLETE"
    assert relation["relation_id"] in {
        item["relation_id"]
        for item in connected["result"]["explanation"]["relations"]}
    causal_row = next(
        item for item in connected["result"]["explanation"]["relations"]
        if item["relation_id"] == relation["relation_id"])
    assert causal_row["causal_decision_incident"] is True
    assert causal_row["chain_provenance_ids"] == [ids["prov_b"]]


def test_why_high_fanout_is_deterministically_budget_bounded_and_fail_closed(
        gateway_world):
    ids = gateway_world["world"]["ids"]
    entities = []
    for index in range(24):
        memory_id = "MEM-" + ulid()
        memory = make_memory(
            memory_id, ids["active_room"],
            "fanout context node %02d with deliberately verbose evidence" % index,
            provenance_refs=[ids["prov_b"]])
        relation = make_relation(
            "REL-" + ulid(), "INCIDENT", ids["inc_1"], "RELATES_TO",
            "MEMORY", memory_id, [ids["prov_b"]])
        entities.extend([
            ("MEMORY", memory_id, memory),
            ("RELATION", relation["relation_id"], relation),
        ])
    _append_entities(gateway_world, entities)

    request = {
        "query": "WAL lock contention",
        "project_id": "project:sandbox-alpha",
        "budget": 16000,
    }
    first = gateway_world["gateway"].explain(**request)
    second = gateway_world["gateway"].explain(**request)
    explanation = first["result"]["explanation"]
    assert first["status"] == "EVIDENCE_GAP"
    assert explanation["evidence_status"] == "EVIDENCE_GAP"
    assert explanation["truncated"] is True
    assert "BUDGET_TRUNCATED" in explanation["missing_chain_elements"]
    assert any("truncated by context budget" in warning
               for warning in explanation["warnings"])
    assert first["result"]["context_chars"] <= request["budget"]
    comparable_first = dict(first["result"])
    comparable_second = dict(second["result"])
    comparable_first.pop("generated_at", None)
    comparable_second.pop("generated_at", None)
    assert comparable_first == comparable_second


def test_timeline_fails_closed_to_resolved_room_scope(gateway_world):
    body = gateway_world["gateway"].recall(
        query="timeline", project_id="project:sandbox-alpha",
        intent="TIMELINE", budget=32000)
    allowed = set(body["scope"]["room_ids"])
    timeline = body["result"]["timeline"]
    assert timeline
    assert all(set(item["room_scope"]).issubset(allowed) for item in timeline)
    assert gateway_world["world"]["ids"]["closed_room"] not in {
        room for item in timeline for room in item["room_scope"]}


def test_internal_exception_text_does_not_egress(gateway_world, monkeypatch):
    local_path = r"C:\Users\Administrator\private\gateway.txt"
    secret = "sk-abcdefghijklmnop123456"

    def explode(_candidate_id):
        raise RuntimeError("failure at %s using %s" % (local_path, secret))

    monkeypatch.setattr(gateway_world["gateway"].write_loop.store, "get", explode)
    body = gateway_world["gateway"].memory_work(
        action="inspect", request={"candidate_id": "CAND-1",
                                   "project_id": "project:sandbox-alpha"})
    rendered = str(body)
    assert body["status"] == "ERROR"
    assert body["result"]["message"] == "request rejected (RuntimeError)"
    assert local_path not in rendered and secret not in rendered


def test_authority_inspection_is_explicit_and_room_scoped(gateway_world):
    body = gateway_world["gateway"].inspect(
        kind="authority", project_id="project:sandbox-alpha")
    allowed = set(body["scope"]["room_ids"])
    assert body["status"] == "OK"
    assert body["result"]["decisions"]
    assert body["result"]["provenance"]
    assert all(item["room_id"] in allowed
               for item in body["result"]["decisions"])
    assert all(item["room_scope"] in allowed
               for item in body["result"]["provenance"])


def test_administration_inspection_and_audit_project_scope(gateway_world):
    gateway = gateway_world["gateway"]
    for project_id in ("project:sandbox-beta", "project:sandbox-alpha"):
        gateway.audit.record(
            action="candidate.prepare", project={"project_id": project_id},
            scope={}, input_reference="candidate:test",
            policy={"decision": "ALLOW"}, canonical_before={"sequence": 28},
            canonical_after={"sequence": 28}, result={"status": "TEST"})

    audit = gateway.inspect(kind="audit", project_id="project:sandbox-alpha")
    assert audit["status"] == "OK"
    assert audit["result"]
    assert {(row["project"] or {}).get("project_id") for row in audit["result"]} \
        == {"project:sandbox-alpha"}

    projection = gateway.inspect(
        kind="projection", project_id="project:sandbox-alpha")
    assert projection["status"] == "OK"
    assert set(projection["result"]) == {
        "canonical", "sqlite", "fts", "read_model"}
    failures = gateway.inspect(
        kind="failures", project_id="project:sandbox-alpha")
    assert failures["status"] == "OK"
    assert set(failures["result"]) == {"rejected_attempts", "latest_failure"}


def test_scoped_health_filters_candidates_and_real_ingestion_failures(
        gateway_world):
    gateway = gateway_world["gateway"]
    root = gateway_world["canonical"]
    ids = gateway_world["world"]["ids"]
    store = gateway.write_loop.store

    alpha_candidate = store.create(
        candidate_type="RUNTIME_OBSERVATION",
        project_id="project:sandbox-alpha", room_id=ids["active_room"],
        claim="alpha scoped health candidate", claim_domain="RUNTIME",
        evidence={"source_type": "AGENT_REPORT",
                  "source_ref": "agent://health/alpha",
                  "content_hash": "a" * 64},
        created_at="2026-08-01T00:00:00Z")
    beta_candidate = store.create(
        candidate_type="RUNTIME_OBSERVATION",
        project_id="project:sandbox-beta", room_id=ids["closed_room"],
        claim="beta must not leak", claim_domain="RUNTIME",
        evidence={"source_type": "AGENT_REPORT",
                  "source_ref": "agent://health/beta",
                  "content_hash": "b" * 64})

    write_receipt(str(root), "ING-ALPHA-FAIL", {
        "ingestion_id": "ING-ALPHA-FAIL",
        "status": "ROOM_ADMISSION_DENIED",
        "envelope": {"requested_room_id": ids["active_room"]},
        "audit": {"attempted_at": "2026-08-11T01:00:00Z"},
        "errors": ["alpha failure"],
    })
    write_receipt(str(root), "ING-BETA-FAIL", {
        "ingestion_id": "ING-BETA-FAIL",
        "status": "SECRET_BLOCKED",
        "envelope": {"requested_room_id": ids["closed_room"]},
        "admission": {"room_id": ids["closed_room"]},
        "audit": {"attempted_at": "2026-08-11T03:00:00Z"},
        "errors": ["beta failure"],
    })
    write_receipt(str(root), "ING-ALPHA-SUCCESS", {
        "ingestion_id": "ING-ALPHA-SUCCESS",
        "status": "COMMITTED_CHECKPOINTED",
        "envelope": {"requested_room_id": ids["active_room"]},
        "admission": {"room_id": ids["active_room"]},
        "audit": {"attempted_at": "2026-08-11T04:00:00Z"},
    })

    unscoped_counts, unscoped_latest = ingestion_audit(str(root))
    assert unscoped_counts == {
        "ROOM_ADMISSION_DENIED": 1,
        "SECRET_BLOCKED": 1,
    }
    assert unscoped_latest["ingestion_id"] == "ING-BETA-FAIL"

    report = build_health(
        canonical_root_dir=str(root),
        run_dir_path=str(gateway_world["run_dir"]),
        readmodel_dir_path=str(gateway_world["readmodel_dir"]),
        store=store,
        project_id="project:sandbox-alpha",
        allowed_room_ids={ids["active_room"]},
        now="2026-08-11T00:00:00Z",
    )
    assert report["candidates"] == {
        "total": 1,
        "by_status": {"DETECTED": 1},
        "needs_review": 0,
        "pending": 1,
    }
    assert report["candidate_health"] == {
        "total_pending": 1,
        "oldest_pending": alpha_candidate["candidate_id"],
        "oldest_pending_age": 10 * 24 * 60 * 60,
        "stale_candidates": 1,
    }
    assert [item["candidate_id"] for item in report["candidate_queue"]["latest"]] \
        == [alpha_candidate["candidate_id"]]
    assert beta_candidate["candidate_id"] not in {
        item["candidate_id"] for item in report["candidate_queue"]["latest"]}
    assert report["rejected_attempts"] == {"ROOM_ADMISSION_DENIED": 1}
    assert report["latest_failure"] == {
        "ingestion_id": "ING-ALPHA-FAIL",
        "status": "ROOM_ADMISSION_DENIED",
        "attempted_at": "2026-08-11T01:00:00Z",
        "error": "alpha failure",
    }


@pytest.mark.parametrize("status", [
    "PARTIALLY_COMMITTED",
    "COMMITTED_UNCHECKPOINTED",
    "DOWNSTREAM_PROJECTION_FAILED",
    "AUDIT_PERSISTENCE_FAILED",
])
def test_ingestion_audit_includes_real_failure_states(tmp_path, status):
    write_receipt(str(tmp_path), "ING-FAIL", {
        "ingestion_id": "ING-FAIL",
        "status": status,
        "envelope": {"requested_room_id": "ROOM-ALPHA"},
        "audit": {"attempted_at": "2026-08-11T05:00:00Z"},
        "errors": ["real failure"],
    })

    _counts, latest = ingestion_audit(
        str(tmp_path), allowed_room_ids={"ROOM-ALPHA"})
    assert latest == {
        "ingestion_id": "ING-FAIL",
        "status": status,
        "attempted_at": "2026-08-11T05:00:00Z",
        "error": "real failure",
    }


@pytest.mark.parametrize("status", [
    "NOT_COMMITTED",
    "COMMITTED_CHECKPOINTED",
    "IDEMPOTENT_REPLAY",
    "DUPLICATE_SOURCE",
])
def test_ingestion_audit_excludes_non_failure_states(tmp_path, status):
    write_receipt(str(tmp_path), "ING-NON-FAIL", {
        "ingestion_id": "ING-NON-FAIL",
        "status": status,
        "envelope": {"requested_room_id": "ROOM-ALPHA"},
        "audit": {"attempted_at": "2026-08-11T06:00:00Z"},
    })

    _counts, latest = ingestion_audit(
        str(tmp_path), allowed_room_ids={"ROOM-ALPHA"})
    assert latest is None
