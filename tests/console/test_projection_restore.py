"""Differential oracle compares every Canonical entity, including hidden state."""
from tools.sqlite_restore_lab import (clone, freeze_seed, manifest, opened, crash_trial,
                                      workload, multiprocess_trial, generation_race_trial,
                                      kernel_sample)
import json
import sqlite3
import pytest
import shutil
from datetime import datetime, timedelta, timezone

from runtime.engine import JournalEngine
from runtime.ids import new_event_id
from runtime.sqlite_projection import SQLiteProjection


@pytest.fixture(scope="module")
def frozen(tmp_path_factory):
    root = tmp_path_factory.mktemp("restore-seed") / "seed"
    freeze_seed(root)
    return root


def advance(root, count=1, project=False):
    engine = JournalEngine(str(root / "canonical"))
    engine.open()
    keys = [key for key in sorted(engine.state.entity_ids())
            if engine.state.get(key)[0] == "MEMORY"]
    events = []
    for index in range(count):
        key = keys[index % len(keys)]
        stamp = (datetime(2026, 9, 5, tzinfo=timezone.utc)
                 + timedelta(seconds=index)).isoformat()
        events.append(engine.append_event(new_event_id(), "ENTITY_LIFECYCLE_UPDATED",
            {"entity_type": "MEMORY", "entity_id": key,
             "changes": {"last_verified_at": stamp}}, "INGESTOR"))
    checkpoint = engine.create_checkpoint()
    engine.close()
    if project:
        projection = SQLiteProjection(str(root / "canonical"))
        try:
            projection.apply_events(events)
            projection.bind_checkpoint(checkpoint)
        finally:
            projection.close()
    return events, checkpoint


def sql(root, statement):
    with sqlite3.connect(root / "canonical" / "canonical_projection.sqlite3") as conn:
        conn.execute(statement)


def test_frozen_two_world_oracle(tmp_path):
    seed = tmp_path / "seed"
    hashes = freeze_seed(seed)
    left = clone(seed, tmp_path / "a")
    right = clone(seed, tmp_path / "b")
    assert opened(left)[0] == opened(right)[0]
    assert manifest(seed) == hashes


def test_kernel_samples_keep_seed_byte_immutable(frozen, tmp_path):
    before = manifest(frozen)
    kernel_sample(frozen, tmp_path / "baseline-kernel", False)
    kernel_sample(frozen, tmp_path / "experiment-kernel", True)
    assert manifest(frozen) == before


def test_current_projection_restores_exactly(tmp_path):
    seed = tmp_path / "seed"
    freeze_seed(seed)
    expected = opened(seed)[0]
    actual, stats = opened(seed, fast=True)
    assert actual == expected
    assert stats["projection_restore"]["path"] == "DIRECT_RESTORE"


@pytest.mark.parametrize("count", [1, 17])
def test_verified_behind_projection_tail(frozen, tmp_path, count):
    root = clone(frozen, tmp_path / "world")
    advance(root, count)
    expected = opened(root)[0]
    actual, stats = opened(root, fast=True)
    assert actual == expected
    assert stats["projection_restore"]["path"] == "RESTORE_PLUS_TAIL"
    assert stats["projection_restore"]["tail_events"] == count


@pytest.mark.parametrize("case", ["missing", "empty", "corrupt", "state_digest",
    "revision", "checkpoint", "schema", "cross_project", "cross_room", "entity_content"])
def test_projection_rejection_falls_back_to_authority(frozen, tmp_path, case):
    root = clone(frozen, tmp_path / case)
    expected = opened(root)[0]
    db = root / "canonical" / "canonical_projection.sqlite3"
    if case == "missing":
        db.unlink()
    elif case == "corrupt":
        db.write_bytes(b"not a SQLite database")
    elif case == "empty":
        sql(root, "DELETE FROM canonical_entities")
        sql(root, "UPDATE projection_metadata SET last_applied_sequence=0,last_event_id=NULL,last_event_digest=NULL")
    elif case == "state_digest":
        sql(root, "UPDATE projection_metadata SET state_digest='" + "0" * 64 + "'")
    elif case == "revision":
        sql(root, "UPDATE projection_metadata SET source_canonical_revision='journal:" + "0" * 64 + "'")
    elif case == "checkpoint":
        sql(root, "UPDATE projection_metadata SET source_checkpoint_digest='" + "0" * 64 + "'")
    elif case == "schema":
        sql(root, "UPDATE projection_metadata SET projection_schema_version=999")
    else:
        with sqlite3.connect(db) as conn:
            kind = "ROOM" if case == "cross_project" else "MEMORY"
            key, raw = conn.execute("SELECT entity_id,canonical_json FROM canonical_entities WHERE entity_type=? LIMIT 1", (kind,)).fetchone()
            entity = json.loads(raw)
            entity[{"cross_project": "project_id", "cross_room": "room_id",
                    "entity_content": "claim"}[case]] = "foreign-scope-or-content"
            conn.execute("UPDATE canonical_entities SET canonical_json=? WHERE entity_id=?", (json.dumps(entity), key))
    actual, stats = opened(root, fast=True)
    assert actual == expected
    assert stats["projection_restore"]["path"] == "FULL_REPLAY"
    assert stats["projection_restore"]["full_replay_fallbacks"] == 1


