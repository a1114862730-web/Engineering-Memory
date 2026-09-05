"""Opt-in, request-local architecture trial over the existing JournalEngine.

No new writer, checkpoint, schema, database or authority. Default callers retain
the frozen full replay path. Only the isolated harness activates this adapter.
The original engine still owns append, checkpoint, writer lock and close.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import sqlite3
import time

from runtime.engine import CheckpointMismatchError, EngineError, StateMismatchError
from runtime.jcs import canonical_json
from runtime.sqlite_projection import SQLiteProjection, ProjectionError, DEFAULT_DB_FILENAME
from runtime.state import CanonicalState

_ENABLED = ContextVar("projection_restore_trial", default=False)
_METRICS = ContextVar("projection_restore_metrics", default=None)


@contextmanager
def restore_mode(enabled=True):
    token = _ENABLED.set(enabled)
    try:
        yield
    finally:
        _ENABLED.reset(token)


@contextmanager
def measure_restore():
    values = []
    parent = _METRICS.get()
    token = _METRICS.set(values)
    try:
        yield values
    finally:
        _METRICS.reset(token)
        if parent is not None:
            parent.extend(values)


class RestoreRejected(Exception):
    """Disposable projection cannot establish exact checkpoint identity."""


class RestoreUnsafe(EngineError):
    """Observed authority/generation boundary requires fail closed."""


def _restore(engine, events):
    db = Path(engine.data_dir) / DEFAULT_DB_FILENAME
    if not db.is_file():
        raise RestoreRejected("PROJECTION_MISSING")
    projection = SQLiteProjection(engine.data_dir)
    try:
        # One SQLite snapshot for metadata, rows and all checks. mode=ro avoids
        # creating/repairing a corrupt/missing projection or changing PRAGMAs.
        conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        projection._conn = conn
        conn.execute("BEGIN")
        meta = projection._load_metadata()
        sequence = meta["last_applied_sequence"]
        if sequence > len(events):
            raise RestoreUnsafe("PROJECTION_AHEAD_OF_VERIFIED_JOURNAL")
        if sequence == 0:
            raise RestoreRejected("PROJECTION_EMPTY")
        cp = next((cp for cp in engine.checkpoints.all_checkpoints
                   if cp["checkpoint_digest"] == meta["source_checkpoint_digest"]), None)
        if cp is None:
            raise RestoreRejected("CHECKPOINT_BINDING_MISSING_OR_MISMATCH")
        if meta["source_canonical_revision"] != "journal:" + cp["checkpoint_digest"]:
            raise RestoreRejected("REVISION_MISMATCH")
        if (sequence != cp["last_event_sequence"] or sequence != cp["event_count"]
                or meta["last_event_id"] != cp["last_event_id"]):
            raise RestoreRejected("CHECKPOINT_SEQUENCE_OR_ID_MISMATCH")
        event = events[sequence - 1]
        if (cp["last_event_digest"] != event["event_digest"]
                or cp["last_event_id"] != event["event_id"]):
            raise RestoreRejected("CHECKPOINT_JOURNAL_MISMATCH")
        valid, _errors = projection.verify(cp)
        if not valid:
            raise RestoreRejected("PROJECTION_INTEGRITY_MISMATCH")
        # H4 deliberately excludes embedded entity_digest. Verify that field
        # explicitly so exact JSON equality is stronger than H4 equality.
        import json
        for row in conn.execute("SELECT canonical_json,entity_digest FROM canonical_entities"):
            if json.loads(row[0]).get("entity_digest") != row[1]:
                raise RestoreRejected("EMBEDDED_ENTITY_DIGEST_MISMATCH")
        projection._restore_state(conn)
        state = projection._state
        # The exact aggregate is bound to a checkpoint created by the existing
        # schema-gated Canonical writer. Projection.verify checks row identities
        # and digests; metadata checks frozen schema compatibility. Do not run
        # historical create-time schema validation again on restored final rows.
        # Bind all project/room identities to authoritative journal prefix,
        # including GLOBAL and CLOSED rooms, never caller declarations.
        room_state = CanonicalState(schema_gate=engine._schema_gate)
        for event in events[:sequence]:
            if event["payload"]["entity_type"] == "ROOM":
                room_state.validate_payload(event["event_type"], event["payload"])
                room_state.apply_event(event["event_type"], event["payload"])
        rooms = {row[0]: state.get(row[0]) for row in conn.execute(
            "SELECT entity_id FROM canonical_entities WHERE entity_type='ROOM'")}
        expected = {key: room_state.get(key) for key in room_state.entity_ids()}
        if canonical_json(rooms) != canonical_json(expected):
            raise RestoreRejected("PROJECT_OR_ROOM_SCOPE_MISMATCH")
        if state.aggregate_digest() != cp["state_digest"]:
            raise RestoreRejected("RESTORED_STATE_DIGEST_MISMATCH")
        return state, sequence, {"checkpoint_id": cp["checkpoint_id"],
            "source_checkpoint_digest": cp["checkpoint_digest"],
            "source_canonical_revision": meta["source_canonical_revision"],
            "journal_sequence": sequence, "state_digest": cp["state_digest"],
            "project_ids": sorted({entity[1]["project_id"] for entity in rooms.values()
                                   if entity[1].get("project_id")}),
            "room_ids": sorted(rooms), "schema_version": "0.1"}
    except (sqlite3.Error, ProjectionError, ValueError, KeyError, TypeError) as exc:
        raise RestoreRejected(type(exc).__name__) from exc
    finally:
        projection.close()


def open_canonical(engine, read_only=False, *, enabled=None):
    """Restore a checkpoint-bound state, replay verified tail, or full replay.

