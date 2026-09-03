import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from console import emh as emh_cli
from console_runtime.receipt_producer import (
    MACHINE_OWNED_FIELDS,
    PRODUCER_INPUT_VERSION,
    ReceiptInputCompiler,
    ReceiptProducer,
    ReceiptProducerError,
    submit_receipt_input,
)


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email",
         "producer@example.invalid"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Producer Test"],
        check=True,
    )
    (repo / "evidence.txt").write_text("machine fact\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "evidence.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "fixture"],
        check=True,
    )
    return repo


def task_result(**changes):
    value = {
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-PRODUCER-TEST",
        "task_id": "TASK-PRODUCER-1",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "outcome": {
            "result": "PASS",
            "resulting_state": {"status": "CONSTRUCTION_COMPLETE"},
        },
        "facts": [{"fact": "bounded construction result"}],
        "verification": [{"test": "targeted", "result": "PASS"}],
    }
    value.update(changes)
    return value


def producer_input(**changes):
    value = {
        "producer_input_version": PRODUCER_INPUT_VERSION,
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-PRODUCER-TEST",
        "task_id": "TASK-PRODUCER-INPUT-1",
        "executor": {"actor": "CODEX", "actor_role": "CONSTRUCTOR"},
        "receipt_type": "CONSTRUCTION",
        "outcome": {
            "result": "PASS",
            "resulting_state": {"status": "CONSTRUCTION_COMPLETE"},
        },
        "facts": [{"fact": "bounded construction result"}],
        "decisions": [],
        "friction": [],
        "verification": [{"check": "targeted", "result": "PASS"}],
        "unresolved": [],
        "next_actions": [{"action": "INDEPENDENT_REVIEW"}],
        "constraints": [{"constraint": "NO_DIRECT_CANONICAL_WRITE"}],
        "evidence": [],
        "git_evidence_mode": "NOT_APPLICABLE",
    }
    value.update(changes)
    return value


class FakeGateway:
    def __init__(self, run_dir, revision="journal:canonical-test"):
        self.run_dir = Path(run_dir)
        self.revision = revision
        self.context_calls = 0
        self.submissions = []
        self.submission_result = {
            "transport_status": "OK",
            "ingestion_status": "ACCEPTED",
            "candidate_id": "CAND-TEST",
            "canonical_effect": "CANONICAL_COMMITTED",
        }

    def project_context(self, project_id):
        self.context_calls += 1
        if self.revision is None:
            return {"status": "PROJECT_CONTEXT_REQUIRED",
                    "canonical_revision": None}
        return {"status": "OK", "project": {"project_id": project_id},
                "canonical_revision": self.revision}

    def submit_engineering_receipt(self, receipt, *, transport,
                                   transport_actor=None, working_dir=None):
        self.submissions.append({
            "receipt": receipt,
            "transport": transport,
            "transport_actor": transport_actor,
            "working_dir": working_dir,
        })
        return dict(self.submission_result)


def compiler_gateway(tmp_path, git_repo=None):
    run_dir = tmp_path / "compiler-run"
    run_dir.mkdir(parents=True)
    projects = {}
    if git_repo is not None:
        projects["project:sandbox-alpha"] = {
            "title": "Sandbox Alpha",
            "directories": [str(git_repo)],
        }
    (run_dir / "project-registry.json").write_text(json.dumps({
        "registry_version": "EMH_PROJECT_REGISTRY_V1",
        "projects": projects,
    }), encoding="utf-8")
    return FakeGateway(run_dir)


def cli_args(git_repo, source, output):
    return SimpleNamespace(
        repo_root=str(git_repo),
        task_result=str(source),
        output=str(output),
        force=False,
        submit=False,
    )


