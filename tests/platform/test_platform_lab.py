import copy
import ast
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys

from jsonschema import Draft202012Validator
import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
SCHEMA_PATH = ROOT / "schemas" / "EMH_PLATFORM_EVIDENCE_BUNDLE_V1.schema.json"
PROBE = SCRIPTS / "platform_probe.py"
CONFORMANCE = SCRIPTS / "platform_conformance.py"
WORKFLOW = ROOT / ".github" / "workflows" / "emh-platform-conformance.yml"
sys.path.insert(0, str(SCRIPTS))

from platform_conformance import ConformanceError, validate_bundle  # noqa: E402
from platform_probe import (  # noqa: E402
    CAPABILITY_IDS,
    EVIDENCE_LEVELS,
    STATUSES,
    _probe_git,
    collect_bundle,
    sanitize_path,
)


def _schema():
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _status():
    return subprocess.run(
        ["git", "-C", str(ROOT), "status", "--porcelain=v1", "--untracked-files=all"],
        check=True, capture_output=True, text=True, encoding="utf-8").stdout


def test_schema_is_valid_and_matches_probe_bundle():
    schema = _schema()
    Draft202012Validator.check_schema(schema)
    bundle = collect_bundle(
        "L1_REFERENCE_NATIVE", observed_at="2026-09-09T00:00:00.000Z")
    Draft202012Validator(
        schema, format_checker=Draft202012Validator.FORMAT_CHECKER).validate(bundle)
    assert validate_bundle(bundle) is True
    assert tuple(item["id"] for item in bundle["capabilities"]) == CAPABILITY_IDS
    assert set(item["status"] for item in bundle["capabilities"]) <= set(STATUSES)


def test_probe_and_conformance_have_no_third_party_or_product_imports():
    for path in (PROBE, CONFORMANCE):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        assert imports <= set(sys.stdlib_module_names) | {"platform_probe"}
        assert not imports & {"console", "console_runtime", "ingestion", "runtime", "readmodel"}


def test_probe_structure_is_deterministic_for_same_observation():
    observed_at = "2026-09-09T00:00:00.000Z"
    first = collect_bundle("L0_STATIC", cwd=ROOT, observed_at=observed_at)
    second = collect_bundle("L0_STATIC", cwd=ROOT, observed_at=observed_at)
    assert first == second
    assert tuple(item["id"] for item in first["capabilities"]) == CAPABILITY_IDS
    assert tuple(EVIDENCE_LEVELS) == (
        "L0_STATIC", "L1_REFERENCE_NATIVE", "L2_COMPATIBILITY_ENVIRONMENT",
        "L3_NATIVE_HOSTED", "L4_CLEAN_MACHINE_REAL_USER")


def test_sensitive_path_sanitization_drops_identifying_root(tmp_path):
    fake_home = tmp_path / "Identifying User"
    nested = fake_home / "private" / "workspace"
    nested.mkdir(parents=True)
    sanitized = sanitize_path(
        nested, home=fake_home, temp=tmp_path / "other temp",
        workspace=tmp_path / "other workspace")
    assert sanitized == "<HOME>/private/workspace"
    assert "Identifying User" not in sanitized


