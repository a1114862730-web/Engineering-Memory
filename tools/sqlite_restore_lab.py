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
import statistics
from datetime import datetime, timedelta, timezone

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


def freeze_seed(destination, *, commitment=True):
    destination = Path(destination)
    if destination.exists():
        raise ValueError("seed must be new")
    world = build_world(destination / "canonical")
    identity = world["ids"]
    world["eng"].close()
    world["proj"].close()
    if commitment:
        bind_seed_commitment(destination)
    (destination / "identity.json").write_text(
        json.dumps(identity, sort_keys=True), encoding="utf-8")
    prepare_world(destination)
    return manifest(destination)


def bind_seed_commitment(root):
    """Explicit isolated bootstrap; full proof cost is excluded from restore timing."""
    from runtime.sqlite_projection import SQLiteProjection
    engine = JournalEngine(str(Path(root) / "canonical"))
    engine.open()
    projection = SQLiteProjection(engine.data_dir)
    try:
        engine.publish_state_commitment()
        checkpoint = engine.create_checkpoint()
        projection.open()
        sequence = projection.metadata()["last_applied_sequence"]
        projection.apply_events(engine.journal.events[sequence:])
        projection.bind_checkpoint(checkpoint)
    finally:
        projection.close()
        engine.close()


def prepare_world(root):
    from runtime.sqlite_projection import SQLiteProjection
    from runtime.fts5_discovery import Fts5DiscoveryIndex
    from runtime.readmodel_builder import ReadModelBuilder
    root = Path(root)
    # The synthetic builder owns its complete disposable layout.  Product
    # gateway construction is intentionally observational and must not be used
    # as an implicit run-root initializer.
    (root / "run").mkdir(parents=True, exist_ok=True)
    projection = SQLiteProjection(str(root / "canonical"))
    fts = Fts5DiscoveryIndex(str(root / "canonical"), projection=projection)
    try:
        projection.open()
        fts.rebuild()
        ReadModelBuilder(projection, output_dir=str(root / "readmodel")).build(commit=True)
    finally:
        fts.close()
        projection.close()
    gateway_for(root)


def grow_seed(root, target):
    """Legal synthetic mix: 50% creates, 50% lifecycle history after fixture.

    Seed construction is excluded from timings. Materialize the existing SQLite
    schema from the already validated engine state in one FULL-sync transaction;
    verify and bind the existing checkpoint before freezing. No live data used.
    """
    from runtime.ids import ulid, new_event_id
    from runtime.sqlite_projection import SQLiteProjection
    root = Path(root)
    engine = JournalEngine(str(root / "canonical"))
    engine.open()
    identity = json.loads((root / "identity.json").read_text(encoding="utf-8"))
    memory_key = identity["mem_c"]
    memory_template = engine.state.get(memory_key)[1]
    provenance_template = engine.state.get(identity["prov_a"])[1]
    last_prov = identity["prov_a"]
    while engine.head["last_event_sequence"] < target:
        seq = engine.head["last_event_sequence"] + 1
        if seq % 4 in (0, 1):
            kind = "PROVENANCE" if seq % 4 == 0 else "MEMORY"
            entity = dict(provenance_template if kind == "PROVENANCE" else memory_template)
            entity.pop("entity_digest", None)
            key = ("PROV-" if kind == "PROVENANCE" else "MEM-") + ulid()
            entity["provenance_id" if kind == "PROVENANCE" else "memory_id"] = key
            if kind == "PROVENANCE":
                entity["source_ref"] = "lab:synthetic-evidence-%d" % seq
                last_prov = key
            else:
                entity["claim"] = "Synthetic historical scale fact %d" % seq
                entity["provenance_refs"] = [last_prov]
            payload = {"entity_type": kind, "entity_id": key, "entity": entity}
            event_type = "ENTITY_CREATED"
        else:
            stamp = (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seq)).isoformat()
            payload = {"entity_type": "MEMORY", "entity_id": memory_key,
                       "changes": {"last_verified_at": stamp}}
            event_type = "ENTITY_LIFECYCLE_UPDATED"
        engine.append_event(new_event_id(), event_type, payload, "INGESTOR")
    cp = engine.create_checkpoint()
    projection = SQLiteProjection(str(root / "canonical"))
    try:
        projection.create()
        conn = projection._conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM canonical_entities")
        sequences = {}
        for event in engine.journal.events:
            if event["event_type"] == "STATE_COMMITMENT":
                continue
            key = event["payload"]["entity_id"]
            old = sequences.setdefault(key, [event["sequence_number"], event["sequence_number"]])
            old[1] = event["sequence_number"]
        for key in engine.state.entity_ids():
            kind, entity = engine.state.get(key)
            conn.execute("INSERT INTO canonical_entities VALUES (?,?,?,?,?,?,?)",
                (key, kind, "0.1", canonical_json(entity), entity["entity_digest"], *sequences[key]))
        conn.execute("UPDATE projection_metadata SET last_applied_sequence=?,last_event_id=?,last_event_digest=?,state_digest=?,source_checkpoint_digest=NULL,source_canonical_revision=NULL WHERE id=1",
            (cp["last_event_sequence"], cp["last_event_id"], cp["last_event_digest"], cp["state_digest"]))
        conn.execute("COMMIT")
        projection.bind_checkpoint(cp)
        assert projection.verify(cp)[0]
    finally:
        projection.close()
        engine.close()
    prepare_world(root)
    return {"events": target, "entities": engine.state.entity_count(),
            "seed_manifest": manifest(root), "mix": "50_PERCENT_CREATE_50_PERCENT_LIFECYCLE_AFTER_BASE_FIXTURE"}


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


