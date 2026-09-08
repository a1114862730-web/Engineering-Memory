import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime.distribution import DistributionRoots
from console_runtime.preflight import evaluate_preflight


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
