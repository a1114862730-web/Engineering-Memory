import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ingestion.sensitivity import (SECRET_BLOCKED, SEMANTIC_SAFE,
                                   SEMANTIC_SECRET_BLOCKED,
                                   classify_source_content,
                                   classify_structured_source)
from runtime.readmodel_builder import HIGH_RISK_SECRET_PATTERNS


WINDOWS_RELATIVE_COMMAND = (
    r".\.venv\Scripts\python.exe .\console\emh.py validate-receipt "
    r"--file .\docs\receipts\draft.json"
)


def test_structured_windows_command_is_scanned_as_semantic_leaf():
    value = {"verification": [{"command": WINDOWS_RELATIVE_COMMAND}]}

    # Locks the original representation-only failure mode without treating it
    # as a semantic secret match.
    assert HIGH_RISK_SECRET_PATTERNS[7].search(json.dumps(value)) is not None
    report = classify_structured_source(value)

    assert report["decision"] == SEMANTIC_SAFE
    assert report["classification"] != SECRET_BLOCKED
    assert report["diagnostic"] is None


def test_known_project_root_is_masked_per_semantic_leaf():
    report = classify_structured_source(
        {"evidence": [{"path": r"D:\Engineering-Memory\docs\proof.md"}]},
        project_roots=(r"D:\Engineering-Memory",),
    )

    assert report["decision"] == SEMANTIC_SAFE
    assert report["classification"] != SECRET_BLOCKED


@pytest.mark.parametrize("secret_value", [
    "sk-abcdefghijklmnopqrstu",
    "api_key=abcdefghijklmnopqrstu",
    "Bearer abcdefghijklmnopqrstu",
    "-----BEGIN PRIVATE KEY-----",
    r"\\server\share",
])
def test_true_secret_forms_still_block_in_structured_values(secret_value):
    report = classify_structured_source({"facts": [{"value": secret_value}]})

    assert report["decision"] == SEMANTIC_SECRET_BLOCKED
    assert report["classification"] == SECRET_BLOCKED
    assert set(report["diagnostic"]) == {
        "field_path", "rule_id", "value_type", "value_length",
        "redacted_shape",
    }
    assert secret_value not in json.dumps(report)


def test_raw_unc_text_keeps_raw_scanner_and_blocks():
    report = classify_source_content(r"\\server\share")

    assert report["structured"] is False
    assert report["decision"] == SEMANTIC_SECRET_BLOCKED
    assert report["classification"] == SECRET_BLOCKED