def kernel_sample(seed, destination, fast):
    # SQLite mode=ro may still create WAL/SHM coordination sidecars. Never
    # perform measured or oracle opens on the immutable seed itself.
    world = clone(seed, destination)
    state, stats = opened(world, fast)
    if fast:
        assert state == opened(world, False)[0]
    return {"fast": fast, **stats}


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
    if crash == "projection_file_corruption":
        (Path(root) / "canonical" / "canonical_projection.sqlite3").write_bytes(b"injected file corruption")
        cut()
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
    health = None
    try:
        health = gateway_for(root).health("project:sandbox-alpha")
        health = health.get("result", health)
        health = {k: health.get(k) for k in ("sqlite", "fts", "read_model")}
    except Exception as exc:
        health = {"status": "FAIL_CLOSED", "error_type": type(exc).__name__}
    downstream_ready = (health.get("sqlite") == "CURRENT_AT_CHECKPOINT"
        and health.get("fts") == "CURRENT_AT_PROJECTION"
        and (health.get("read_model") or {}).get("status") == "OK")
    return {"case": case, "crash_exit": worker.exitcode,
        "canonical_authority": "EXISTING_JOURNAL", "equivalence": "EXACT" if actual else "BOTH_FAIL_CLOSED",
        "fastpath_allowed": stats.get("projection_restore", {}).get("path") in ("DIRECT_RESTORE", "RESTORE_PLUS_TAIL"),
        "fallback": stats.get("projection_restore", {}).get("fallback_reason"),
        "user_visible_result": ("READY" if downstream_ready else "NOT_READY_DERIVED_STATE") if actual else "FAIL_CLOSED", "restore": stats,
        "projection_state": health.get("sqlite"), "health_state": health}


def workload(root, fast, width):
    from ingestion.projection_restore import restore_mode
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(width + 1)
    processes = [ctx.Process(target=receipt_worker,
        args=(str(root), fast, index, barrier, str(root / ("worker-%d.json" % index))))
        for index in range(width)]
    for process in processes: process.start()
    start = time.perf_counter()
    barrier.wait(timeout=120)
    for process in processes:
        process.join(180)
        if process.is_alive():
            process.terminate()
            process.join()
            raise RuntimeError("BOUNDED_WORKLOAD_TIMEOUT")
        assert process.exitcode == 0, process.exitcode
    wall = (time.perf_counter() - start) * 1000
    workers = [json.loads((root / ("worker-%d.json" % index)).read_text()) for index in range(width)]
    assert all(worker["ingestion_status"] == "ACCEPTED" for worker in workers), workers
    full, _ = opened(root, False)
    restored, stats = opened(root, True)
    assert full == restored, "POST_RECEIPT_DIFFERENTIAL_MISMATCH"
    # Retry the exact same receipt through the real chain; no duplicate append.
    gateway = gateway_for(root)
    with restore_mode(fast):
        replay = gateway.submit_engineering_receipt(receipt_for("WORKER-0"), transport="CLI")
        assert replay["idempotent_replay"] and replay["ingestion_status"] == "ACCEPTED"
    assert opened(root, False)[0] == full
    health = gateway.health("project:sandbox-alpha")["result"]
    assert health["sqlite"] == "CURRENT_AT_CHECKPOINT"
    assert health["fts"] == "CURRENT_AT_PROJECTION"
    assert health["read_model"]["status"] == "OK"
    return {"fast": fast, "width": width, "wall_ms": wall, "workers": workers,
            "oracle": "EXACT_AGAINST_OWN_FULL_JOURNAL", "idempotency": "PASS",
            "post_restore": stats, "state_digest": full["state_digest"], "revision": full["revision"]}


