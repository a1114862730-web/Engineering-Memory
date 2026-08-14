"""Real controlled Package-2 material -> publish -> recall E2E in tmp world."""
import json
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime.material_mainline import MaterialMainline
from console_runtime.candidate_store import CandidateStore
from console_runtime.projects import ProjectResolutionError
from console_runtime.recall import RecallEngine
import emh as emh_cli
from readmodel.publish_gate_v0_1 import validate_readmodel_tree
from runtime.jcs import jcs_sha256_hex

pytestmark = pytest.mark.usefixtures("world")


def test_material_batch_partial_failure_retry_publish_readback(loop, world):
    source_dir = Path(world["tmp"]) / "post_hoc_materials"
    source_dir.mkdir(exist_ok=True)
    handoff = source_dir / "handoff.json"
    handoff.write_text(json.dumps({
        "what_happened": "post-hoc package 2 E2E executed",
        "current_state": "material-mainline-ready",
        "completed": ["intake", "synthesis", "publishing"],
        "why": "explicit handoff supplied the reason",
        "evidence_refs": ["test://package-2-e2e"],
        "unresolved": ["fresh external chat acceptance"],
        "next_route": "independent review",
    }), encoding="utf-8")
    evidence = source_dir / "evidence.md"
    evidence.write_text(
        "# Completed\n- readmodel rebuild verified\n", encoding="utf-8")
    secret = source_dir / "secret.txt"
    secret.write_text("api_key=" + ("A" * 24), encoding="utf-8")

    mainline = MaterialMainline(loop)
    result = mainline.intake([
        {"kind": "handoff", "path": str(handoff)},
        {"kind": "file", "path": str(evidence),
         "source_type": "TEST_RESULT"},
        {"kind": "file", "path": str(secret),
         "source_type": "DOCUMENT"},
    ], project_id="project:sandbox-alpha", prepare=True)
    assert result["status"] == "READY_FOR_REVIEW"
    assert result["batch"]["accepted_count"] == 2
    assert result["batch"]["failed_count"] == 1
    rejected = next(item for item in result["batch"]["items"]
                    if item.get("reason_code") == "SECRET_BLOCKED")
    assert "source_ref" not in rejected
    assert "source_revision" not in rejected
    assert "source_content_hash" not in rejected
    assert "source_size" not in rejected
    digest_input = [{
        "index": item["index"], "status": item["status"],
        "source_type": item.get("source_type"),
        "source_ref": item.get("source_ref"),
        "source_revision": item.get("source_revision"),
        "source_content_hash": item.get("source_content_hash"),
        "reason_code": item.get("reason_code"),
        "content_duplicate_of": item.get("content_duplicate_of"),
    } for item in result["batch"]["items"]]
    assert result["batch"]["batch_digest"] == jcs_sha256_hex(digest_input)
    candidate = result["candidate"]
    assert candidate["synthesis"]["causality_inferred"] is False
    assert len(candidate["evidence_attachments"]) == 1
    assert candidate["normalize_params"]["authority_level"] \
        == "OPERATIONAL_SECONDARY"
    assert candidate["normalize_params"]["verification_status"] == "UNVERIFIED"

    replay = mainline.intake([
        {"kind": "handoff", "path": str(handoff)},
        {"kind": "file", "path": str(evidence),
         "source_type": "TEST_RESULT"},
    ], project_id="project:sandbox-alpha")
    assert replay["status"] == "IDEMPOTENT_REPLAY"
    assert replay["candidate"]["candidate_id"] == candidate["candidate_id"]

    ready = loop.store.get(candidate["candidate_id"])
    approved = loop.approve(
        candidate["candidate_id"],
        candidate_digest_confirm=ready["candidate_digest"],
        review_packet_digest_confirm=ready["review_packet_digest"],
        approved_by="package-2-test")
    assert approved["status"] == "APPROVED"
    assert len(approved["canonical_refs"]["provenance_ids"]) == 2

    readmodel = Path(world["tmp"]) / "readmodel"
    gate = validate_readmodel_tree(readmodel)
    assert gate["pass"], gate
    pack = RecallEngine(str(world["data_dir"])).recall({
        "query": "material-mainline-ready",
        "project_id": "project:sandbox-alpha",
        "intent": "EVIDENCE", "budget": 16000,
    })
    memory_ids = {item["entity_id"] for item in pack["included"]["memories"]}
    assert approved["canonical_refs"]["memory_id"] in memory_ids


