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
        "project_id": "project:engineering-memory",
        "goal_id": "GOAL-SECRET-SCAN-CLI",
        "task_id": "TASK-1",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": None, "starting_state": {}},
        "outcome": {"result": "PASS", "resulting_state": {}},
        "facts": [],
        "decisions": [],
        "friction": [],
        "verification": [{
            "command": (
                r".\.venv\Scripts\python.exe .\console\emh.py "
                r"validate-receipt --file .\docs\receipts\draft.json"
            ),
            "result": "PASS",
        }],
        "unresolved": [],
        "next_actions": [],
        "constraints": [],
        "evidence": [{
            "path": r"D:\Engineering-Memory\docs\proof.md",
            "kind": "LOCAL_PATH",
        }],
        "git": {"before": None, "after": None},
    }


def _run_cli(tmp_path, receipt):
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, str(CLI), "validate-receipt", "--file",
         str(receipt_path)],
        cwd=str(WORKSPACE), env=env, capture_output=True, text=True,
        encoding="utf-8", check=False,
    )
    return result


def test_current_equivalent_receipt_passes_structured_secret_preflight(tmp_path):
    result = _run_cli(tmp_path, _receipt())

    assert result.returncode == 0, result.stderr
    body = json.loads(result.stdout)
    assert body["status"] == "PASS"
    assert body["secret_preflight"] == "PASS"
    assert body["receipt_id"] == "EFR-" + body["digest"][:32].upper()


def test_secret_receipt_blocks_with_zero_raw_value_in_diagnostics(tmp_path):
    canary = "sk-abcdefghijklmnopqrstu"
    receipt = _receipt()
    receipt["facts"] = [{"credential": canary}]

    result = _run_cli(tmp_path, receipt)

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert canary not in combined
    body = json.loads(result.stdout)
    assert body["status"] == "BLOCK"
    assert body["classification"] == "SECRET_BLOCKED"
    assert set(body) == {
        "status", "classification", "field_path", "rule_id",
        "value_type", "value_length", "redacted_shape",
    }
