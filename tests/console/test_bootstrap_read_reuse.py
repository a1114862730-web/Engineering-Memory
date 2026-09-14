"""Real isolated Journal/SQLite/FTS Bootstrap equivalence and view boundaries."""
import copy
from contextlib import nullcontext
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import pytest

from console_runtime import bootstrap, canonical
from console_runtime.candidate_store import CandidateStore
from console_runtime.health import build_health, build_projection_health
from ingestion.projection_restore import measure_restore, restore_mode, restore_enabled
from tools.sqlite_restore_lab import freeze_seed, gateway_for, clone

PROJECT = "project:sandbox-alpha"


@pytest.fixture(scope="module")
def seed(tmp_path_factory):
    root = tmp_path_factory.mktemp("bootstrap-read") / "seed"
    freeze_seed(root)
    return root


@pytest.fixture
def world(seed, tmp_path):
    root = clone(seed, tmp_path / "world")
    return root, gateway_for(root)


def test_complete_semantics_and_work_reduction(world, monkeypatch):
    root, gateway = world
    scope = gateway.bootstrap_read_scope
    monkeypatch.setattr(gateway, "bootstrap_read_scope", lambda _p: nullcontext())
    with restore_mode(False), measure_restore() as before:
        expected = bootstrap.restore_engineering_context(gateway, PROJECT)
    assert len(before) == 4
    monkeypatch.setattr(gateway, "bootstrap_read_scope", scope)
    calls = []
    original = CandidateStore.all
    def counted(store):
        calls.append(1)
        return original(store)
    monkeypatch.setattr(CandidateStore, "all", counted)
    with restore_mode(True), measure_restore() as after:
        actual = bootstrap.restore_engineering_context(gateway, PROJECT)
    assert actual == expected  # all navigation/buckets/provenance/budget/gaps
    assert actual["status"] == "ENGINEERING_CONTEXT_READY"
    assert len(after) == 1 and after[0]["path"] == "DIRECT_RESTORE"
    assert len(calls) == 1
    assert canonical._REQUEST_READ.get() is None
    actual["current_context"]["constraints"].clear()
    with restore_mode(True):
        assert bootstrap.restore_engineering_context(gateway, PROJECT) == expected


def test_projection_health_is_same_subset_of_public_health(world):
    root, _gateway = world
    with restore_mode(True):
        complete = build_health(root / "canonical", root / "run", root / "readmodel")
        focused = build_projection_health(root / "canonical", root / "readmodel")
    assert focused == {key: complete[key] for key in focused}
    assert {"candidates", "candidate_queue", "rejected_attempts", "latest_failure"} <= complete.keys()


def test_borrowed_entity_reads_remain_detached(world):
    _root, gateway = world
    with restore_mode(True), gateway.bootstrap_read_scope(PROJECT):
        with canonical.CanonicalSession(gateway.data_dir) as reader:
            rooms = reader.rooms()
            expected = copy.deepcopy(rooms)
            rooms[0]["status"] = "CALLER_MUTATION"
            key = reader.engine.state.entity_ids()[0]
            detached = reader.engine.state.get(key)
            detached[1]["caller_only"] = True
        with canonical.CanonicalSession(gateway.data_dir) as reader:
            assert reader.rooms() == expected
            assert "caller_only" not in reader.engine.state.get(key)[1]


def test_close_failure_still_releases_other_handles(world, monkeypatch):
    _root, gateway = world
    with restore_mode(True):
        with pytest.raises(RuntimeError, match="isolated close failure"):
            with gateway.bootstrap_read_scope(PROJECT) as view:
                with canonical.CanonicalSession(gateway.data_dir) as reader:
                    projection = reader.projection
                    fts = reader.fts
                original = fts.close
                def failed_close():
                    original()
                    raise RuntimeError("isolated close failure")
                monkeypatch.setattr(fts, "close", failed_close)
        assert projection._conn is None
        assert view.session is None and not view.active
        assert canonical._REQUEST_READ.get() is None
        assert bootstrap.restore_engineering_context(gateway, PROJECT)["status"] == "ENGINEERING_CONTEXT_READY"


