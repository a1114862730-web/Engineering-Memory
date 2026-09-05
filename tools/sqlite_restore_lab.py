"""Isolated SQLite restore field trial. Never reads the installed EMH store."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time
import multiprocessing

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT, ROOT / "console", ROOT / "tests" / "runtime"):
    sys.path.insert(0, str(entry))

from readmodel_fixture_world import build_world
from runtime.engine import JournalEngine
from runtime.jcs import canonical_json


def manifest(root):
    root = Path(root).resolve()
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def clone(seed, destination):
    seed, destination = Path(seed).resolve(), Path(destination).resolve()
    if destination.exists():
        raise ValueError("lab destination must be new")
    shutil.copytree(seed, destination)
    assert manifest(seed) == manifest(destination), "EXACT_SEED_COPY_MISMATCH"
    return destination


def freeze_seed(destination):
    destination = Path(destination)
    if destination.exists():
        raise ValueError("seed must be new")
    world = build_world(destination / "canonical")
    identity = world["ids"]
    world["eng"].close()
    world["proj"].close()
    (destination / "identity.json").write_text(
        json.dumps(identity, sort_keys=True), encoding="utf-8")
    return manifest(destination)


def oracle(engine):
    entities = {key: engine.state.get(key) for key in sorted(engine.state.entity_ids())}
    return {"state_digest": engine.state.aggregate_digest(),
            "entity_ids": sorted(entities), "canonical_json": canonical_json(entities),
            "revision": engine.canonical_revision(), "head": engine.head}


def opened(root, fast=False):
    engine = JournalEngine(str(Path(root) / "canonical"))
    start = time.perf_counter()
    if fast:
        from ingestion.projection_restore import open_canonical
        stats = open_canonical(engine, read_only=True, enabled=True)
    else:
        stats = engine.open(read_only=True)
    elapsed = (time.perf_counter() - start) * 1000
    try:
        return oracle(engine), {"total_ms": elapsed, **stats}
    finally:
        engine.close()


def gateway_for(root):
    from console_runtime.orchestrator import OrchestratorGateway
    root = Path(root).resolve()
    if root == ROOT or root.name == "Engineering-Memory":
        raise ValueError("explicit isolated store required")
    return OrchestratorGateway(canonical_root_dir=str(root / "canonical"),
        run_dir_path=str(root / "run"), readmodel_dir_path=str(root / "readmodel"),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT")


def receipt_for(task):
    return {"receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
        "project_id": "project:sandbox-alpha", "goal_id": "GOAL-RESTORE-LAB",
        "task_id": task, "actor": "WEB_CHATGPT", "actor_role": "ORCHESTRATOR",
        "receipt_type": "CONSTRUCTION", "baseline": {"revision": None, "starting_state": {}},
        "outcome": {"result": "PASS", "resulting_state": {"status": "LAB_RECORDED"}},
        "facts": [{"fact": "Isolated synthetic receipt workload " + task}],
        "decisions": [], "friction": [], "verification": [{"test": "lab", "result": "PASS"}],
        "unresolved": [], "next_actions": [], "constraints": ["ISOLATED_TEST_ONLY"],
        "evidence": [], "git": {"before": None, "after": None}}


def receipt_worker(root, fast, index, barrier, output, crash=None):
    from ingestion.projection_restore import restore_mode, measure_restore
    from runtime.sqlite_projection import SQLiteProjection
    from runtime.fts5_discovery import Fts5DiscoveryIndex
    from runtime.readmodel_builder import ReadModelBuilder
    os.environ["EMH_PIPELINE_TELEMETRY"] = "1"  # child process only
    gateway = gateway_for(root)
    def cut():
        os._exit(91)
    def after(cls, name):
        original = getattr(cls, name)
        def invoke(*args, **kwargs):
            value = original(*args, **kwargs)
            cut()
            return value
        setattr(cls, name, invoke)
    if crash == "after_journal_append":
        after(JournalEngine, "append_event")
    elif crash == "before_checkpoint":
        JournalEngine.create_checkpoint = lambda *a, **k: cut()
    elif crash == "after_checkpoint":
        after(JournalEngine, "create_checkpoint")
    elif crash in ("during_sqlite_commit", "sqlite_wal_recovery"):
        original = SQLiteProjection._apply_transaction
        class ConnectionCut:
            def __init__(self, conn): self.conn = conn
            def execute(self, statement, *args, **kwargs):
                if statement == "COMMIT" and crash == "during_sqlite_commit": cut()
                result = self.conn.execute(statement, *args, **kwargs)
                if statement == "COMMIT": cut()
                return result
            def __getattr__(self, key): return getattr(self.conn, key)
        def transaction(proj, event):
            proj._conn = ConnectionCut(proj._conn)
            return original(proj, event)
        SQLiteProjection._apply_transaction = transaction
    elif crash == "after_sqlite_before_fts":
        Fts5DiscoveryIndex.sync = lambda *a, **k: cut()
    elif crash == "after_fts_before_readmodel":
        ReadModelBuilder.build = lambda *a, **k: cut()
    if barrier is not None:
        barrier.wait(timeout=120)
    start = time.perf_counter()
    with restore_mode(fast), measure_restore() as restores:
        result = gateway.submit_engineering_receipt(receipt_for("WORKER-%d" % index), transport="CLI")
    if crash == "process_restart": cut()
    payload = {"elapsed_ms": (time.perf_counter() - start) * 1000,
        "ingestion_status": result.get("ingestion_status"), "reason_code": result.get("reason_code"),
        "canonical_effect": result.get("canonical_effect"), "telemetry": result.get("telemetry"),
        "restores": restores}
    Path(output).write_text(json.dumps(payload, indent=2), encoding="utf-8")


def crash_trial(root, fast, case):
    ctx = multiprocessing.get_context("spawn")
    worker = ctx.Process(target=receipt_worker,
        args=(str(root), fast, 0, None, str(root / "child.json"), case))
    worker.start()
    worker.join(120)
    if worker.is_alive():
        worker.terminate()
        worker.join()
        raise RuntimeError("BOUNDED_CRASH_WORKER_TIMEOUT")
    assert worker.exitcode == 91, (case, worker.exitcode)
    def outcome(enabled):
        try:
            value, stats = opened(root, enabled)
            return value, stats
        except Exception as exc:
            return None, {"path": "FAIL_CLOSED", "error_type": type(exc).__name__}
    baseline, base_stats = outcome(False)
    actual, stats = outcome(True)
    assert (baseline is None) == (actual is None), (case, base_stats, stats)
    if actual is not None:
        assert actual == baseline
    return {"case": case, "crash_exit": worker.exitcode,
        "canonical_authority": "EXISTING_JOURNAL", "equivalence": "EXACT" if actual else "BOTH_FAIL_CLOSED",
        "fastpath_allowed": stats.get("projection_restore", {}).get("path") in ("DIRECT_RESTORE", "RESTORE_PLUS_TAIL"),
        "fallback": stats.get("projection_restore", {}).get("fallback_reason"),
        "user_visible_result": "READABLE" if actual else "FAIL_CLOSED", "restore": stats}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lab", required=True, type=Path)
    args = parser.parse_args()
    lab = args.lab.resolve()
    if ROOT.name != "Engineering-Memory-wt-sqlite-restore-fastpath":
        raise SystemExit("ISOLATED_WORKTREE_REQUIRED")
    if not lab.is_relative_to(ROOT / "sandbox") or lab.exists():
        raise SystemExit("NEW_ISOLATED_LAB_DIRECTORY_REQUIRED")
    lab.mkdir(parents=True)
    seed = lab / "seed"
    hashes = freeze_seed(seed)
    a, b = clone(seed, lab / "baseline"), clone(seed, lab / "experiment")
    left, ta = opened(a)
    right, tb = opened(b)
    assert left == right
    assert hashes == manifest(seed)
    result = {"seed_manifest": hashes, "differential": "EXACT",
              "baseline": ta, "experiment": tb, "prototype": False}
    (lab / "report.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({"differential": "EXACT", "seed_files": len(hashes)}))


if __name__ == "__main__":
    main()
