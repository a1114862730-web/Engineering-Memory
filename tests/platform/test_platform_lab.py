import copy
import ast
import errno
import json
from pathlib import Path
import shutil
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

import platform_probe  # noqa: E402
from platform_conformance import ConformanceError, validate_bundle  # noqa: E402
from platform_probe import (  # noqa: E402
    CAPABILITY_IDS,
    EVIDENCE_LEVELS,
    STATUSES,
    _probe_filesystem,
    _probe_git,
    _probe_sqlite,
    collect_bundle,
    sanitize_evidence_bundle,
    sanitize_serializable,
    sanitize_path,
    sanitize_text,
    sanitize_version_text,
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


def test_temp_relative_identity_segment_is_redacted(tmp_path):
    sanitized = sanitize_path(
        tmp_path / "cache-ReviewAlice" / "item",
        home=Path("/home/ReviewAlice"), temp=tmp_path,
        workspace=tmp_path / "other workspace")
    assert sanitized == "<TEMP>/cache-<USER>/item"
    assert "ReviewAlice" not in sanitized


@pytest.mark.parametrize(("attack", "expected"), (
    (r"C:\Users\ReviewAlice\private\item", "<HOME>/private/item"),
    ("C:/Users/ReviewAlice/private/item", "<HOME>/private/item"),
    ("/home/ReviewAlice/private/item", "<HOME>/private/item"),
    ("/Users/ReviewAlice/private/item", "<HOME>/private/item"),
    (r"prefix/C:\Users\ReviewAlice\private", "prefix/<HOME>/private"),
    (r"\\server\Users\ReviewAlice\private", "<HOME>/private"),
))
def test_cross_host_identity_paths_are_sanitized(attack, expected):
    sanitized = sanitize_text(attack)
    assert sanitized == expected
    assert "ReviewAlice" not in sanitized


@pytest.mark.parametrize(("attack", "expected"), (
    ("ReviewAlice@review.invalid:repo/project",
     "<USER>@review.invalid:repo/project"),
    ("ssh://ReviewAlice@review.invalid/repo",
     "ssh://<USER>@review.invalid/repo"),
    ("ReviewAlice@review.invalid", "<USER>@review.invalid"),
))
def test_ssh_remote_user_component_is_sanitized(attack, expected):
    sanitized = sanitize_text(attack)
    assert sanitized == expected
    assert "ReviewAlice" not in sanitized


@pytest.mark.parametrize("value", (
    "Windows 10.0.26200",
    "3.11.15",
    "2.54.0.windows.1",
    "Darwin 25.x",
    "6.6.87.2-microsoft-standard-WSL2",
    "git version 2.54.0.windows.1",
    "#1 SMP PREEMPT_DYNAMIC Thu Jun 5 18:30:46 UTC 2025",
))
def test_normal_machine_version_values_are_preserved(value):
    assert sanitize_version_text(value) == value


def test_foreign_identity_in_version_is_structurally_redacted():
    assert sanitize_version_text("build ReviewAlice 1.2.3") == "REDACTED_METADATA"


def test_serialization_boundary_sanitizes_freeform_and_credential_values():
    value = {
        "version": "kernel /home/ReviewAlice/private/item",
        "provider": r"C:\Users\ReviewAlice\provider.exe",
        "errors": [r"C:\Users\ReviewAlice\.ssh\id_rsa", "token=abcd1234"],
    }
    sanitized = sanitize_serializable(value)
    encoded = json.dumps(sanitized)
    assert "ReviewAlice" not in encoded
    assert ".ssh" not in encoded
    assert "abcd1234" not in encoded
    assert sanitized["version"] == "kernel <HOME>/private/item"
    assert sanitized["errors"] == ["<REDACTED_CREDENTIAL>", "<REDACTED_CREDENTIAL>"]


def test_bundle_serialization_applies_field_semantics_to_foreign_identity():
    bundle = collect_bundle(
        "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
    bundle["platform"]["version"] = "build ReviewAlice 1.2.3"
    bundle["git"]["version"] = "git version ReviewAlice 2.54.0"
    bundle["capabilities"][0]["provider"] = "ReviewAlice"
    bundle["warnings"] = ["ssh://ReviewAlice@review.invalid/repo"]
    sanitized = sanitize_evidence_bundle(bundle)
    encoded = json.dumps(sanitized)
    assert "ReviewAlice" not in encoded
    assert sanitized["platform"]["version"] == "REDACTED_METADATA"
    assert sanitized["git"]["version"] == "REDACTED_METADATA"
    assert sanitized["capabilities"][0]["provider"] == "REDACTED_METADATA"
    assert sanitized["warnings"] == ["REDACTED_METADATA"]
    assert validate_bundle(sanitized)
    Draft202012Validator(
        _schema(), format_checker=Draft202012Validator.FORMAT_CHECKER).validate(sanitized)


def test_probe_write_boundary_drops_foreign_platform_version(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        platform_probe.platform, "version", lambda: "build ReviewAlice 1.2.3")
    bundle = collect_bundle(
        "L1_REFERENCE_NATIVE", cwd=ROOT,
        observed_at="2026-09-09T00:00:00.000Z")
    output = tmp_path / "bundle.json"
    platform_probe._write_bundle(bundle, output)
    written = output.read_text(encoding="utf-8")
    assert "ReviewAlice" not in written
    assert bundle["platform"]["version"] == "REDACTED_METADATA"
    assert validate_bundle(json.loads(written))


def test_external_executable_basename_is_allowlisted_not_identity_bearing():
    assert sanitize_path(r"C:\Tools\git.exe", keep_name=True).endswith("/git.exe")
    assert sanitize_path(
        r"C:\Tools\ReviewAlice-private.exe", keep_name=True
    ) == "<EXTERNAL_EXECUTABLE>"


def test_sensitive_bundle_content_is_rejected():
    bundle = collect_bundle(
        "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
    bundle["environment"]["cwd"] = "<EXTERNAL>/home/identifying-user/workspace"
    with pytest.raises(ConformanceError, match="IDENTIFYING_ABSOLUTE_PATH_FORBIDDEN"):
        validate_bundle(bundle)


@pytest.mark.parametrize("attack", (
    r"C:\Users\ReviewAlice\private",
    "/home/ReviewAlice/private",
    "/Users/ReviewAlice/private",
    r"\\server\Users\ReviewAlice\private",
    r"C:\Users\ReviewAlice\.ssh\id_rsa",
    "token=abcd1234",
))
def test_conformance_rejects_cross_host_identity_and_credentials(attack):
    bundle = collect_bundle(
        "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
    bundle["platform"]["version"] = attack
    with pytest.raises(ConformanceError):
        validate_bundle(bundle)


def _invalid_bundle(case):
    bundle = collect_bundle(
        "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
    if case == "schema_version":
        bundle["schema_version"] = "INVALID"
    elif case == "status":
        bundle["capabilities"][0]["status"] = "INVALID"
    elif case == "missing_required":
        del bundle["runtime"]
    elif case == "integer_git_version":
        bundle["git"]["version"] = 1
    elif case == "integer_case_sensitive":
        bundle["filesystem"]["case_sensitive"] = 1
    elif case == "invalid_home_placeholder":
        bundle["environment"]["home"] = "<HOME>evil"
    elif case == "empty_evidence":
        bundle["capabilities"][0]["evidence"] = [""]
    elif case == "empty_service_manager_observed":
        bundle["service_manager"]["observed"] = ""
    elif case == "additional_property":
        bundle["unexpected"] = True
    elif case == "capability_min_items":
        bundle["capabilities"].pop()
    elif case == "integer_writable_temp":
        bundle["filesystem"]["writable_temp"] = 1
    elif case == "integer_platform_os":
        bundle["platform"]["os"] = 1
    elif case == "empty_provider":
        bundle["capabilities"][0]["provider"] = ""
    else:
        raise AssertionError(case)
    return bundle


@pytest.mark.parametrize("case", (
    "schema_version", "status", "missing_required", "integer_git_version",
    "integer_case_sensitive", "invalid_home_placeholder", "empty_evidence",
    "empty_service_manager_observed", "additional_property", "capability_min_items",
    "integer_writable_temp", "integer_platform_os", "empty_provider",
))
def test_schema_and_stdlib_validator_differential_negative_matrix(case, tmp_path):
    bundle = _invalid_bundle(case)
    validator = Draft202012Validator(
        _schema(), format_checker=Draft202012Validator.FORMAT_CHECKER)
    assert list(validator.iter_errors(bundle)), case
    with pytest.raises(ConformanceError):
        validate_bundle(bundle)
    input_path = tmp_path / (case + ".json")
    output_path = tmp_path / (case + "-conformed.json")
    input_path.write_text(json.dumps(bundle), encoding="utf-8")
    result = subprocess.run([
        sys.executable, str(CONFORMANCE), "--input", str(input_path),
        "--output", str(output_path),
    ], check=False, capture_output=True, text=True)
    assert result.returncode != 0
    assert not output_path.exists()


@pytest.mark.parametrize(("case", "value"), (
    ("platform_version", "build ReviewAlice 1.2.3"),
    ("git_version", "git version ReviewAlice 2.54.0"),
    ("provider", "ReviewAlice"),
    ("warning", "ReviewAlice@review.invalid:repo/project"),
))
def test_direct_malicious_bundle_cannot_bypass_privacy_boundary(
        tmp_path, case, value):
    bundle = collect_bundle(
        "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
    if case == "platform_version":
        bundle["platform"]["version"] = value
    elif case == "git_version":
        bundle["git"]["version"] = value
    elif case == "provider":
        bundle["capabilities"][0]["provider"] = value
    else:
        bundle["warnings"] = [value]

    validator = Draft202012Validator(
        _schema(), format_checker=Draft202012Validator.FORMAT_CHECKER)
    assert list(validator.iter_errors(bundle)), case
    with pytest.raises(ConformanceError):
        validate_bundle(bundle)
    input_path = tmp_path / (case + ".json")
    output_path = tmp_path / (case + "-conformed.json")
    input_path.write_text(json.dumps(bundle), encoding="utf-8")
    result = subprocess.run([
        sys.executable, str(CONFORMANCE), "--input", str(input_path),
        "--output", str(output_path),
    ], check=False, capture_output=True, text=True)
    assert result.returncode != 0
    assert "ReviewAlice" not in result.stderr
    assert not output_path.exists()


def test_service_manager_whitespace_matches_schema_min_length_semantics():
    bundle = collect_bundle(
        "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
    bundle["service_manager"]["observed"] = "   "
    Draft202012Validator(
        _schema(), format_checker=Draft202012Validator.FORMAT_CHECKER).validate(bundle)
    assert validate_bundle(bundle)


@pytest.mark.parametrize(("case", "reason"), (
    ("git", "GIT_CAPABILITY_CONTRADICTION"),
    ("platform", "PLATFORM_IDENTITY_CONTRADICTION"),
    ("architecture", "ARCHITECTURE_CONTRADICTION"),
))
def test_cross_field_contradictions_fail_closed_without_output(tmp_path, case, reason):
    bundle = collect_bundle(
        "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
    if case == "git":
        next(item for item in bundle["capabilities"]
             if item["id"] == "GIT_CAPABILITY")["status"] = "UNAVAILABLE"
    elif case == "platform":
        next(item for item in bundle["capabilities"]
             if item["id"] == "PLATFORM_IDENTITY")["observed_value"] = "OtherOS"
    else:
        next(item for item in bundle["capabilities"]
             if item["id"] == "ARCHITECTURE")["observed_value"] = "other-arch"
    input_path = tmp_path / (case + ".json")
    output_path = tmp_path / (case + "-conformed.json")
    input_path.write_text(json.dumps(bundle), encoding="utf-8")
    result = subprocess.run([
        sys.executable, str(CONFORMANCE), "--input", str(input_path),
        "--output", str(output_path),
    ], check=False, capture_output=True, text=True)
    assert result.returncode != 0
    assert reason in result.stderr
    assert not output_path.exists()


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


def test_git_broken_executable_and_not_repository_are_distinct(tmp_path):
    broken, broken_git = _probe_git(
        tmp_path, which=lambda _name: "/system/git",
        runner=lambda _argv, cwd: (SimpleNamespace(returncode=2, stdout=""), None))
    assert broken["status"] == "BROKEN"
    assert broken_git["repository_state"] == "UNKNOWN"

    calls = []

    def not_repository_runner(argv, cwd):
        calls.append(tuple(argv))
        if argv[-1] == "--version":
            return SimpleNamespace(returncode=0, stdout="git version test\n", stderr=""), None
        return SimpleNamespace(
            returncode=128, stdout="", stderr="fatal: not a git repository"), None

    available, available_git = _probe_git(
        tmp_path, which=lambda _name: "/system/git", runner=not_repository_runner)
    assert available["status"] == "SATISFIED"
    assert available_git["availability"] == "SATISFIED"
    assert available_git["repository_state"] == "NOT_REPOSITORY"
    assert len(calls) == 2


def test_git_repository_and_bare_repository_are_classified(tmp_path):
    def repository_runner(argv, cwd):
        if argv[-1] == "--version":
            return SimpleNamespace(returncode=0, stdout="git version test", stderr=""), None
        return SimpleNamespace(returncode=0, stdout="true", stderr=""), None

    capability, git = _probe_git(
        tmp_path, which=lambda _name: "/system/git", runner=repository_runner)
    assert capability["status"] == "SATISFIED"
    assert git["repository_state"] == "INSIDE_WORK_TREE"

    def bare_runner(argv, cwd):
        if argv[-1] == "--version":
            return SimpleNamespace(returncode=0, stdout="git version test", stderr=""), None
        if argv[-1] == "--is-inside-work-tree":
            return SimpleNamespace(returncode=0, stdout="false", stderr=""), None
        return SimpleNamespace(returncode=0, stdout="true", stderr=""), None

    capability, git = _probe_git(
        tmp_path, which=lambda _name: "/system/git", runner=bare_runner)
    assert capability["status"] == "SATISFIED"
    assert git["repository_state"] == "BARE_REPOSITORY"


@pytest.mark.parametrize(("failure", "error", "errno_class"), (
    ("config", None, "UNEXPECTED_RESULT"),
    ("timeout", "TIMEOUT", "TIMEOUT"),
))
def test_git_rev_parse_failure_is_broken_unknown(tmp_path, failure, error, errno_class):
    def runner(argv, cwd):
        if argv[-1] == "--version":
            return SimpleNamespace(returncode=0, stdout="git version test", stderr=""), None
        if error:
            return None, error
        return SimpleNamespace(
            returncode=128, stdout="", stderr="fatal: bad config value"), None

    capability, git = _probe_git(
        tmp_path, which=lambda _name: "/system/git", runner=runner)
    assert capability["status"] == "BROKEN"
    assert capability["reason_code"] == "GIT_REV_PARSE_FAILED"
    assert capability["errno_class"] == errno_class
    assert git["availability"] == "BROKEN"
    assert git["repository_state"] == "UNKNOWN"
    assert capability["status"] != "NOT_APPLICABLE"


def test_cleanup_failure_is_visible_safe_and_schema_valid():
    captured = {}

    def denied(path):
        captured["path"] = path
        raise PermissionError(errno.EACCES, "delete denied", str(path))

    capabilities, filesystem = _probe_filesystem(remover=denied)
    try:
        assert captured["path"].exists()
        assert filesystem["cleanup"] == {
            "status": "FAILED", "reason_code": "SCRATCH_CLEANUP_PERMISSIONERROR"}
        bundle = collect_bundle(
            "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
        bundle["filesystem"] = filesystem
        by_id = {item["id"]: item for item in bundle["capabilities"]}
        by_id.update(capabilities)
        bundle["capabilities"] = [by_id[item] for item in CAPABILITY_IDS]
        bundle["warnings"] = [filesystem["cleanup"]["reason_code"]]
        assert validate_bundle(bundle)
        Draft202012Validator(
            _schema(), format_checker=Draft202012Validator.FORMAT_CHECKER).validate(bundle)
        encoded = json.dumps(bundle)
        assert str(captured["path"]) not in encoded
    finally:
        shutil.rmtree(captured["path"])


def test_sqlite_missing_is_unavailable_and_other_bundle_observation_continues(monkeypatch):
    def missing(_name):
        raise ModuleNotFoundError("sqlite3 unavailable")

    capability = _probe_sqlite(importer=missing)
    assert capability["status"] == "UNAVAILABLE"
    assert capability["reason_code"] == "SQLITE_MODULE_UNAVAILABLE"

    monkeypatch.setattr(platform_probe, "_probe_sqlite", lambda: capability)
    bundle = collect_bundle(
        "L0_STATIC", cwd=ROOT, observed_at="2026-09-09T00:00:00.000Z")
    sqlite_capability = next(
        item for item in bundle["capabilities"] if item["id"] == "SQLITE_CAPABILITY")
    assert sqlite_capability["status"] == "UNAVAILABLE"
    assert len(bundle["capabilities"]) == len(CAPABILITY_IDS)
    assert validate_bundle(bundle)


def test_sqlite_present_but_operation_failure_is_broken():
    module = SimpleNamespace(
        sqlite_version="test",
        connect=lambda _target: (_ for _ in ()).throw(OSError("query failed")),
    )
    capability = _probe_sqlite(module)
    assert capability["status"] == "BROKEN"
    assert capability["reason_code"] == "SQLITE_OPERATION_FAILED"
    assert capability["errno_class"] == "EXECUTION_ERROR"


@pytest.mark.parametrize(("error_number", "status", "errno_class"), (
    (getattr(errno, "ENOTSUP", 95), "UNAVAILABLE", "KNOWN_UNSUPPORTED"),
    (errno.EPERM, "UNAVAILABLE", "PERMISSION_DENIED"),
    (errno.EIO, "BROKEN", "UNEXPECTED_IO_FAILURE"),
))
def test_symlink_errno_classification(monkeypatch, error_number, status, errno_class):
    def fail_symlink(_target, _link):
        raise OSError(error_number, "synthetic symlink failure")

    monkeypatch.setattr(platform_probe.os, "symlink", fail_symlink)
    capabilities, filesystem = _probe_filesystem()
    capability = capabilities["SYMLINK_CAPABILITY"]
    assert capability["status"] == status
    assert capability["errno_class"] == errno_class
    assert capability["reason_code"] in (
        "SYMLINK_KNOWN_UNAVAILABLE", "SYMLINK_EXECUTION_FAILED")
    assert filesystem["symlink"] == status


def test_probe_cli_io_failure_is_structured_and_has_no_traceback_or_path(tmp_path):
    missing_parent = tmp_path / "missing parent" / "bundle.json"
    result = subprocess.run([
        sys.executable, str(PROBE), "--output", str(missing_parent),
    ], cwd=tmp_path, shell=False, check=False, capture_output=True, text=True)
    assert result.returncode != 0
    error = json.loads(result.stderr)
    assert error["status"] == "HARNESS_FAILURE"
    assert error["code"] == "PROBE_EXECUTION_FAILED"
    assert "Traceback" not in result.stderr
    assert str(Path.home()).casefold() not in result.stderr.casefold()
    assert str(tmp_path).casefold() not in result.stderr.casefold()


def test_probe_cli_write_denied_is_structured_without_raw_exception(
        tmp_path, monkeypatch, capsys):
    def denied(_self, _data, **_kwargs):
        raise PermissionError(errno.EACCES, "write denied", str(tmp_path / "private"))

    monkeypatch.setattr(Path, "write_text", denied)
    assert platform_probe.main(["--output", str(tmp_path / "bundle.json")]) == 2
    captured = capsys.readouterr()
    error = json.loads(captured.err)
    assert error["status"] == "HARNESS_FAILURE"
    assert error["category"] == "PERMISSIONERROR"
    assert "Traceback" not in captured.err
    assert str(tmp_path).casefold() not in captured.err.casefold()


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
