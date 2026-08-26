import json
import os
import subprocess
import sys
from pathlib import Path


WORKSPACE = Path(__file__).resolve().parents[2]
CLI = WORKSPACE / "console" / "emh.py"


def _receipt():
    return {
        "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-VALIDATE-CLI",
        "task_id": "TASK-1",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": None, "starting_state": {}},
        "outcome": {"result": "PASS", "resulting_state": {}},
        "facts": [],
        "decisions": [],
        "friction": [],
        "verification": [],
        "unresolved": [],
        "next_actions": [],
        "constraints": [],
        "evidence": [],
        "git": {"before": None, "after": None},
    }


def _write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _run_cli(tmp_path, receipt_path, *, cwd=WORKSPACE):
    env = os.environ.copy()
    state_paths = {
        "EMH_CANONICAL_ROOT": tmp_path / "canonical",
        "EMH_RUN_DIR": tmp_path / "run",
        "EMH_READMODEL_DIR": tmp_path / "readmodel",
    }
    env.update({key: str(value) for key, value in state_paths.items()})
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, str(CLI), "validate-receipt", "--file",
         str(receipt_path)],
        cwd=str(cwd), env=env, capture_output=True, text=True,
        encoding="utf-8", check=False,
    )
    assert all(not path.exists() for path in state_paths.values())
    return result


def test_valid_receipt_derives_identity_without_runtime_side_effects(tmp_path):
    path = _write_json(tmp_path / "receipt.json", _receipt())

    result = _run_cli(tmp_path, path)

    assert result.returncode == 0, result.stderr
    body = json.loads(result.stdout)
    assert body["status"] == "PASS"
    assert body["receipt_id"] == "EFR-" + body["digest"][:32].upper()
    assert len(body["digest"]) == 64


def test_invalid_json_fails_with_explicit_category_and_no_side_effects(tmp_path):
    path = tmp_path / "invalid.json"
    path.write_text("{not-json", encoding="utf-8")

    result = _run_cli(tmp_path, path)

    assert result.returncode != 0
    assert json.loads(result.stdout)["reason_code"] == "RECEIPT_JSON_INVALID"


def test_missing_required_field_fails_closed(tmp_path):
    value = _receipt()
    del value["project_id"]
    path = _write_json(tmp_path / "missing.json", value)

    result = _run_cli(tmp_path, path)

    assert result.returncode != 0
    assert json.loads(result.stdout)["reason_code"] == "MISSING_FIELD"


def test_receipt_id_digest_mismatch_is_rejected(tmp_path):
    value = _receipt()
    value["receipt_id"] = "EFR-" + "0" * 32
    path = _write_json(tmp_path / "mismatch.json", value)

    result = _run_cli(tmp_path, path)

    assert result.returncode != 0
    assert json.loads(result.stdout)["reason_code"] \
        == "RECEIPT_ID_DIGEST_MISMATCH"


def test_absolute_cli_path_works_from_non_repository_cwd(tmp_path):
    external_cwd = tmp_path / "external"
    external_cwd.mkdir()
    path = _write_json(tmp_path / "cross-cwd.json", _receipt())

    result = _run_cli(tmp_path, path, cwd=external_cwd)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "PASS"