@pytest.mark.parametrize("damage", ["stale_readmodel", "corrupt_projection", "missing_projection", "unbound_projection"])
def test_invalid_projection_cannot_forge_ready(world, damage):
    root, gateway = world
    db = root / "canonical/canonical_projection.sqlite3"
    if damage == "stale_readmodel":
        path = root / "readmodel/manifest.json"
        body = json.loads(path.read_text())
        body["canonical_revision"] = "journal:" + "0" * 64
        path.write_text(json.dumps(body))
    elif damage == "missing_projection":
        db.unlink()
    elif damage == "corrupt_projection":
        db.write_bytes(b"damaged isolated SQLite")
    else:
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE projection_metadata SET source_checkpoint_digest=NULL")
    with restore_mode(True), measure_restore() as calls:
        result = bootstrap.restore_engineering_context(gateway, PROJECT)
    assert result["status"] == "ENGINEERING_CONTEXT_NOT_READY"
    assert calls
    assert canonical._REQUEST_READ.get() is None


def test_missing_commitment_keeps_safe_full_replay(tmp_path):
    root = tmp_path / "legacy"
    freeze_seed(root, commitment=False)
    gateway = gateway_for(root)
    with restore_mode(True), measure_restore() as calls:
        result = bootstrap.restore_engineering_context(gateway, PROJECT)
    assert result["status"] == "ENGINEERING_CONTEXT_READY"
    assert len(calls) == 1
    assert calls[0]["path"] == "FULL_REPLAY"
    assert calls[0]["fallback_reason"] == "JOURNAL_STATE_COMMITMENT_MISSING"
    assert calls[0]["full_replay_ms"] >= 0


@pytest.mark.parametrize("admission_failed", [False, True])
def test_revision_changes_during_composition_fail_closed(world, monkeypatch,
                                                        admission_failed):
    root, gateway = world
    original = bootstrap._ready_response
    def change(*args):
        result = original(*args)
        # A real valid commit after reading the old context must not be hidden.
        from runtime.engine import JournalEngine
        from runtime.ids import new_event_id
        engine = JournalEngine(str(root / "canonical"))
        engine.open()
        key = next(key for key in engine.state.entity_ids()
                   if engine.state.get(key)[0] == "MEMORY")
        engine.append_event(new_event_id(), "ENTITY_LIFECYCLE_UPDATED",
            {"entity_type": "MEMORY", "entity_id": key,
             "changes": {"last_verified_at": "2026-09-14T00:00:00Z"}}, "INGESTOR")
        engine.create_checkpoint()
        engine.close()
        if admission_failed:
            return bootstrap._not_ready(project_id=PROJECT,
                failed_step="emh_inspect", reason="PROJECTION_NOT_READY")
        return result
    monkeypatch.setattr(bootstrap, "_ready_response", change)
    with restore_mode(True):
        result = bootstrap.restore_engineering_context(gateway, PROJECT)
    assert result["status"] == "ENGINEERING_CONTEXT_NOT_READY"
    if admission_failed:
        assert result["reason"] == "PROJECTION_NOT_READY"
        assert result["failed_step"] == "emh_inspect"
        assert "CANONICAL_REVISION_MISMATCH" in result["warnings"]
    else:
        assert result["reason"] == "CANONICAL_REVISION_MISMATCH"
    assert canonical._REQUEST_READ.get() is None


def test_restore_quiet_snapshot_has_no_transient_sidecars(world, monkeypatch):
    from runtime.sqlite_projection import SQLiteProjection
    root, gateway = world
    def snapshot():
        return {str(p.relative_to(root)): p.read_bytes()
                for p in root.rglob("*") if p.is_file()}
    before = snapshot()
    original = SQLiteProjection._restore_state
    observed = []
    def inspect_open_transaction(projection, conn=None):
        observed.append(snapshot())
        return original(projection, conn)
    monkeypatch.setattr(SQLiteProjection, "_restore_state", inspect_open_transaction)
    with restore_mode(True), measure_restore() as metrics:
        result = bootstrap.restore_engineering_context(gateway, PROJECT)
    assert result["status"] == "ENGINEERING_CONTEXT_READY"
    assert metrics[0]["path"] == "DIRECT_RESTORE"
    assert observed and all(value == before for value in observed)
    assert snapshot() == before