def test_real_repository_handoff_git_publish_readback(loop, world):
    repo_root = Path(__file__).resolve().parents[2]
    route_handoff = repo_root / "docs" / "POST_HOC_MEMORY_MAINLINE_V1.md"
    mainline = MaterialMainline(loop)
    result = mainline.intake([
        {"kind": "handoff", "path": str(route_handoff)},
        {"kind": "git_commit", "repo_root": str(repo_root),
         "commit": "HEAD", "include_patch": False},
    ], project_id="project:sandbox-alpha", prepare=True)

    assert result["status"] == "READY_FOR_REVIEW"
    assert result["batch"]["accepted_count"] == 2
    assert result["batch"]["failed_count"] == 0
    candidate = result["candidate"]
    assert candidate["synthesis"]["causality_inferred"] is False
    assert {item["source_type"] for item in candidate["synthesis"]["sources"]} \
        == {"CHAT_RECORD", "GIT_COMMIT"}

    ready = loop.store.get(candidate["candidate_id"])
    approved = loop.approve(
        candidate["candidate_id"],
        candidate_digest_confirm=ready["candidate_digest"],
        review_packet_digest_confirm=ready["review_packet_digest"],
        approved_by="package-2-real-material-test")
    assert approved["status"] == "APPROVED"
    assert len(approved["canonical_refs"]["provenance_ids"]) == 2

    readmodel = Path(world["tmp"]) / "readmodel"
    gate = validate_readmodel_tree(readmodel)
    assert gate["pass"], gate
    pack = RecallEngine(str(world["data_dir"])).recall({
        "query": "Existing Engineering Materials",
        "project_id": "project:sandbox-alpha",
        "intent": "EVIDENCE", "budget": 16000,
    })
    memory_ids = {item["entity_id"] for item in pack["included"]["memories"]}
    assert approved["canonical_refs"]["memory_id"] in memory_ids


def test_duplicate_source_can_participate_in_later_material_set(loop, world):
    source_dir = Path(world["tmp"]) / "duplicate_source_set"
    source_dir.mkdir(exist_ok=True)
    source_a = source_dir / "a.json"
    source_b = source_dir / "b.json"
    source_a.write_text(
        json.dumps({"current_state": "A is known"}), encoding="utf-8")
    source_b.write_text(
        json.dumps({"why": "B adds independent context"}), encoding="utf-8")
    mainline = MaterialMainline(loop)

    first = mainline.intake(
        [{"kind": "file", "path": str(source_a)}],
        project_id="project:sandbox-alpha", prepare=True)
    assert first["status"] == "READY_FOR_REVIEW"
    second = mainline.intake([
        {"kind": "file", "path": str(source_a)},
        {"kind": "file", "path": str(source_b)},
    ], project_id="project:sandbox-alpha", prepare=True)
    assert second["status"] == "READY_FOR_REVIEW"
    source_refs = {item["source_ref"]
                   for item in second["candidate"]["synthesis"]["sources"]}
    assert len(source_refs) == 2
    assert any(item.endswith("/a.json") for item in source_refs)
    assert any(item.endswith("/b.json") for item in source_refs)
    assert len(second["candidate"]["evidence_attachments"]) == 1


def test_same_bytes_different_sources_retain_corroboration(loop, world):
    source_dir = Path(world["tmp"]) / "corroborating_sources"
    source_dir.mkdir(exist_ok=True)
    first_path = source_dir / "first.json"
    second_path = source_dir / "second.json"
    payload = json.dumps({"current_state": "corroborated"})
    first_path.write_text(payload, encoding="utf-8")
    second_path.write_text(payload, encoding="utf-8")
    result = MaterialMainline(loop).intake([
        {"kind": "file", "path": str(first_path)},
        {"kind": "file", "path": str(second_path)},
    ], project_id="project:sandbox-alpha", prepare=True)
    assert result["status"] == "READY_FOR_REVIEW"
    assert result["batch"]["accepted_count"] == 2
    assert result["batch"]["duplicate_count"] == 1
    assert len(result["candidate"]["synthesis"]["sources"]) == 2
    assert result["candidate"]["claim"].count("Current state: corroborated") == 1


