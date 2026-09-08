import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import zipfile

from jsonschema import Draft202012Validator, ValidationError
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime.distribution import DistributionRoots
from console_runtime.preflight import evaluate_preflight
from scripts.phase2_build_private_runtime import build_candidate, SOURCE_DIRECTORIES


def _roots(tmp_path, create_data=False, create_runtime=False):
    base = tmp_path / "foundation layout with spaces"
    install = base / "install"
    resource = base / "resource"
    install.mkdir(parents=True)
    (resource / "schema" / "v0.1").mkdir(parents=True)
    interpreter = install / "python.exe"
    interpreter.write_bytes(b"candidate")
    data = base / "data"
    runtime = base / "runtime"
    if create_data:
        data.mkdir()
    if create_runtime:
        runtime.mkdir()
    return DistributionRoots.resolve(
        install_root=install, resource_root=resource, data_root=data,
        runtime_root=runtime, config_root=base / "config"), interpreter


def _snapshot(root):
    if not root.exists():
        return []
    return sorted((str(path.relative_to(root)), path.stat().st_size,
                   hashlib.sha256(path.read_bytes()).hexdigest())
                  for path in root.rglob("*") if path.is_file())


def _build_fixture_candidate(tmp_path):
    repository = Path(__file__).resolve().parents[2]
    source_root = tmp_path / "fixture source with spaces"
    for name in SOURCE_DIRECTORIES:
        (source_root / name).mkdir(parents=True)
    (source_root / "schema" / "v0.1").mkdir()
    source_schema = source_root / "schemas" / "EMH_PREFLIGHT_CONTRACT_V1.schema.json"
    source_schema.write_bytes(
        (repository / "schemas" / source_schema.name).read_bytes())
    archive = tmp_path / "python-3.11.9-embed-amd64.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("python.exe", b"fixture")
        handle.writestr("python311._pth", b"python311.zip\n")
        handle.writestr("python311.zip", b"fixture")
    site_packages = tmp_path / "site packages"
    site_packages.mkdir()
    candidate = tmp_path / "candidate resource root with spaces"
    build_candidate(
        archive_path=archive,
        archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        runtime_source="fixture", runtime_version="3.11.9",
        source_root=source_root, site_packages=site_packages,
        output_root=candidate)
    return candidate, source_schema, source_root


def test_missing_data_and_runtime_roots_are_not_created_and_output_is_stable(tmp_path):
    roots, interpreter = _roots(tmp_path)
    before = _snapshot(tmp_path)
    results = [evaluate_preflight(
        roots=roots, mode="RELEASE", deployment_profile="CORE_ONLY",
        interpreter=interpreter, emh_version="phase2") for _ in range(10)]
    assert results == [results[0]] * 10
    assert roots.data_root.exists() is False
    assert roots.runtime_root.exists() is False
    assert _snapshot(tmp_path) == before
    assert results[0]["preflight"]["status"] == "DEGRADED"
    assert "READY" not in json.dumps(results[0])


def test_existing_sqlite_is_opened_without_wal_shm_or_byte_change(tmp_path):
    roots, interpreter = _roots(tmp_path, create_data=True, create_runtime=True)
    canonical = roots.data_root / "canonical-main"
    canonical.mkdir()
    database = canonical / "canonical_projection.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE proof(value TEXT)")
        connection.execute("INSERT INTO proof VALUES ('unchanged')")
    before = database.read_bytes()
    before_tree = _snapshot(tmp_path)
    for _ in range(10):
        result = evaluate_preflight(
            roots=roots, mode="RELEASE", deployment_profile="LOCAL_CONSOLE",
            interpreter=interpreter)
        requirement = next(item for item in result["preflight"]["requirements"]
                           if item["id"] == "SQLITE_PROJECTION_READ_ONLY")
        assert requirement["status"] == "SATISFIED"
    assert database.read_bytes() == before
    assert not Path(str(database) + "-wal").exists()
    assert not Path(str(database) + "-shm").exists()
    assert _snapshot(tmp_path) == before_tree


def test_unreadable_sqlite_result_is_error_without_mutation(tmp_path):
    roots, interpreter = _roots(tmp_path, create_data=True, create_runtime=True)
    canonical = roots.data_root / "canonical-main"
    canonical.mkdir()
    database = canonical / "canonical_projection.sqlite3"
    database.write_bytes(b"not-a-sqlite-database")
    before = _snapshot(tmp_path)
    result = evaluate_preflight(
        roots=roots, mode="RELEASE", deployment_profile="CORE_ONLY",
        interpreter=interpreter)
    assert result["preflight"]["status"] == "ERROR"
    assert _snapshot(tmp_path) == before


