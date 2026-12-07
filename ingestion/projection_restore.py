"""Opt-in, request-local verified restore over the existing JournalEngine.

No new writer, database or authority. The trial adds a versioned Journal proof;
default callers retain full replay. CLI Bootstrap and configured MCP requests
opt in through the existing restore_mode context.
The original engine still owns append, checkpoint, writer lock and close.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import sqlite3
import time

from runtime.engine import CheckpointMismatchError, EngineError, StateMismatchError
from runtime.jcs import canonical_json
from runtime.sqlite_projection import (SQLiteProjection, ProjectionError,
                                       DEFAULT_DB_FILENAME, _open_read_only_snapshot,
                                       _pre_snapshot_marker, _copy_decoded_json)
from runtime.state import CanonicalState
from runtime.state_commitment import COMMITMENT_EVENT, verify_prefix, verify_state

_ENABLED = ContextVar("projection_restore_trial", default=False)
_METRICS = ContextVar("projection_restore_metrics", default=None)


@contextmanager
def restore_mode(enabled=True):
    token = _ENABLED.set(enabled)
    try:
        yield
    finally:
        _ENABLED.reset(token)


def restore_enabled():
    """Return the request-local runtime choice without exposing a write knob."""
    return bool(_ENABLED.get())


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
    projection = SQLiteProjection(engine.data_dir, read_only=True)
    try:
        # Reuse the existing generation-bound quiet/live snapshot guard. Plain
        # mode=ro can create WAL sidecars even for a quiet read-only database.
        # The helper pins one transaction for metadata, rows and all checks.
        pre_marker = _pre_snapshot_marker(str(db))
        conn = _open_read_only_snapshot(db, ProjectionError, "projection restore")
        projection._conn = conn
        attached = projection._try_attach_verified_ro_cache(pre_marker)
        meta = projection._load_metadata()
        sequence = meta["last_applied_sequence"]
        if sequence > len(events):
            raise RestoreUnsafe("PROJECTION_AHEAD_OF_VERIFIED_JOURNAL")
        if sequence == 0:
            raise RestoreRejected("PROJECTION_EMPTY")
        cp = engine.checkpoints.get_by_digest(meta["source_checkpoint_digest"])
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
        if event["event_type"] != COMMITMENT_EVENT:
            raise RestoreRejected("JOURNAL_STATE_COMMITMENT_MISSING")
        verify_prefix(event, events)
        if cp["state_digest"] != event["payload"]["state_digest"]:
            raise RestoreUnsafe("CHECKPOINT_STATE_NOT_JOURNAL_BOUND")
        state = CanonicalState(schema_gate=engine._schema_gate)
        if (attached is not None and attached["embedded_digests_ok"]
                and attached["meta"] == meta
                and attached["state_digest"] == cp["state_digest"]):
            state.restore_bulk([
                (eid, etype, _copy_decoded_json(ent), cjson, raw_dig)
                for eid, etype, ent, _edig, raw_dig, cjson in attached["parsed_entities"]
            ])
            restored_digest = attached["state_digest"]
        else:
            embedded_digests_match = True

            def restore_row(row, entity, raw_digest):
                nonlocal embedded_digests_match
                if entity.get("entity_digest") != row["entity_digest"]:
                    embedded_digests_match = False
                # The verifier decodes an independent JSON object for this row.
                state.restore_entity(row["entity_id"], row["entity_type"], entity, _already_cloned=True)
                state._canonical_json_by_id[row["entity_id"]] = (
                    row["entity_type"], row["canonical_json"], raw_digest, entity
                )

            valid, _errors = projection._verify_snapshot(cp, visit_row=restore_row)
            if not valid:
                raise RestoreRejected("PROJECTION_INTEGRITY_MISMATCH")
            if not embedded_digests_match:
                raise RestoreRejected("EMBEDDED_ENTITY_DIGEST_MISMATCH")
            restored_digest = projection.state_digest()
        # The exact aggregate is bound to a proof in the authoritative Journal,
        # independently generated by replay. Projection.verify checks row identities
        # and digests; metadata checks frozen schema compatibility. Do not run
        # historical create-time schema validation again on restored final rows.
        # Bind all project/room identities to authoritative journal prefix,
        # including GLOBAL and CLOSED rooms, never caller declarations.
        room_state = CanonicalState(schema_gate=engine._schema_gate)
        for event in events[:sequence]:
            if event["payload"].get("entity_type") == "ROOM":
                room_state.validate_payload(event["event_type"], event["payload"])
                room_state.apply_event(event["event_type"], event["payload"])
        rooms = {key: ("ROOM", room) for key, room in state.room_entities().items()}
        expected = {key: room_state.get(key) for key in room_state.entity_ids()}
        if canonical_json(rooms) != canonical_json(expected):
            raise RestoreRejected("PROJECT_OR_ROOM_SCOPE_MISMATCH")
        if restored_digest != cp["state_digest"]:
            raise RestoreRejected("RESTORED_STATE_DIGEST_MISMATCH")
        verify_state(events[sequence - 1]["payload"], state,
                     computed_state_digest=restored_digest)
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


def _covers_checkpoint(store, tip, previous):
    # load() verifies the records. Follow the actual predecessor links
    # rather than accepting a different digest or a larger sequence alone.
    seen = set()
    while tip and tip["last_event_sequence"] >= previous["last_event_sequence"]:
        digest = tip["checkpoint_digest"]
        if digest == previous["checkpoint_digest"]:
            return tip == previous
        if digest in seen:
            return False
        seen.add(digest)
        parent = store.get_by_digest(tip.get("previous_checkpoint_digest"))
        if parent and parent["last_event_sequence"] > tip["last_event_sequence"]:
            return False
        tip = parent
    return False


def open_canonical(engine, read_only=False, *, enabled=None):
    """Bounded read refresh only after a newer durable checkpoint is observed.

    Proof publication widens the existing append/checkpoint interval. A reader
    that scanned this interval may retry an unchanged request after publication;
    stable corruption and abandoned uncheckpointed writes still fail closed.
    No lock acquisition, recovery write, or receipt resubmission occurs here.
    """
    deadline = None
    witness = None
    while True:
        try:
            stats = _open_canonical_once(engine, read_only, enabled=enabled)
        except StateMismatchError:
            if not read_only:
                raise
            latest = engine.checkpoints.latest
            events = engine.journal.events
            if latest is None or len(events) <= latest["last_event_sequence"]:
                raise
            if witness and not _preserves_read(engine, witness):
                raise
            # Keep the original aggregate wait budget, shared across all
            # writers. No fixed number of advances or sleep on a ready tip.
            if deadline is None:
                deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                fresh = engine.checkpoints.load(read_only=True)
                if not _covers_checkpoint(engine.checkpoints, fresh, latest):
                    raise
                if fresh["last_event_sequence"] >= len(events):
                    if time.monotonic() >= deadline:
                        raise
                    witness = (fresh, len(events), events[-1]["event_digest"])
                    break
                latest = fresh
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            else:
                raise
        else:
            if witness and not _preserves_read(engine, witness):
                engine.close()
                engine._opened = False
                engine._state = None
                raise StateMismatchError("CHECKPOINT_READ_CONTINUITY_LOST")
            return stats


def _preserves_read(engine, witness):
    checkpoint, count, digest = witness
    events = engine.journal.events
    return (_covers_checkpoint(engine.checkpoints, engine.checkpoints.latest, checkpoint)
            and len(events) >= count and events[count - 1]["event_digest"] == digest)


def _open_canonical_once(engine, read_only=False, *, enabled=None):
    """Restore a checkpoint-bound state, replay verified tail, or full replay.