def test_candidate_publication_during_composition_invalidates_view(world, monkeypatch):
    import os
    _root, gateway = world
    original = bootstrap._ready_response
    def change(*args):
        result = original(*args)
        path = gateway.candidate_store_path
        temporary = path.with_suffix(".isolated-publication")
        temporary.write_bytes(path.read_bytes() if path.exists() else b"")
        os.replace(temporary, path)
        return result
    monkeypatch.setattr(bootstrap, "_ready_response", change)
    with restore_mode(True):
        result = bootstrap.restore_engineering_context(gateway, PROJECT)
    assert result["status"] == "ENGINEERING_CONTEXT_NOT_READY"
    assert result["reason"] == "CANONICAL_REVISION_MISMATCH"


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_exception_cleans_view_and_next_request_is_fresh(world, error):
    _root, gateway = world
    with restore_mode(True), measure_restore() as calls:
        with pytest.raises(error):
            with gateway.bootstrap_read_scope(PROJECT, actor_id="ACTOR-A") as view:
                with canonical.CanonicalSession(gateway.data_dir):
                    raise error()
        assert not view.active and view.session is None
        assert canonical._REQUEST_READ.get() is None
        assert bootstrap.restore_engineering_context(gateway, PROJECT)["status"] == "ENGINEERING_CONTEXT_READY"
    assert len(calls) == 2


def test_actor_project_and_context_copy_isolation(world):
    _root, gateway = world
    with restore_mode(True):
        with gateway.bootstrap_read_scope(PROJECT, actor_id="ACTOR-A") as first:
            with canonical.CanonicalSession(gateway.data_dir) as reader:
                old = reader.engine
            with gateway.bootstrap_read_scope(PROJECT, actor_id="ACTOR-A") as second:
                assert second is not first  # next authenticated request, same actor
            with gateway.bootstrap_read_scope("project:sandbox-beta", actor_id="ACTOR-B") as second:
                assert second is not first
                with canonical.CanonicalSession(gateway.data_dir) as reader:
                    assert reader.engine is not old
            saved = copy_context()
            def other_thread():
                with canonical.CanonicalSession(gateway.data_dir) as reader:
                    assert reader.engine is not old
            with ThreadPoolExecutor(1) as pool:
                pool.submit(copy_context().run, other_thread).result()
        saved.run(other_thread)  # retained context cannot resurrect closed handles
    assert first.session is None and not first.active


def test_cli_scopes_restore_and_keeps_stdout_json(world, monkeypatch, capsys):
    import emh
    _root, gateway = world
    monkeypatch.setattr(emh, "_gateway", lambda **_kwargs: gateway)
    assert not restore_enabled()
    assert emh.main(["bootstrap", "--project", PROJECT, "--diagnostics"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "ENGINEERING_CONTEXT_READY"
    report = json.loads(captured.err)
    assert report["canonical_opens"][0]["path"] == "DIRECT_RESTORE"
    assert report["bootstrap_timing"]["queue_wait_ms"] == "NOT_MEASURED"
    assert not restore_enabled()


def test_async_task_context_copy_cannot_borrow_parent_view(world):
    import asyncio
    _root, gateway = world
    async def run():
        with restore_mode(True), gateway.bootstrap_read_scope(PROJECT) as parent:
            with canonical.CanonicalSession(gateway.data_dir) as reader:
                parent_engine = reader.engine
            async def child():
                with canonical.CanonicalSession(gateway.data_dir) as reader:
                    assert reader.engine is not parent_engine
            await asyncio.create_task(child())
            assert parent.active
    asyncio.run(run())


def test_legal_tail_is_included_in_the_request_view(world):
    from runtime.engine import JournalEngine
    from runtime.ids import new_event_id
    root, gateway = world
    engine = JournalEngine(str(root / "canonical"))
    engine.open()
    key = next(key for key in engine.state.entity_ids()
               if engine.state.get(key)[0] == "MEMORY")
    engine.append_event(new_event_id(), "ENTITY_LIFECYCLE_UPDATED",
        {"entity_type": "MEMORY", "entity_id": key,
         "changes": {"last_verified_at": "2026-09-14T01:00:00Z"}}, "INGESTOR")
    checkpoint = engine.create_checkpoint()
    expected_digest = engine.state.aggregate_digest()
    engine.close()
    with restore_mode(True), measure_restore() as calls:
        with gateway.bootstrap_read_scope(PROJECT):
            for _ in range(2):
                with canonical.CanonicalSession(gateway.data_dir) as reader:
                    assert reader.sequence() == checkpoint["last_event_sequence"]
                    assert reader.state_digest() == expected_digest
    assert len(calls) == 1 and calls[0]["path"] == "RESTORE_PLUS_TAIL"
    assert calls[0]["tail_events"] > 0
    # Derived stores were deliberately not advanced: Bootstrap must reject them.
    with restore_mode(True):
        result = bootstrap.restore_engineering_context(gateway, PROJECT)
    assert result["status"] == "ENGINEERING_CONTEXT_NOT_READY"