def test_sensitive_bundle_content_is_rejected():
    bundle = collect_bundle(
        "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
    bundle["environment"]["cwd"] = "<EXTERNAL>/home/identifying-user/workspace"
    with pytest.raises(ConformanceError, match="IDENTIFYING_ABSOLUTE_PATH_FORBIDDEN"):
        validate_bundle(bundle)


def test_git_unavailable_is_not_not_applicable(tmp_path):
    capability, git = _probe_git(tmp_path, which=lambda _name: None)
    assert capability["status"] == "UNAVAILABLE"
    assert git == {
        "executable": None,
        "version": None,
        "availability": "UNAVAILABLE",
        "repository_state": "UNKNOWN",
    }
    assert capability["status"] != "NOT_APPLICABLE"


def test_git_broken_and_not_repository_are_distinct(tmp_path):
    broken, broken_git = _probe_git(
        tmp_path, which=lambda _name: "/system/git",
        runner=lambda _argv, cwd: (SimpleNamespace(returncode=2, stdout=""), None))
    assert broken["status"] == "BROKEN"
    assert broken_git["repository_state"] == "UNKNOWN"

    calls = []

    def not_repository_runner(argv, cwd):
        calls.append(tuple(argv))
        if argv[-1] == "--version":
            return SimpleNamespace(returncode=0, stdout="git version test\n"), None
        return SimpleNamespace(returncode=128, stdout=""), None

    available, available_git = _probe_git(
        tmp_path, which=lambda _name: "/system/git", runner=not_repository_runner)
    assert available["status"] == "SATISFIED"
    assert available_git["availability"] == "SATISFIED"
    assert available_git["repository_state"] == "NOT_REPOSITORY"
    assert len(calls) == 2


def test_not_applicable_requires_explicit_target_profile_semantics():
    bundle = collect_bundle(
        "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
    invalid = copy.deepcopy(bundle)
    service = next(item for item in invalid["capabilities"]
                   if item["id"] == "SERVICE_MANAGER_CAPABILITY")
    service["status"] = "NOT_APPLICABLE"
    with pytest.raises(ConformanceError, match="NOT_APPLICABLE_WITHOUT_TARGET_PROFILE"):
        validate_bundle(invalid)


def test_foreign_cwd_path_with_spaces_and_no_repository_write(tmp_path):
    before = _status()
    foreign = tmp_path / "foreign cwd with spaces"
    foreign.mkdir()
    probe_output = tmp_path / "probe output with spaces.json"
    bundle_output = tmp_path / "bundle output with spaces.json"
    probe_result = subprocess.run([
        sys.executable, str(PROBE), "--evidence-level", "L1_REFERENCE_NATIVE",
        "--output", str(probe_output),
    ], cwd=foreign, shell=False, check=False, capture_output=True, text=True)
    assert probe_result.returncode == 0, probe_result.stderr
    conformance_result = subprocess.run([
        sys.executable, str(CONFORMANCE), "--input", str(probe_output),
        "--output", str(bundle_output),
    ], cwd=foreign, shell=False, check=False, capture_output=True, text=True)
    assert conformance_result.returncode == 0, conformance_result.stderr
    bundle = json.loads(bundle_output.read_text(encoding="utf-8"))
    Draft202012Validator(
        _schema(), format_checker=Draft202012Validator.FORMAT_CHECKER).validate(bundle)
    assert bundle["environment"]["cwd"].startswith("<TEMP>")
    assert "foreign cwd with spaces" in bundle["environment"]["cwd"]
    encoded = json.dumps(bundle, ensure_ascii=False)
    assert str(Path.home()).casefold() not in encoded.casefold()
    assert Path.home().name.casefold() not in encoded.casefold()
    assert bundle["git"]["repository_state"] == "NOT_REPOSITORY"
    assert _status() == before


def test_workflow_contract_is_bounded_and_read_only():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert text.count("runner: windows-2025") == 1
    assert text.count("runner: ubuntu-24.04") == 1
    assert text.count("runner: macos-15") == 1
    assert text.count("runner:") == 3
    assert "permissions:\n  contents: read" in text
    assert "fail-fast: false" in text
    assert "actions/checkout@v7" in text
    assert "actions/setup-python@v7" in text
    assert "actions/upload-artifact@v7" in text
    assert 'python-version: "3.11"' in text
    assert text.count("scripts/platform_probe.py") == 1
    assert '"scripts/platform_*.py"' in text
    assert "scripts/platform_conformance.py" in text
    for artifact in (
            "emh-platform-evidence-windows", "emh-platform-evidence-linux",
            "emh-platform-evidence-macos"):
        assert text.count(artifact) == 1
    lowered = text.casefold()
    for forbidden in ("secrets.", "sudo ", "apt ", "apt-get", "brew ", "resident",
                      "oauth", "tunnel"):
        assert forbidden not in lowered
