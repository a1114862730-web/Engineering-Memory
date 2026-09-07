"""Synthetic-only authority attacks and process-death publication probes."""
import hashlib
import json
import multiprocessing
import os
from pathlib import Path

from tools.sqlite_restore_lab import opened
from runtime.engine import JournalEngine
from runtime.jcs import canonical_json
from runtime.state import entity_digest_of
from runtime.sqlite_projection import SQLiteProjection


def journal_hash(root):
    return hashlib.sha256((Path(root) / "canonical/events.jsonl").read_bytes()).hexdigest()


def poisoned_entity(engine, field="claim"):
    key = next(k for k in engine.state.entity_ids() if engine.state.get(k)[0] == "MEMORY")
    kind, entity = engine.state.get(key)
    entity[field] = "0" * 64 if field == "entity_digest" else "SYNTHETIC_NON_JOURNAL_POISON"
    if field != "entity_digest":
        entity["entity_digest"] = entity_digest_of(entity).hex()
    engine.state.restore_entity(key, kind, entity)
    return key, entity


def buggy_writer(root, variant="A"):
    """Existing checkpoint + projection binding APIs; no proof publisher."""
    before = journal_hash(root)
    engine = JournalEngine(str(Path(root) / "canonical"))
    engine.open()
    try:
        key, entity = poisoned_entity(engine)
        checkpoint = engine.create_checkpoint() if variant in ("A", "B") else engine.checkpoints.latest
        digest = engine.state.aggregate_digest()
    finally:
        engine.close()
    verified = None
    if variant in ("A", "C"):
        projection = SQLiteProjection(str(Path(root) / "canonical"))
        projection.open()
        try:
            conn = projection._conn
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE canonical_entities SET canonical_json=?,entity_digest=? WHERE entity_id=?",
                         (canonical_json(entity), entity["entity_digest"], key))
            if variant == "A":
                conn.execute("UPDATE projection_metadata SET state_digest=?,source_checkpoint_digest=NULL,source_canonical_revision=NULL WHERE id=1", (digest,))
            else:
                # Keep a plausible checkpoint/revision binding: rejection must
                # depend on content, not merely absent binding metadata.
                conn.execute("UPDATE projection_metadata SET state_digest=? WHERE id=1", (digest,))
            conn.execute("COMMIT")
            if variant == "A":
                projection.bind_checkpoint(checkpoint)
                verified = projection.verify(checkpoint)[0]
        finally:
            projection.close()
    assert before == journal_hash(root)
    results = {}
    for name, fast in (("full", False), ("fast", True)):
        try:
            state, stats = opened(root, fast)
            assert state["state_digest"] != digest, "POISON_ACCEPTED"
            results[name] = {"result": "CORRECT_STATE",
                "path": stats.get("projection_restore", {}).get("path"),
                "fallback_reason": stats.get("projection_restore", {}).get("fallback_reason")}
        except AssertionError:
            raise
        except Exception as exc:
            results[name] = {"result": "FAIL_CLOSED", "error": type(exc).__name__}
    return {"variant": variant, "journal_sha256_unchanged": before,
            "self_consistent_projection": verified,
            "projection_binding_preserved": variant == "C", **results}


PUBLICATION_CUTS = ("after_replay_before_commitment", "during_commitment_write",
                    "after_commitment_before_checkpoint", "after_checkpoint_before_projection",
                    "after_projection_before_response")


def publication_worker(root, cut):
    from runtime.journal import JournalStore
    from runtime.state import CanonicalState
    from runtime.state_commitment import COMMITMENT_EVENT
    engine = JournalEngine(str(Path(root) / "canonical"))
    engine.open()
    if cut == "after_replay_before_commitment":
        original = CanonicalState.aggregate_digest
        def stop_after_replay(state):
            value = original(state)
            if state is not engine.state:
                os._exit(91)
            return value
        CanonicalState.aggregate_digest = stop_after_replay
    if cut == "during_commitment_write":
        original_append = JournalStore.append
        def torn_append(store, event):
            if event["event_type"] == COMMITMENT_EVENT:
                data = (canonical_json(event) + "\n").encode()
                with open(store.events_path, "ab") as stream:
                    stream.write(data[:len(data) // 2])
                    stream.flush()
                    os.fsync(stream.fileno())
                os._exit(91)
            return original_append(store, event)
        JournalStore.append = torn_append
    engine.publish_state_commitment()
    if cut == "after_commitment_before_checkpoint":
        os._exit(91)
    checkpoint = engine.create_checkpoint()
    if cut == "after_checkpoint_before_projection":
        os._exit(91)
    projection = SQLiteProjection(engine.data_dir)
    projection.open()
    projection.apply_events(engine.journal.events[projection.metadata()["last_applied_sequence"]:])
    projection.bind_checkpoint(checkpoint)
    projection.close()
    if cut == "after_projection_before_response":
        os._exit(91)
    engine.close()


def publication_trial(root, cut):
    from tools.sqlite_restore_lab import bind_seed_commitment
    expected = opened(root)[0]
    ctx = multiprocessing.get_context("spawn")
    worker = ctx.Process(target=publication_worker, args=(str(root), cut))
    worker.start()
    worker.join(45)
    if worker.is_alive():
        worker.terminate()
        worker.join()
        raise RuntimeError("PUBLICATION_PROBE_TIMEOUT")
    assert worker.exitcode == 91
    read_result = "CORRECT_STATE"
    try:
        after, _ = opened(root, True)
        assert after["canonical_json"] == expected["canonical_json"]
    except Exception as exc:
        if isinstance(exc, AssertionError):
            raise
        assert cut == "during_commitment_write", (cut, str(exc))
        read_result = "FAIL_CLOSED_PARTIAL_TAIL"
    # Existing writer recovery truncates only the uncheckpointed partial tail.
    bind_seed_commitment(root)
    actual, stats = opened(root, True)
    assert actual == opened(root, False)[0]
    assert actual["canonical_json"] == expected["canonical_json"]
    assert stats["projection_restore"]["path"] == "DIRECT_RESTORE"
    before_retry = journal_hash(root)
    engine = JournalEngine(str(Path(root) / "canonical"))
    engine.open()
    try:
        event = engine.publish_state_commitment()
        assert engine.publish_state_commitment() == event
    finally:
        engine.close()
    assert journal_hash(root) == before_retry
    return {"cut": cut, "exit": worker.exitcode, "read_after_crash": read_result,
            "restart": "EXACT_DOMAIN_STATE", "duplicate_retry": "NO_JOURNAL_APPEND"}
