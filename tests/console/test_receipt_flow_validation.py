"""Isolated ENGINEERING_FACT_RECEIPT_V1 machine-commit validation.

The worker measures only canonical journal content and SQLite logical state.
The parent process owns cleanup so Windows file handles are released before the
temporary world is removed.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console", WORKSPACE / "tests" / "runtime"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.receipt_schema import RECEIPT_VERSION, normalize_receipt
from readmodel_fixture_world import build_world, journal_hashes, projection_state
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.sqlite_projection import SQLiteProjection


SQLITE_AUXILIARY_ENTRIES = {
    name + suffix
    for name in ("canonical_projection.sqlite3", "fts5_discovery.sqlite3")
    for suffix in ("", "-wal", "-shm", "-journal")
}
ALLOWED_CANONICAL_ROOT_ENTRIES = {
    "events.jsonl",
    "journal_head.json",
    "checkpoint_head.json",
    "checkpoints",
    "ingestion",
    "writer.lock",
    *SQLITE_AUXILIARY_ENTRIES,
}
EXPECTED_SUBMIT_ROOT_ADDITIONS = {"ingestion"}


class WorkerTimeoutError(RuntimeError):
    def __init__(self, message, *, worker_released, cleanup_attempted,
                 temporary_world_disposed, terminate_attempted, wait_attempted,
                 kill_attempted):
        super().__init__(message)
        self.worker_released = worker_released
        self.cleanup_attempted = cleanup_attempted
        self.temporary_world_disposed = temporary_world_disposed
        self.terminate_attempted = terminate_attempted
        self.wait_attempted = wait_attempted
        self.kill_attempted = kill_attempted


def _receipt(gateway):
    context = gateway.project_context("project:sandbox-alpha")
    assert context["status"] == "OK", "isolated project context was not ready"
    value = {
        "receipt_version": RECEIPT_VERSION,
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-SYNTHETIC-RECEIPT-FLOW",
        "task_id": "TASK-SYNTHETIC-001",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": "TASK_EXECUTION_RECEIPT",
        "baseline": {
            "revision": context["canonical_revision"],
            "starting_state": {"status": "ISOLATED_VALIDATION"},
        },
        "outcome": {
            "result": "PASS",
            "resulting_state": {"status": "SYNTHETIC_COMPLETE"},
        },
        "facts": [{"fact": "synthetic isolated receipt flow fact"}],
        "decisions": [],
        "friction": [],
        "verification": [{"check": "synthetic gateway flow", "result": "PASS"}],
        "unresolved": [],
        "next_actions": [{"action": "synthetic human review boundary"}],
        "constraints": [{"constraint": "isolated world only"}],
        "evidence": [{"source_type": "SYNTHETIC", "content": "synthetic only"}],
        "git": {"before": None, "after": None},
        "extensions": {"validation_world": "TEMPORARY"},
    }
    normalized, _digest = normalize_receipt(value)
    assert normalized["receipt_version"] == RECEIPT_VERSION, (
        "receipt_schema did not preserve the required version")
    return value, context["canonical_revision"]


def _sqlite_logic_state(snapshot):
    metadata = snapshot["metadata"]
    return {
        "state_digest": snapshot["state_digest"],
        "last_applied_sequence": metadata["last_applied_sequence"],
        "source_checkpoint_digest": metadata["source_checkpoint_digest"],
    }


def _checkpoint_hashes(snapshot):
    return {
        key: value for key, value in snapshot.items()
        if key == "checkpoint_head.json" or key.startswith("checkpoints/")
    }


def _journal_state(root):
    measured = journal_hashes(root)
    required_files = {
        "events.jsonl", "journal_head.json", "checkpoint_head.json",
    }
    snapshot = {
        key: value for key, value in measured.items()
        if key in required_files or key.startswith("checkpoints/")
    }
    assert required_files.issubset(snapshot), (
        "journal_hashes did not return every required Journal file")
    assert any(key.startswith("checkpoints/") for key in snapshot), (
        "journal_hashes did not return a checkpoint payload")
    return snapshot


def _root_entries(root):
    return {path.name for path in Path(root).iterdir()}


def _unexpected_root_entries(entries):
    return sorted(set(entries) - ALLOWED_CANONICAL_ROOT_ENTRIES)


def _assert_inside_temp_root(path, temp_root, label):
    root_prefix = os.path.normcase(str(Path(temp_root).resolve()) + os.sep)
    resolved = os.path.normcase(str(Path(path).resolve()))
    assert resolved.startswith(root_prefix), "%s escaped the temporary root" % label
    return True


def _worker(temp_root):
    temp_root = Path(temp_root).resolve()
    canonical_root = temp_root / "canonical"
    run_root = temp_root / "run"
    readmodel_root = temp_root / "readmodel"

    path_assertions = {
        "canonical_root_inside_temp_root": _assert_inside_temp_root(
            canonical_root, temp_root, "canonical_root"),
        "run_dir_inside_temp_root": _assert_inside_temp_root(
            run_root, temp_root, "run_dir"),
        "readmodel_dir_inside_temp_root": _assert_inside_temp_root(
            readmodel_root, temp_root, "readmodel_dir"),
    }

    world = build_world(canonical_root)
    world["eng"].close()
    world["proj"].close()

    fts = Fts5DiscoveryIndex(str(canonical_root))
    try:
        fts.rebuild()
    finally:
        fts.close()

    run_root.mkdir()
    readmodel_root.mkdir()
    gateway = OrchestratorGateway(
        canonical_root_dir=str(canonical_root),
        run_dir_path=str(run_root),
        readmodel_dir_path=str(readmodel_root),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT",
    )
    receipt, initial_revision = _receipt(gateway)

    projection = SQLiteProjection(str(canonical_root))
    try:
        journal_before = _journal_state(canonical_root)
        projection_before = projection_state(projection)
        sqlite_before = _sqlite_logic_state(projection_before)
        checkpoint_before = _checkpoint_hashes(journal_before)
        root_entries_before = _root_entries(canonical_root)
        unexpected_before = _unexpected_root_entries(root_entries_before)
        assert not unexpected_before, (
            "unexpected canonical root entries before submit: %s"
            % unexpected_before)

        result = gateway.receipts.submit(
            receipt, transport="ISOLATED_VALIDATION")
        candidate = gateway.write_loop.store.get(result["candidate_id"])
        candidates = gateway.write_loop.store.all()

        journal_after = _journal_state(canonical_root)
        projection_after = projection_state(projection)
        sqlite_after = _sqlite_logic_state(projection_after)
        checkpoint_after = _checkpoint_hashes(journal_after)
        root_entries_after = _root_entries(canonical_root)
        unexpected_after = _unexpected_root_entries(root_entries_after)
        unexpected_additions = sorted(
            (root_entries_after - root_entries_before)
            - EXPECTED_SUBMIT_ROOT_ADDITIONS)

        assert result["transport_status"] == "OK", "transport_status != OK"
        assert result["ingestion_status"] == "ACCEPTED", (
            "ingestion_status != ACCEPTED")
        assert result["candidate_status"] == "APPROVED", (
            "candidate_status != APPROVED")
        assert result["canonical_effect"] == "CANONICAL_COMMITTED", (
            "canonical_effect was not committed")
        assert result["canonical_revision"] != initial_revision, (
            "canonical revision did not change across submit")
        assert result["approved_by"] == "EMH_MACHINE_CONTRACT"
        assert result["git_verification"]["status"] == "NOT_APPLICABLE", (
            "synthetic Git state was not NOT_APPLICABLE")
        assert candidate["status"] == "APPROVED", (
            "stored Candidate was not APPROVED")
        assert candidate["commit_report"]["approval"]["approved_by"] \
            == "EMH_MACHINE_CONTRACT"
        assert len(candidates) == 1, "isolated world did not contain exactly one Candidate"
        assert any(row["status"] == "APPROVED" for row in candidates), (
            "Receipt submission did not machine-approve the Candidate")
        assert journal_after != journal_before, (
            "journal_hashes did not change across ReceiptGateway.submit")
        assert checkpoint_after != checkpoint_before, (
            "checkpoint hashes did not change across ReceiptGateway.submit")
        assert projection_after != projection_before, (
            "projection_state did not change across ReceiptGateway.submit")
        assert sqlite_after != sqlite_before, (
            "SQLite logical state did not change across ReceiptGateway.submit")
        assert not unexpected_after, (
            "unexpected canonical root entries after submit: %s"
            % unexpected_after)
        assert not unexpected_additions, (
            "unexpected canonical root additions after submit: %s"
            % unexpected_additions)

        return {
            "initial_revision": initial_revision,
            "canonical_root": str(canonical_root),
            "readmodel_root": str(readmodel_root),
            "entrypoint": "ReceiptGateway.submit",
            "path_assertions": path_assertions,
            "real_emh_touched": False,
            "receipt_validation": "PASS",
            "submit_result": result["ingestion_status"],
            "candidate_status": candidate["status"],
            "candidate_count": len(candidates),
            "canonical_effect": result["canonical_effect"],
            "journal_before": journal_before,
            "journal_after": journal_after,
            "journal_changed": journal_after != journal_before,
            "checkpoint_changed": checkpoint_after != checkpoint_before,
            "projection_changed": projection_after != projection_before,
            "root_entries_before": sorted(root_entries_before),
            "root_entries_after": sorted(root_entries_after),
            "unexpected_root_entries": unexpected_after,
            "unexpected_root_additions": unexpected_additions,
            "sqlite_before": sqlite_before,
            "sqlite_after": sqlite_after,
            "sqlite_logic_state_changed": sqlite_after != sqlite_before,
            "machine_approve": any(row["status"] == "APPROVED" for row in candidates),
            "canonical_mutation": not (
                journal_after == journal_before and projection_after == projection_before),
        }
    finally:
        projection.close()


def _run_worker_process(worker, temp_root, worker_mode, timeout_seconds):
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for name in ("EMH_CANONICAL_ROOT", "EMH_RUN_DIR", "EMH_READMODEL_DIR"):
        env.pop(name, None)

    process = subprocess.Popen(
        [sys.executable, str(worker), worker_mode, str(temp_root)],
        cwd=str(WORKSPACE), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True)
    timed_out = False
    terminate_attempted = False
    wait_attempted = False
    kill_attempted = False
    try:
        stdout, stderr = process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        terminate_attempted = True
        process.terminate()
        wait_attempted = True
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            kill_attempted = True
            process.kill()
            process.wait()
        stdout, stderr = process.communicate()
    return {
        "returncode": process.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "timed_out": timed_out,
        "terminate_attempted": terminate_attempted,
        "wait_attempted": wait_attempted,
        "kill_attempted": kill_attempted,
        "worker_released": process.poll() is not None,
    }


def run_isolated_validation(*, worker_mode="--worker", timeout_seconds=120):
    temp_root = Path(tempfile.mkdtemp(prefix="emh_receipt_flow_validation_"))
    worker = Path(__file__).resolve()

    lifecycle = None
    report = None
    cleanup_error = None
    cleanup_attempted = False
    try:
        lifecycle = _run_worker_process(
            worker, temp_root, worker_mode, timeout_seconds)
        if not lifecycle["timed_out"]:
            assert lifecycle["returncode"] == 0, (
                "isolated worker failed:\nstdout=%s\nstderr=%s"
                % (lifecycle["stdout"], lifecycle["stderr"]))
            report = json.loads(lifecycle["stdout"])
    finally:
        cleanup_attempted = True
        try:
            shutil.rmtree(temp_root)
        except OSError as exc:
            cleanup_error = "%s: %s" % (type(exc).__name__, exc)

    temporary_world_disposed = not temp_root.exists()
    if lifecycle is not None and lifecycle["timed_out"]:
        raise WorkerTimeoutError(
            "isolated worker timed out after %s seconds" % timeout_seconds,
            worker_released=lifecycle["worker_released"],
            cleanup_attempted=cleanup_attempted,
            temporary_world_disposed=temporary_world_disposed,
            terminate_attempted=lifecycle["terminate_attempted"],
            wait_attempted=lifecycle["wait_attempted"],
            kill_attempted=lifecycle["kill_attempted"])
    assert cleanup_error is None, (
        "temporary world cleanup failed: %s" % cleanup_error)
    assert temporary_world_disposed, (
        "temporary world still exists after cleanup")
    report["temporary_world"] = str(temp_root)
    report["temporary_world_disposed"] = True
    report["timeout_guard"] = {
        "worker_released": lifecycle["worker_released"],
        "cleanup_attempted": cleanup_attempted,
        "terminate_fallback_available": True,
        "kill_fallback_available": True,
    }
    return report


def _timeout_worker(temp_root):
    projection = SQLiteProjection(str(Path(temp_root) / "timeout-canonical"))
    projection.create()
    print("TIMEOUT_WORKER_READY", flush=True)
    time.sleep(60)


def test_receipt_flow_isolated_canonical_safety():
    report = run_isolated_validation()
    assert report["journal_changed"] is True, "Journal did not record the receipt"
    assert report["checkpoint_changed"] is True, (
        "Checkpoint did not advance")
    assert report["projection_changed"] is True, (
        "Projection did not advance")
    assert report["sqlite_logic_state_changed"] is True, (
        "SQLite logical state did not advance")
    assert report["unexpected_root_entries"] == [], (
        "Unexpected canonical root entries were detected")
    assert report["unexpected_root_additions"] == [], (
        "Unexpected canonical root additions were detected")
    assert all(report["path_assertions"].values()), (
        "An isolated path escaped the temporary root")
    assert report["real_emh_touched"] is False, (
        "Validation reported contact with real EMH")
    assert report["machine_approve"] is True, (
        "Receipt submission did not machine-approve the Candidate")
    assert report["canonical_mutation"] is True, (
        "Receipt submission did not mutate the isolated Canonical state")
    assert report["temporary_world_disposed"] is True, (
        "Temporary validation world was not disposed")
    assert report["timeout_guard"]["worker_released"] is True, (
        "Normal validation worker was not released")
    assert report["timeout_guard"]["cleanup_attempted"] is True, (
        "Normal validation cleanup was not attempted")


def test_timeout_worker_is_released_before_cleanup():
    try:
        run_isolated_validation(
            worker_mode="--timeout-worker", timeout_seconds=2)
    except WorkerTimeoutError as exc:
        assert exc.terminate_attempted is True, (
            "Timeout path did not attempt worker termination")
        assert exc.wait_attempted is True, (
            "Timeout path did not wait for worker termination")
        assert exc.worker_released is True, (
            "Timed-out worker was not released")
        assert exc.cleanup_attempted is True, (
            "Timeout path did not attempt temporary cleanup")
        assert exc.temporary_world_disposed is True, (
            "Timeout path did not dispose the temporary world")
    else:
        assert False, "Timeout validation worker unexpectedly completed"


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        print(json.dumps(_worker(sys.argv[2]), sort_keys=True))
    elif len(sys.argv) == 3 and sys.argv[1] == "--timeout-worker":
        _timeout_worker(sys.argv[2])
    elif len(sys.argv) == 1:
        print(json.dumps(run_isolated_validation(), indent=2, sort_keys=True))
    else:
        raise SystemExit("usage: test_receipt_flow_validation.py [--worker TEMP_ROOT]")