def test_candidate_relation_goal_and_lock_state_is_untouched(tmp_path):
    roots, interpreter = _roots(tmp_path, create_data=True, create_runtime=True)
    for name in ("candidates.jsonl", "goal-ledger.jsonl", "relations.jsonl",
                 ".candidates.jsonl.lock", "writer.lock"):
        (roots.data_root / name).write_text(name, encoding="utf-8")
    before = _snapshot(tmp_path)
    evaluate_preflight(
        roots=roots, mode="RELEASE", deployment_profile="CORE_ONLY",
        interpreter=interpreter)
    assert _snapshot(tmp_path) == before


def test_gateway_only_coupling_blocks_only_gateway_profile(tmp_path):
    roots, interpreter = _roots(tmp_path, create_data=True, create_runtime=True)
    core = evaluate_preflight(
        roots=roots, mode="RELEASE", deployment_profile="CORE_ONLY",
        interpreter=interpreter)
    gateway = evaluate_preflight(
        roots=roots, mode="RELEASE", deployment_profile="GATEWAY_ONLY",
        interpreter=interpreter)
    coupling_core = core["preflight"]["requirements"][-1]
    coupling_gateway = gateway["preflight"]["requirements"][-1]
    assert coupling_core["blocking"] is False
    assert core["preflight"]["status"] == "DEGRADED"
    assert coupling_gateway["blocking"] is True
    assert gateway["preflight"]["status"] == "BLOCKED"
    assert gateway["warnings"] == ["GATEWAY_ONLY_EXISTING_TUNNEL_KEY_COUPLING"]


def test_result_matches_preflight_json_schema(tmp_path):
    roots, interpreter = _roots(tmp_path)
    result = evaluate_preflight(
        roots=roots, mode="RELEASE", deployment_profile="CORE_ONLY",
        interpreter=interpreter)
    schema_path = Path(__file__).resolve().parents[2] / "schemas" / "EMH_PREFLIGHT_CONTRACT_V1.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(result)


def test_packaged_preflight_schema_validates_without_source_fallback(tmp_path):
    candidate, source_schema, source_root = _build_fixture_candidate(tmp_path)
    source_schema.unlink()
    roots = DistributionRoots.resolve(
        install_root=candidate, resource_root=candidate,
        data_root=tmp_path / "candidate data", runtime_root=tmp_path / "candidate runtime",
        config_root=tmp_path / "candidate config")
    result = evaluate_preflight(
        roots=roots, mode="RELEASE", deployment_profile="CORE_ONLY",
        interpreter=candidate / "python.exe")
    packaged_schema = (
        roots.resource_root / "schemas" / "EMH_PREFLIGHT_CONTRACT_V1.schema.json")
    schema = json.loads(packaged_schema.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)

    validator.validate(result)
    invalid_missing = json.loads(json.dumps(result))
    invalid_missing.pop("evaluation_id")
    invalid_status = json.loads(json.dumps(result))
    invalid_status["preflight"]["status"] = "READY"
    with pytest.raises(ValidationError):
        validator.validate(invalid_missing)
    with pytest.raises(ValidationError):
        validator.validate(invalid_status)
    assert packaged_schema.is_file()
    assert str(source_root) not in next(candidate.glob("python*._pth")).read_text(
        encoding="utf-8")


def test_cli_preflight_from_foreign_cwd_is_side_effect_free(tmp_path):
    roots, interpreter = _roots(tmp_path)
    foreign = tmp_path / "unrelated working directory"
    foreign.mkdir()
    cli = Path(__file__).resolve().parents[2] / "console" / "emh.py"
    before = _snapshot(tmp_path)
    completed = subprocess.run([
        sys.executable, str(cli), "preflight", "--mode", "RELEASE",
        "--deployment-profile", "CORE_ONLY",
        "--install-root", str(roots.install_root),
        "--resource-root", str(roots.resource_root),
        "--data-root", str(roots.data_root),
        "--runtime-root", str(roots.runtime_root),
        "--config-root", str(roots.config_root),
        "--interpreter", str(interpreter),
    ], cwd=foreign, shell=False, text=True, capture_output=True)
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["preflight"]["status"] == "DEGRADED"
    assert _snapshot(tmp_path) == before