def generation_worker(root, role, ready, advanced):
    from ingestion.projection_restore import open_canonical
    from runtime.sqlite_projection import SQLiteProjection
    from runtime.ids import new_event_id
    root = Path(root)
    if role == "writer":
        assert ready.get(timeout=30) == "OLD_READER_READY"
        engine = JournalEngine(str(root / "canonical"))
        open_canonical(engine, enabled=True)
        key = next(key for key in engine.state.entity_ids() if engine.state.get(key)[0] == "MEMORY")
        event = engine.append_event(new_event_id(), "ENTITY_LIFECYCLE_UPDATED",
            {"entity_type": "MEMORY", "entity_id": key,
             "changes": {"last_verified_at": "2026-09-05T00:00:00Z"}}, "INGESTOR")
        checkpoint = engine.create_checkpoint()
        projection = SQLiteProjection(str(root / "canonical"))
        projection.open()
        sequence = projection.metadata()["last_applied_sequence"]
        projection.apply_events(engine.journal.events[sequence:])
        projection.bind_checkpoint(checkpoint)
        projection.close()
        engine.close()
        (root / "generation-event.json").write_text(json.dumps(event), encoding="utf-8")
        advanced.set()
        return
    if role == "old":
        before, _ = opened(root, True)
        stale = SQLiteProjection(str(root / "canonical"))
        stale.open()
        ready.put("OLD_READER_READY")
    assert advanced.wait(30)
    current, _ = opened(root, True)
    result = {"revision": current["revision"], "digest": current["state_digest"]}
    if role == "old":
        event = json.loads((root / "generation-event.json").read_text())
        rejected = False
        try:
            stale.apply_event(event)
        except Exception:
            rejected = True
        finally:
            stale.close()
        assert rejected
        result.update(old_revision=before["revision"], stale_write_rejected=True,
                      old_snapshot_is_current=before["revision"] == current["revision"])
    (root / ("generation-" + role + ".json")).write_text(json.dumps(result), encoding="utf-8")


def multiprocess_trial(root):
    ctx = multiprocessing.get_context("spawn")
    ready, advanced = ctx.Queue(), ctx.Event()
    processes = [ctx.Process(target=generation_worker, args=(str(root), role, ready, advanced))
                 for role in ("old", "new", "writer")]
    for process in processes: process.start()
    for process in processes:
        process.join(60)
        if process.is_alive():
            process.terminate()
            process.join()
            raise RuntimeError("GENERATION_WORKER_TIMEOUT")
        assert process.exitcode == 0
    old = json.loads((root / "generation-old.json").read_text())
    new = json.loads((root / "generation-new.json").read_text())
    assert old["stale_write_rejected"] and not old["old_snapshot_is_current"]
    assert old["revision"] == new["revision"]
    assert opened(root, False)[0] == opened(root, True)[0]
    return {"reader_A": old, "reader_B": new, "writer_authority_unchanged": True,
            "old_reader_cannot_overwrite_new": True, "stale_restore_detected": True}


def generation_race_reader(root, ready, advanced):
    from ingestion import projection_restore as restore
    original = restore._restore
    def delayed(engine, events):
        ready.put("OLD_READER_READY")
        assert advanced.wait(30)
        return original(engine, events)
    restore._restore = delayed
    try:
        opened(root, True)
    except restore.RestoreUnsafe as exc:
        assert str(exc) == "PROJECTION_AHEAD_OF_VERIFIED_JOURNAL"
        Path(root, "race.json").write_text(json.dumps({"result": "FAIL_CLOSED", "reason": str(exc)}))
    else:
        raise AssertionError("stale journal snapshot accepted newer projection")