@pytest.mark.parametrize("case", ["ahead", "truncated_tail", "partial_line"])
def test_unsafe_generations_fail_closed(frozen, tmp_path, case):
    root = clone(frozen, tmp_path / case)
    if case == "ahead":
        sql(root, "UPDATE projection_metadata SET last_applied_sequence=last_applied_sequence+1")
    else:
        journal = root / "canonical" / "events.jsonl"
        raw = journal.read_bytes()
        journal.write_bytes(raw[:-60] if case == "truncated_tail" else raw + b'{"partial":')
    with pytest.raises(Exception):
        opened(root, fast=True)


def test_old_reader_cannot_overwrite_new_projection(frozen, tmp_path):
    root = clone(frozen, tmp_path / "reader")
    old, _ = opened(root, fast=True)
    stale = SQLiteProjection(str(root / "canonical"))
    stale.open()
    try:
        events, _ = advance(root, project=True)
        current, _ = opened(root, fast=True)
        with pytest.raises(Exception):
            stale.apply_event(events[0])
        assert opened(root, fast=True)[0] == current
        assert old["revision"] != current["revision"]
    finally:
        stale.close()


@pytest.mark.parametrize("case", ["after_journal_append", "before_checkpoint", "after_checkpoint",
    "during_sqlite_commit", "after_sqlite_before_fts", "after_fts_before_readmodel",
    "process_restart", "projection_file_corruption", "sqlite_wal_recovery"])
def test_process_crash_matrix(frozen, tmp_path, case):
    outcomes = []
    for fast in (False, True):
        root = clone(frozen, tmp_path / str(fast))
        outcomes.append(crash_trial(root, fast, case))
    assert outcomes[0]["user_visible_result"] == outcomes[1]["user_visible_result"]


def test_embedded_digest_is_not_hidden_by_h4(frozen, tmp_path):
    root = clone(frozen, tmp_path / "digest")
    expected = opened(root)[0]
    with sqlite3.connect(root / "canonical" / "canonical_projection.sqlite3") as conn:
        key, raw = conn.execute("SELECT entity_id,canonical_json FROM canonical_entities LIMIT 1").fetchone()
        entity = json.loads(raw)
        entity["entity_digest"] = "0" * 64
        conn.execute("UPDATE canonical_entities SET canonical_json=? WHERE entity_id=?", (json.dumps(entity), key))
    actual, stats = opened(root, fast=True)
    assert actual == expected
    assert stats["projection_restore"]["path"] == "FULL_REPLAY"


def test_healthy_foreign_store_projection_is_rejected(frozen, tmp_path):
    root = clone(frozen, tmp_path / "target")
    foreign = tmp_path / "foreign"
    freeze_seed(foreign)
    foreign_state, foreign_stats = opened(foreign, fast=True)
    assert foreign_stats["projection_restore"]["path"] == "DIRECT_RESTORE"
    expected = opened(root)[0]
    assert foreign_state["revision"] != expected["revision"]
    shutil.copyfile(foreign / "canonical" / "canonical_projection.sqlite3",
                    root / "canonical" / "canonical_projection.sqlite3")
    actual, stats = opened(root, fast=True)
    assert actual == expected
    assert stats["projection_restore"]["path"] == "FULL_REPLAY"
    assert stats["projection_restore"]["fallback_reason"] == "CHECKPOINT_BINDING_MISSING_OR_MISMATCH"


def test_three_process_generation_attack(frozen, tmp_path):
    result = multiprocess_trial(clone(frozen, tmp_path / "generations"))
    assert result["old_reader_cannot_overwrite_new"]


def test_projection_advances_between_journal_scan_and_restore(frozen, tmp_path):
    result = generation_race_trial(clone(frozen, tmp_path / "race"))
    assert result["result"] == "FAIL_CLOSED"


@pytest.mark.parametrize("width", [1, 4])
def test_real_receipt_chain_with_restore_enabled(frozen, tmp_path, width):
    result = workload(clone(frozen, tmp_path / "receipts"), True, width)
    assert result["oracle"] == "EXACT_AGAINST_OWN_FULL_JOURNAL"
    for worker in result["workers"]:
        counters = worker["telemetry"]["data_amplification"]["request_context"]
        assert counters["replay_executed"] >= 0
        assert worker["telemetry"]["data_amplification"]["projection_restore"]["sessions_restored"] > 0