def test_task_result_to_schema_valid_receipt_passes(git_repo):
    producer = ReceiptProducer(git_repo)

    receipt, digest = producer.generate_receipt_payload(task_result())

    expected_head = subprocess.run(
        ["git", "-C", str(git_repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert receipt["receipt_version"] == "EMH_ENGINEERING_FACT_RECEIPT_V1"
    assert receipt["outcome"]["result"] == "PASS"
    assert receipt["git"]["after"]["head"] == expected_head
    assert receipt["extensions"]["receipt_producer"]["authority_effect"] == "NONE"
    assert receipt["receipt_id"].startswith("EFR-")
    assert len(digest) == 64


def test_registered_partner_role_is_task_scoped_not_registry_scoped(git_repo):
    producer = ReceiptProducer(git_repo)

    constructor, _ = producer.generate_receipt_payload(task_result())
    designer, _ = producer.generate_receipt_payload(task_result(
        actor_role="DESIGNER", receipt_type="ARCHITECTURE_DESIGN"))

    assert constructor["actor"] == designer["actor"] == "CODEX"
    assert constructor["actor_role"] == "CONSTRUCTOR"
    assert designer["actor_role"] == "DESIGNER"
    attribution = designer["extensions"]["receipt_producer"]["agent_attribution"]
    assert attribution["registered"] is True
    assert attribution["registry_semantics"] == "IDENTITY_REGISTRATION_ONLY"
    assert "receipt_actor_role" not in attribution


def test_unknown_task_result_field_is_blocked(git_repo):
    producer = ReceiptProducer(git_repo)

    with pytest.raises(ReceiptProducerError) as caught:
        producer.generate_receipt_payload(task_result(unknown_field=True))

    assert caught.value.code == "TASK_RESULT_FIELD_UNSUPPORTED"


def test_secret_is_blocked_before_any_receipt_output(
        git_repo, tmp_path, capsys):
    canary = "sk-abcdefghijklmnopqrstuvwxyz123456"
    source = tmp_path / "secret-task-result.json"
    source.write_text(
        json.dumps(task_result(facts=[{"credential": canary}])),
        encoding="utf-8",
    )
    output = tmp_path / "must-not-exist.json"

    exit_code = emh_cli.cmd_produce_receipt(cli_args(git_repo, source, output))
    captured = capsys.readouterr()
    result = json.loads(captured.out)

    assert exit_code == 2
    assert result["status"] == "RECEIPT_PRODUCTION_FAILED"
    assert result["reason_code"] == "SECRET_BLOCKED"
    assert canary not in captured.out
    assert captured.err == ""
    assert not output.exists()


def test_deepseek_read_only_role_has_null_git_block(git_repo, monkeypatch):
    producer = ReceiptProducer(git_repo)

    def unexpected_git_collection():
        raise AssertionError("read-only reviewer must not collect Git facts")

    monkeypatch.setattr(producer, "collect_git_fact", unexpected_git_collection)
    receipt, _digest = producer.generate_receipt_payload(task_result(
        actor="DEEPSEEK",
        actor_role="READ_ONLY_REVIEWER",
        receipt_type="READ_ONLY_REVIEW",
        outcome={
            "result": "PASS",
            "resulting_state": {"status": "REVIEW_COMPLETE"},
        },
    ))

    assert receipt["actor_role"] == "READ_ONLY_REVIEWER"
    assert receipt["git"] == {"before": None, "after": None}
    assert receipt["extensions"]["receipt_producer"]["modified_files"] == []


def test_malformed_input_returns_structured_failure_without_traceback(
        git_repo, tmp_path, capsys):
    source = tmp_path / "malformed-task-result.json"
    source.write_text('{"project_id":', encoding="utf-8")
    output = tmp_path / "must-not-exist.json"

    exit_code = emh_cli.cmd_produce_receipt(cli_args(git_repo, source, output))
    captured = capsys.readouterr()
    result = json.loads(captured.out)

    assert exit_code == 2
    assert result["status"] == "RECEIPT_PRODUCTION_FAILED"
    assert result["reason_code"] == "TASK_RESULT_INVALID"
    assert "Traceback" not in captured.out
    assert captured.err == ""
    assert not output.exists()


def test_producer_input_compiles_exact_full_receipt_and_fresh_revision(
        tmp_path):
    gateway = compiler_gateway(tmp_path)
    receipt, digest = ReceiptInputCompiler(gateway).compile(producer_input())

    assert receipt["receipt_version"] == "EMH_ENGINEERING_FACT_RECEIPT_V1"
    assert receipt["receipt_id"].startswith("EFR-")
    assert receipt["baseline"] == {
        "revision": "journal:canonical-test", "starting_state": {}}
    assert receipt["git"] == {"before": None, "after": None}
    assert len(digest) == 64
    assert gateway.context_calls == 1


def test_current_project_state_separates_canonical_and_git_machine_facts(
        tmp_path, git_repo):
    (git_repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    gateway = compiler_gateway(tmp_path, git_repo)
    receipt, _digest = ReceiptInputCompiler(gateway).compile(producer_input(
        git_evidence_mode="CURRENT_PROJECT_STATE"))
    head = subprocess.run(
        ["git", "-C", str(git_repo), "rev-parse", "HEAD"], check=True,
        capture_output=True, text=True).stdout.strip()

    assert receipt["baseline"]["revision"] == "journal:canonical-test"
    assert receipt["baseline"]["revision"] != head
    assert receipt["git"]["after"]["head"] == head
    assert receipt["git"]["after"]["status_porcelain"] == ["?? dirty.txt"]


def test_selected_worktree_supplies_head_status_and_frozen_submit_locator(
        tmp_path, git_repo):
    linked = tmp_path / "selected-linked"
    subprocess.run(
        ["git", "-C", str(git_repo), "worktree", "add", "-q", "-b",
         "selected-proof", str(linked), "HEAD"], check=True)
    subprocess.run(
        ["git", "-C", str(linked), "commit", "--allow-empty", "-q", "-m",
         "selected proof"], check=True)
    (linked / "selected-dirty.txt").write_text("dirty\n", encoding="utf-8")
    gateway = compiler_gateway(tmp_path, git_repo)
    source = producer_input(
        git_evidence_mode="CURRENT_PROJECT_STATE",
        working_dir=str(linked / "."))

    receipt, _digest = ReceiptInputCompiler(gateway).compile(source)
    result = submit_receipt_input(
        gateway, source, transport="MCP", transport_actor="WEB_CHATGPT")
    primary_head = subprocess.run(
        ["git", "-C", str(git_repo), "rev-parse", "HEAD"], check=True,
        capture_output=True, text=True).stdout.strip()
    selected_head = subprocess.run(
        ["git", "-C", str(linked), "rev-parse", "HEAD"], check=True,
        capture_output=True, text=True).stdout.strip()

    assert selected_head != primary_head
    assert receipt["git"]["after"] == {
        "head": selected_head,
        "status_porcelain": ["?? selected-dirty.txt"],
    }
    assert result["ingestion_status"] == "ACCEPTED"
    assert gateway.submissions[-1]["working_dir"] == str(linked.resolve())


def test_working_dir_requires_current_project_state(tmp_path):
    gateway = compiler_gateway(tmp_path)
    with pytest.raises(ReceiptProducerError) as caught:
        ReceiptInputCompiler(gateway).compile(producer_input(
            working_dir=str(tmp_path)))
    assert caught.value.code == "WORKING_DIRECTORY_REQUIRES_GIT_EVIDENCE"
    assert caught.value.field_path == "working_dir"
    assert gateway.context_calls == 0


@pytest.mark.parametrize("field", sorted(MACHINE_OWNED_FIELDS))
def test_caller_machine_owned_fields_are_rejected(tmp_path, field):
    gateway = compiler_gateway(tmp_path)
    value = producer_input()
    value[field] = {"caller": "must not own this"}

    with pytest.raises(ReceiptProducerError) as caught:
        ReceiptInputCompiler(gateway).compile(value)

    assert caught.value.code == "MACHINE_FIELD_FORBIDDEN"
    assert caught.value.field_path == field
    assert gateway.context_calls == 0


def test_closed_producer_input_and_executor_are_rejected_before_machine_reads(
        tmp_path):
    gateway = compiler_gateway(tmp_path)
    for value, path in (
            (producer_input(unknown_field=True), "unknown_field"),
            (producer_input(executor={
                "actor": "CODEX", "actor_role": "CONSTRUCTOR",
                "transport_role": "MCP_CLIENT"}), "executor.transport_role")):
        with pytest.raises(ReceiptProducerError) as caught:
            ReceiptInputCompiler(gateway).compile(value)
        assert caught.value.code == "UNKNOWN_PRODUCER_FIELD"
        assert caught.value.field_path == path
    assert gateway.context_calls == 0


def test_dispatch_is_explicit_fail_closed_and_preserves_full_route(tmp_path):
    gateway = compiler_gateway(tmp_path)
    full = {"receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
            "opaque": "existing gateway validates this"}
    full_result = submit_receipt_input(
        gateway, full, transport="MCP", transport_actor="WEB_CHATGPT")
    ambiguous = submit_receipt_input(gateway, {
        "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
        "producer_input_version": PRODUCER_INPUT_VERSION,
    })
    missing = submit_receipt_input(gateway, {"project_id": "project:test"})
    unknown_version = submit_receipt_input(
        gateway, producer_input(producer_input_version="UNKNOWN"))

    assert full_result["ingestion_status"] == "ACCEPTED"
    assert gateway.submissions[0] == {
        "receipt": full, "transport": "MCP",
        "transport_actor": "WEB_CHATGPT", "working_dir": None}
    assert ambiguous["reason_code"] == "AMBIGUOUS_INPUT_DISCRIMINATOR"
    assert missing["reason_code"] == "INPUT_DISCRIMINATOR_REQUIRED"
    assert unknown_version["reason_code"] == "UNKNOWN_PRODUCER_VERSION"
    assert len(gateway.submissions) == 1


def test_invalid_actor_role_replay_rejects_without_candidate_or_canonical(
        tmp_path):
    gateway = compiler_gateway(tmp_path)
    result = submit_receipt_input(gateway, producer_input(
        executor={"actor": "CODEX", "actor_role": "MCP_CLIENT"}))

    assert result["producer_status"] == "PRODUCER_REJECTED"
    assert result["producer_stage"] == "PRE_INTAKE_VALIDATION"
    assert result["reason_code"] == "INVALID_ACTOR_ROLE"
    assert result["diagnostic"] == {
        "field_path": "executor.actor_role", "rule_id": "INVALID_ACTOR_ROLE"}
    assert result["candidate_id"] is None
    assert result["canonical_effect"] == "NONE"
    assert gateway.submissions == []


def test_executor_provenance_and_resulting_state_placement_are_preserved(
        tmp_path):
    gateway = compiler_gateway(tmp_path)
    submit_receipt_input(
        gateway, producer_input(outcome={
            "result": "PASS", "resulting_state": {"status": "TEST"}}),
        transport="MCP", transport_actor="CLAUDE_TEST")
    submitted = gateway.submissions[0]
    receipt = submitted["receipt"]

    assert receipt["actor"] == "CODEX"
    assert receipt["actor_role"] == "CONSTRUCTOR"
    assert submitted["transport_actor"] == "CLAUDE_TEST"
    assert receipt["outcome"]["resulting_state"]["status"] == "TEST"
    assert "resulting_state" not in receipt


def test_compiled_receipt_is_deeply_immutable_before_gateway_submit(tmp_path):
    gateway = compiler_gateway(tmp_path)
    receipt, _digest = ReceiptInputCompiler(gateway).compile(producer_input())

    with pytest.raises(TypeError):
        receipt["baseline"]["revision"] = "journal:changed"
    with pytest.raises(TypeError):
        receipt["facts"].append({"fact": "rewritten"})


def test_canonical_revision_is_refreshed_for_each_compile_call(tmp_path):
    gateway = compiler_gateway(tmp_path)
    compiler = ReceiptInputCompiler(gateway)
    first, _digest = compiler.compile(producer_input())
    gateway.revision = "journal:canonical-next"
    second, _digest = compiler.compile(producer_input(task_id="TASK-NEXT"))

    assert first["baseline"]["revision"] == "journal:canonical-test"
    assert second["baseline"]["revision"] == "journal:canonical-next"
    assert gateway.context_calls == 2


def test_machine_fact_resolution_failures_are_bounded_and_do_not_submit(
        tmp_path):
    unavailable = compiler_gateway(tmp_path / "canonical")
    unavailable.revision = None
    canonical = submit_receipt_input(unavailable, producer_input())

    raising = compiler_gateway(tmp_path / "canonical-exception")

    def unavailable_context(_project_id):
        raise OSError("synthetic context failure")

    raising.project_context = unavailable_context
    canonical_exception = submit_receipt_input(raising, producer_input())

    no_git_root = compiler_gateway(tmp_path / "git")
    git = submit_receipt_input(no_git_root, producer_input(
        git_evidence_mode="CURRENT_PROJECT_STATE"))

    assert canonical["reason_code"] == "CANONICAL_REVISION_UNAVAILABLE"
    assert canonical_exception["reason_code"] == \
        "CANONICAL_REVISION_UNAVAILABLE"
    assert canonical["producer_stage"] == "MACHINE_FACT_RESOLUTION"
    assert git["reason_code"] == "PROJECT_GIT_ROOT_UNAVAILABLE"
    assert git["producer_stage"] == "MACHINE_FACT_RESOLUTION"
    assert canonical["candidate_id"] is git["candidate_id"] is None
    assert unavailable.submissions == raising.submissions == \
        no_git_root.submissions == []


def test_no_automatic_retry_after_gateway_conflict(tmp_path):
    gateway = compiler_gateway(tmp_path)
    gateway.submission_result = {
        "transport_status": "OK", "ingestion_status": "CONFLICT",
        "reason_code": "BASELINE_REVISION_CONFLICT", "candidate_id": None,
        "canonical_effect": "NONE",
    }
    result = submit_receipt_input(gateway, producer_input())

    assert result["reason_code"] == "BASELINE_REVISION_CONFLICT"
    assert len(gateway.submissions) == 1
