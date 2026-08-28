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
    ReceiptProducer,
    ReceiptProducerError,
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