This adapter touches only the existing engine instance. It does not create a
parallel Canonical state service. Full replay remains the fallback authority.
"""
    started = time.perf_counter()
    metrics = {"path": "FULL_REPLAY", "restore_ms": None, "tail_replay_ms": None,
               "chain_scan_ms": None, "full_replay_ms": None,
               "tail_events_ms": None, "final_state_validation_ms": None,
               "unmeasured_value": "null means NOT_MEASURED",
               "timing_relationship": "inclusive total; tail_replay includes tail_events and final_state_validation",
               "full_replay_fallbacks": 0,
               "tail_events": 0, "restored_entities": 0, "fallback_reason": None,
               "checkpoint_id": None, "canonical_revision": None,
               "read_only": read_only, "replay_counter_unit": "EVENTS"}
    active = _ENABLED.get() if enabled is None else enabled
    # Enabling a generation must never be the format-activation operation.
    # A writer may keep an already-v0.2 store current, but the first commitment
    # is reserved for the explicit rollout operation.
    engine._state_commitment_on_checkpoint = False
    try:
        if not active:
            replay_start = time.perf_counter()
            try:
                stats = engine.open(read_only=read_only)
            finally:
                metrics["full_replay_ms"] = (time.perf_counter() - replay_start) * 1000
            latest = engine.checkpoints.latest
            if latest is not None:
                metrics["checkpoint_id"] = latest["checkpoint_id"]
                metrics["canonical_revision"] = "journal:" + latest["checkpoint_digest"]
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
                try:
                    latest = engine.checkpoints.load(read_only=True)
                    if latest is not None:
                        metrics["checkpoint_id"] = latest["checkpoint_id"]
                        metrics["canonical_revision"] = (
                            "journal:" + latest["checkpoint_digest"])
                    committed = latest["event_count"] if latest else None
                    events, _head, jstats = engine.journal.load(
                        committed_event_count=committed, read_only=True)
                finally:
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
                    try:
                        state, sequence, identity = _restore(engine, events)
                    finally:
                        metrics["restore_ms"] = (time.perf_counter() - restore_start) * 1000
                except RestoreRejected as exc:
                    metrics["fallback_reason"] = str(exc)
                else:
                    if not read_only:
                        from runtime.state_commitment import snapshot
                        engine._commitment_base = snapshot(state, sequence, _trusted_canonical_json=True)
                    metrics["restored_entities"] = state.entity_count()
                    metrics["identity"] = identity
                    metrics["checkpoint_id"] = identity["checkpoint_id"]
                    metrics["canonical_revision"] = identity[
                        "source_canonical_revision"]
                    tail_start = time.perf_counter()
                    try:
                        try:
                            if sequence < len(events):
                                state.enable_replay_digest_cache()
                                try:
                                    for event in events[sequence:]:
                                        state.validate_payload(event["event_type"], event["payload"])
                                        state.apply_event(event["event_type"], event["payload"])
                                finally:
                                    state.disable_replay_digest_cache()
                        finally:
                            metrics["tail_events_ms"] = (time.perf_counter() - tail_start) * 1000
                        # Preserve original engine semantics for uncheckpointed
                        # changes: never label a different state with old revision.
                        validation_start = time.perf_counter()
                        try:
                            if latest is not None:
                                if (sequence < len(events)
                                        or latest["checkpoint_digest"] != identity["source_checkpoint_digest"]):
                                    if state.aggregate_digest() != latest["state_digest"]:
                                        raise StateMismatchError("CHECKPOINT_FINAL_STATE_MISMATCH")
                                elif identity["state_digest"] != latest["state_digest"]:
                                    raise StateMismatchError("CHECKPOINT_FINAL_STATE_MISMATCH")
                        finally:
                            metrics["final_state_validation_ms"] = (time.perf_counter() - validation_start) * 1000
                        # Keep the restore source in identity; top-level diagnostics
                        # describe the state after verified tail replay.
                        if latest is not None:
                            metrics["checkpoint_id"] = latest["checkpoint_id"]
                            metrics["canonical_revision"] = (
                                "journal:" + latest["checkpoint_digest"])
                    finally:
                        metrics["tail_replay_ms"] = (time.perf_counter() - tail_start) * 1000
                    metrics["tail_events"] = len(events) - sequence
                    metrics["replay_executed"] = len(events) - sequence
                    metrics["path"] = "RESTORE_PLUS_TAIL" if sequence < len(events) else "DIRECT_RESTORE"
                    engine._state = state
                    engine._opened = True
                    engine._write_mode = not read_only
                    engine._state_commitment_on_checkpoint = bool(
                        active and not read_only)
                    engine._open_stats = {"events": len(events), "checkpointed_events": committed or 0,
                                          "projection_restore": dict(metrics)}
                    return engine._open_stats
            finally:
                if engine._write_mode and metrics["path"] == "FULL_REPLAY":
                    engine._writer_lock.release()
                    engine._write_mode = False
        metrics["full_replay_fallbacks"] = 1
        replay_start = time.perf_counter()
        try:
            stats = engine.open(read_only=read_only)
        finally:
            metrics["full_replay_ms"] = (time.perf_counter() - replay_start) * 1000
        latest = engine.checkpoints.latest
        if latest is not None:
            metrics["checkpoint_id"] = latest["checkpoint_id"]
            metrics["canonical_revision"] = (
                "journal:" + latest["checkpoint_digest"])
        if active and not read_only:
            engine._state_commitment_on_checkpoint = any(
                event["event_type"] == COMMITMENT_EVENT
                for event in engine.journal.events)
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