def generation_race_trial(root):
    ctx = multiprocessing.get_context("spawn")
    ready, advanced = ctx.Queue(), ctx.Event()
    processes = [ctx.Process(target=generation_race_reader, args=(str(root), ready, advanced)),
        ctx.Process(target=generation_worker, args=(str(root), "writer", ready, advanced))]
    for process in processes: process.start()
    for process in processes:
        process.join(60)
        if process.is_alive():
            process.terminate()
            process.join()
            raise RuntimeError("RACE_WORKER_TIMEOUT")
        assert process.exitcode == 0
    return json.loads((root / "race.json").read_text())


def benchmark(lab):
    lab = Path(lab).resolve()
    seed = lab / "seed-1x"
    freeze_seed(seed)
    result = {"seed_profile": "SYNTHETIC_NOT_LIVE_DATA", "primary_baseline": "6f046a32d8b5e527f4c3280de2ce52bdef334aec",
              "scales": {}, "workloads": [], "growth": {}, "crashes": []}
    result["scales"]["1x"] = grow_seed(seed, 828)
    for scale in (5, 10):
        target = clone(seed, lab / ("seed-%dx" % scale))
        result["scales"]["%dx" % scale] = grow_seed(target, 828 * scale)
        print(json.dumps({"seed_scale": scale, "events": 828 * scale}), flush=True)
    def save():
        (lab / "report.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    save()
    result["multiprocess"] = multiprocess_trial(clone(seed, lab / "generations"))
    result["multiprocess"]["journal_projection_race"] = generation_race_trial(clone(seed, lab / "generation-race"))
    for case in ("after_journal_append", "before_checkpoint", "after_checkpoint",
                 "during_sqlite_commit", "after_sqlite_before_fts", "after_fts_before_readmodel",
                 "process_restart", "projection_file_corruption", "sqlite_wal_recovery"):
        for fast in (False, True):
            world = clone(seed, lab / ("crash-%s-%s" % (case, fast)))
            result["crashes"].append(crash_trial(world, fast, case))
        save()
        print(json.dumps({"crash_complete": case}), flush=True)
    for width in (1, 2, 4):
        for run, fast in enumerate((False, True, True, False, False, True)):
            world = clone(seed, lab / ("W%d-%d-%s" % (width, run, "B" if fast else "A")))
            trial = workload(world, fast, width)
            result["workloads"].append(trial)
            print(json.dumps({"W": width, "fast": fast, "run": run, "wall_ms": trial["wall_ms"]}), flush=True)
            save()
    for scale in (1, 5, 10):
        source = lab / ("seed-%dx" % scale)
        kernels = []
        for run, fast in enumerate((False, True, True, False, False, True)):
            kernels.append(kernel_sample(source,
                lab / ("kernel-%dx-%d" % (scale, run)), fast))
        receipts = []
        for fast in (False, True):
            world = clone(source, lab / ("growth-%dx-%s" % (scale, fast)))
            receipts.append(workload(world, fast, 1))
        result["growth"]["%dx" % scale] = {"kernels": kernels, "receipt_samples": receipts}
        save()
        print(json.dumps({"growth_complete": scale}), flush=True)
    for scale, record in result["scales"].items():
        assert manifest(lab / ("seed-" + scale)) == record["seed_manifest"]
    result["seed_immutability"] = "PASS"
    result["summary"] = {}
    for width in (1, 2, 4):
        a = statistics.median(r["wall_ms"] for r in result["workloads"] if r["width"] == width and not r["fast"])
        b = statistics.median(r["wall_ms"] for r in result["workloads"] if r["width"] == width and r["fast"])
        result["summary"]["W%d" % width] = {"baseline_median_ms": a, "experiment_median_ms": b, "gain_percent": (a-b)/a*100}
    save()
    print(json.dumps(result["summary"]), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lab", required=True, type=Path)
    parser.add_argument("--benchmark", action="store_true")
    args = parser.parse_args()
    lab = args.lab.resolve()
    if ROOT.name != "Engineering-Memory-wt-sqlite-restore-fastpath":
        raise SystemExit("ISOLATED_WORKTREE_REQUIRED")
    if not lab.is_relative_to(ROOT / "sandbox") or lab.exists():
        raise SystemExit("NEW_ISOLATED_LAB_DIRECTORY_REQUIRED")
    lab.mkdir(parents=True)
    if args.benchmark:
        benchmark(lab)
        return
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