def test_duplicate_source_plus_secret_cannot_bypass_gate(loop, world, tmp_path):
    source_dir = tmp_path / "duplicate_source_secret_attack"
    source_dir.mkdir(exist_ok=True)
    source_a = source_dir / "known.json"
    secret = source_dir / "secret.txt"
    sentinel = "api_key=" + ("Q" * 24)
    source_a.write_text(
        json.dumps({"current_state": "known-safe-source"}), encoding="utf-8")
    secret.write_text(sentinel, encoding="utf-8")
    mainline = MaterialMainline(loop)
    first = mainline.intake(
        [{"kind": "file", "path": str(source_a)}],
        project_id="project:sandbox-alpha", prepare=True)
    assert first["status"] == "READY_FOR_REVIEW"

    attacked = mainline.intake([
        {"kind": "file", "path": str(source_a)},
        {"kind": "file", "path": str(secret)},
    ], project_id="project:sandbox-alpha", prepare=True)
    assert attacked["status"] == "IDEMPOTENT_REPLAY"
    rejected = next(item for item in attacked["batch"]["items"]
                    if item.get("reason_code") == "SECRET_BLOCKED")
    assert "source_ref" not in rejected
    assert "source_content_hash" not in rejected
    durable = b"".join(
        path.read_bytes()
        for root in (Path(world["data_dir"]), Path(world["tmp"]) / "run")
        for path in root.rglob("*") if path.is_file())
    assert sentinel.encode("utf-8") not in durable


def test_room_scoped_candidate_identity_and_lookup(tmp_path):
    common = {
        "material_set_digest": "a" * 64, "claim": "same claim",
        "candidate_type": "TASK_CLOSEOUT", "claim_domain": "INTERPRETATION",
        "project_id": "project:alpha",
    }
    room_a_digest = MaterialMainline.candidate_identity_digest(
        **common, room_id="ROOM-A")
    room_b_digest = MaterialMainline.candidate_identity_digest(
        **common, room_id="ROOM-B")
    assert room_a_digest != room_b_digest
    assert room_a_digest == MaterialMainline.candidate_identity_digest(
        **common, room_id="ROOM-A")

    store = CandidateStore(tmp_path / "candidates.jsonl")
    base = {
        "candidate_type": "TASK_CLOSEOUT", "project_id": "project:alpha",
        "claim": "same claim", "claim_domain": "INTERPRETATION",
        "evidence": {"source_ref": "test://room-scope"},
    }
    candidate_a = store.create(
        **base, room_id="ROOM-A", material_set_digest="shared-digest")
    candidate_b = store.create(
        **base, room_id="ROOM-B", material_set_digest="shared-digest")
    assert store.find_by_material_set_digest(
        "shared-digest", project_id="project:alpha",
        room_id="ROOM-A")["candidate_id"] == candidate_a["candidate_id"]
    assert store.find_by_material_set_digest(
        "shared-digest", project_id="project:alpha",
        room_id="ROOM-B")["candidate_id"] == candidate_b["candidate_id"]


def test_material_batch_cli_expected_context_error_is_structured(
        monkeypatch, capsys):
    class FailingMainline:
        def __init__(self, _loop):
            pass

        def intake(self, *_args, **_kwargs):
            raise ProjectResolutionError("PROJECT_CONTEXT_REQUIRED: test")

    monkeypatch.setattr(emh_cli, "MaterialMainline", FailingMainline)
    monkeypatch.setattr(emh_cli, "_loop", lambda: object())
    args = SimpleNamespace(
        manifest=None, directory=None, recursive=False,
        source_type="DOCUMENT", file=["bounded.txt"], handoff=[],
        project=None, working_dir=None, candidate_type="TASK_CLOSEOUT",
        claim_domain="INTERPRETATION", claim=None, prepare=False)
    assert emh_cli.cmd_material_batch(args) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["reason_code"] == "PROJECT_CONTEXT_REQUIRED"
    assert payload["machine_reason"] == "PROJECT_CONTEXT_REQUIRED"
    assert "Traceback" not in captured.out + captured.err