This adapter touches only the existing engine instance. It does not create a
parallel Canonical state service. Full replay remains the fallback authority.
"""
    started = time.perf_counter()
    metrics = {"path": "FULL_REPLAY", "restore_ms": 0.0, "tail_replay_ms": 0.0,
               "chain_scan_ms": 0.0, "full_replay_fallbacks": 0,
               "tail_events": 0, "restored_entities": 0, "fallback_reason": None,
               "read_only": read_only, "replay_counter_unit": "EVENTS"}
    active = _ENABLED.get() if enabled is None else enabled
    try:
        if not active:
            stats = engine.open(read_only=read_only)
            metrics["replay_executed"] = stats["events"]
            return stats
        if not Path(engine.data_dir).is_dir():
            metrics["fallback_reason"] = "CANONICAL_ROOT_MISSING"
        else:
            if not read_only:
                engine._writer_lock.acquire()
                engine._write_mode = True
            try:
                scan_start = time.perf_counter()
                latest = engine.checkpoints.load(read_only=True)
                committed = latest["event_count"] if latest else None
                events, _head, jstats = engine.journal.load(
                    committed_event_count=committed, read_only=True)
                metrics["chain_scan_ms"] = (time.perf_counter() - scan_start) * 1000
                if jstats.get("partial_detected"):
                    raise RestoreUnsafe("PARTIAL_JOURNAL_TAIL")
                if latest is not None:
                    seq = latest["last_event_sequence"]
                    if seq > len(events):
                        raise CheckpointMismatchError("CHECKPOINT_AHEAD_OF_JOURNAL")
                    if seq and (latest["last_event_id"] != events[seq - 1]["event_id"]
                                or latest["last_event_digest"] != events[seq - 1]["event_digest"]):
                        raise CheckpointMismatchError("CHECKPOINT_JOURNAL_MISMATCH")
                restore_start = time.perf_counter()
                try:
                    state, sequence, identity = _restore(engine, events)
                except RestoreRejected as exc:
                    metrics["fallback_reason"] = str(exc)
                else:
                    metrics["restore_ms"] = (time.perf_counter() - restore_start) * 1000
                    metrics["restored_entities"] = state.entity_count()
                    metrics["identity"] = identity
                    tail_start = time.perf_counter()
                    for event in events[sequence:]:
                        state.validate_payload(event["event_type"], event["payload"])
                        state.apply_event(event["event_type"], event["payload"])
                    # Preserve original engine semantics for uncheckpointed
                    # changes: never label a different state with old revision.
                    if latest is not None and state.aggregate_digest() != latest["state_digest"]:
                        raise StateMismatchError("CHECKPOINT_FINAL_STATE_MISMATCH")
                    metrics["tail_replay_ms"] = (time.perf_counter() - tail_start) * 1000
                    metrics["tail_events"] = len(events) - sequence
                    metrics["replay_executed"] = len(events) - sequence
                    metrics["path"] = "RESTORE_PLUS_TAIL" if sequence < len(events) else "DIRECT_RESTORE"
                    engine._state = state
                    engine._opened = True
                    engine._write_mode = not read_only
                    engine._open_stats = {"events": len(events), "checkpointed_events": committed or 0,
                                          "projection_restore": dict(metrics)}
                    return engine._open_stats
            finally:
                if engine._write_mode and metrics["path"] == "FULL_REPLAY":
                    engine._writer_lock.release()
                    engine._write_mode = False
        metrics["full_replay_fallbacks"] = 1
        stats = engine.open(read_only=read_only)
        metrics["replay_executed"] = stats["events"]
        return {**stats, "projection_restore": dict(metrics)}
    except BaseException:
        metrics["path"] = "FAIL_CLOSED"
        raise
    finally:
        metrics["total_ms"] = (time.perf_counter() - started) * 1000
        collector = _METRICS.get()
        if collector is not None:
            collector.append(metrics)
