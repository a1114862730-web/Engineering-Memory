"""Journal-unchanged attack boundary and explicit mixed-version compatibility."""
import json
import hashlib
import pytest

from tools.sqlite_restore_lab import freeze_seed, clone, opened, bind_seed_commitment, manifest
from tools.state_commitment_lab import buggy_writer, poisoned_entity, publication_trial, PUBLICATION_CUTS
from runtime.engine import JournalEngine, StateMismatchError, EngineError
from runtime.state import CanonicalState
from runtime.envelope import compute_event_digest
from runtime.jcs import canonical_json
from runtime.ids import new_event_id
from runtime.state_commitment import COMMITMENT_EVENT
from ingestion.projection_restore import open_canonical


def durable_manifest(root):
    # The OS exclusively locks writer.lock while publication is being tested.
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file() and p.name != "writer.lock"}


@pytest.fixture(scope="module")
def seeds(tmp_path_factory):
    root = tmp_path_factory.mktemp("commitment-seeds")
    freeze_seed(root / "legacy", commitment=False)
    clone(root / "legacy", root / "bound")
    bind_seed_commitment(root / "bound")
    return root


def test_old_new_off_on_and_no_domain_migration(seeds, tmp_path):
    legacy = clone(seeds / "legacy", tmp_path / "old")
    bound = clone(seeds / "bound", tmp_path / "new")
    old_full, _ = opened(legacy)
    old_fast, stats = opened(legacy, True)
    assert old_full == old_fast
    assert stats["projection_restore"]["fallback_reason"] == "JOURNAL_STATE_COMMITMENT_MISSING"
    new_full, _ = opened(bound)
    new_fast, stats = opened(bound, True)
    assert new_full == new_fast
    assert stats["projection_restore"]["path"] == "DIRECT_RESTORE"
    assert old_full["canonical_json"] == new_full["canonical_json"]


def test_bound_projection_discard_and_rebuild_preserves_journal(seeds, tmp_path):
    from runtime.sqlite_projection import SQLiteProjection
    from tools.state_commitment_lab import journal_hash
    root = clone(seeds / "bound", tmp_path / "rebuild")
    expected = opened(root)[0]
    before = journal_hash(root)
    engine = JournalEngine(str(root / "canonical"))
    engine.open(read_only=True)
    projection = SQLiteProjection(engine.data_dir)
    try:
        projection.discard()
        actual, stats = opened(root, True)
        assert actual == expected
        assert stats["projection_restore"]["path"] == "FULL_REPLAY"
        projection.rebuild(engine.journal.events, engine.checkpoints.latest)
    finally:
        projection.close()
        engine.close()
    actual, stats = opened(root, True)
    assert actual == expected
    assert stats["projection_restore"]["path"] == "DIRECT_RESTORE"
    assert journal_hash(root) == before


@pytest.mark.parametrize("store", ["legacy", "bound"])
@pytest.mark.parametrize("variant", ["A", "B", "C"])
def test_joint_derived_writer_cannot_create_state(seeds, tmp_path, store, variant):
    result = buggy_writer(clone(seeds / store, tmp_path / "attack"), variant)
    if variant in ("A", "B"):
        assert result["full"]["result"] == result["fast"]["result"] == "FAIL_CLOSED"
    else:
        assert result["fast"]["result"] == "CORRECT_STATE"
        assert result["projection_binding_preserved"]
        if store == "bound":
            assert result["fast"]["fallback_reason"] == "PROJECTION_INTEGRITY_MISMATCH"
    if variant == "A":
        assert result["self_consistent_projection"] is True


@pytest.mark.parametrize("field", ["claim", "entity_digest"])
def test_poisoned_generator_cannot_elevate_memory(seeds, tmp_path, field):
    root = clone(seeds / "legacy", tmp_path / "poison")
    engine = JournalEngine(str(root / "canonical"))
    engine.open()
    try:
        poisoned_entity(engine, field)
        before = durable_manifest(root)
        with pytest.raises(StateMismatchError, match="NOT_JOURNAL_DERIVED"):
            engine.publish_state_commitment()
        assert durable_manifest(root) == before
    finally:
        engine.close()


def test_publisher_replays_fresh_bytes_not_journal_mirror(seeds, tmp_path):
    root = clone(seeds / "legacy", tmp_path / "mirror")
    engine = JournalEngine(str(root / "canonical"))
    engine.open()
    try:
        key, wrong = poisoned_entity(engine)
        for event in engine.journal._events:
            if event["payload"].get("entity_id") == key:
                event["payload"]["entity"] = wrong
        with pytest.raises(StateMismatchError):
            engine.publish_state_commitment()
    finally:
        engine.close()


def test_publisher_requires_writer_and_public_append_cannot_supply_proof(seeds, tmp_path):
    root = clone(seeds / "legacy", tmp_path / "lock")
    engine = JournalEngine(str(root / "canonical"))
    engine.open(read_only=True)
    try:
        before = manifest(root)
        with pytest.raises(EngineError, match="WRITER_LOCK"):
            engine.publish_state_commitment()
        with pytest.raises(EngineError, match="INDEPENDENT_REPLAY"):
            engine.append_event(new_event_id(), COMMITMENT_EVENT, {}, "SYSTEM")
        assert manifest(root) == before
    finally:
        engine.close()


@pytest.mark.parametrize("field,value", [("proof_version", 99), ("prefix_sequence", 1),
    ("prefix_event_digest", "0" * 64), ("genesis_event_digest", "0" * 64),
    ("state_digest", "0" * 64), ("scope_digest", "0" * 64)])
def test_invalid_proof_never_restores(seeds, tmp_path, field, value):
    root = clone(seeds / "bound", tmp_path / "invalid")
    journal = root / "canonical/events.jsonl"
    events = [json.loads(line) for line in journal.read_text().splitlines()]
    events[-1]["payload"][field] = value
    events[-1].pop("event_digest")
    events[-1]["event_digest"] = compute_event_digest(events[-1])
    journal.write_text("".join(canonical_json(event) + "\n" for event in events), encoding="utf-8")
    # Journal mutation is only malformed-input coverage, NOT host-tamper resistance.
    for fast in (False, True):
        with pytest.raises(Exception):
            opened(root, fast)


@pytest.mark.parametrize("field", ["state_digest", "scope_digest"])
def test_semantic_replay_rejects_chain_valid_wrong_proof(seeds, field):
    from runtime.journal import JournalStore
    from runtime.schema_gate import SchemaGate
    events = [json.loads(line) for line in (seeds / "bound/canonical/events.jsonl").read_text().splitlines()]
    events[-1]["payload"][field] = "0" * 64
    events[-1].pop("event_digest")
    events[-1]["event_digest"] = compute_event_digest(events[-1])
    JournalStore.validate_chain(events)
    state = CanonicalState(schema_gate=SchemaGate())
    for event in events[:-1]:
        state.validate_payload(event["event_type"], event["payload"])
        state.apply_event(event["event_type"], event["payload"])
    with pytest.raises(ValueError, match="REPLAY_STATE_MISMATCH"):
        state.validate_payload(COMMITMENT_EVENT, events[-1]["payload"])


def test_read_refresh_requires_observed_new_checkpoint(seeds, tmp_path, monkeypatch):
    import ingestion.projection_restore as adapter
    root = clone(seeds / "bound", tmp_path / "publishing")
    writer = JournalEngine(str(root / "canonical"))
    writer.open()
    key = next(k for k in writer.state.entity_ids() if writer.state.get(k)[0] == "MEMORY")
    writer.append_event(new_event_id(), "ENTITY_LIFECYCLE_UPDATED",
        {"entity_type": "MEMORY", "entity_id": key,
         "changes": {"last_verified_at": "2026-09-07T00:00:00Z"}}, "INGESTOR")
    sleeps = []
    def publish_on_wait(seconds):
        sleeps.append(seconds)
        writer.create_checkpoint()
    monkeypatch.setattr(adapter.time, "sleep", publish_on_wait)
    try:
        actual, _ = opened(root, True)
        assert actual == opened(root)[0]
        assert sleeps == [0.05]
    finally:
        writer.close()


def test_routine_restore_does_not_semantically_replay_memories(seeds, tmp_path, monkeypatch):
    root = clone(seeds / "bound", tmp_path / "reuse")
    expected = opened(root)[0]
    calls = []
    original = CanonicalState.apply_event
    def observed(state, event_type, payload):
        calls.append(payload.get("entity_type"))
        return original(state, event_type, payload)
    monkeypatch.setattr(CanonicalState, "apply_event", observed)
    actual, stats = opened(root, True)
    assert actual == expected
    assert "MEMORY" not in calls
    assert stats["projection_restore"]["replay_executed"] == 0


@pytest.mark.parametrize("poison_base", [False, True])
def test_reused_proof_cannot_elevate_poisoned_writer(seeds, tmp_path, poison_base):
    root = clone(seeds / "bound", tmp_path / "reused")
    engine = JournalEngine(str(root / "canonical"))
    open_canonical(engine, enabled=True)
    try:
        key, entity = poisoned_entity(engine)
        if poison_base:
            sequence, raw = engine._commitment_base
            entries = json.loads(raw)
            entries[key][1] = entity
            engine._commitment_base = sequence, canonical_json(entries)
        before = durable_manifest(root)
        with pytest.raises(StateMismatchError):
            engine.create_checkpoint()
        assert durable_manifest(root) == before
    finally:
        engine.close()


def test_verified_base_reuse_replays_only_authoritative_tail(seeds, tmp_path, monkeypatch):
    root = clone(seeds / "bound", tmp_path / "suffix")
    engine = JournalEngine(str(root / "canonical"))
    open_canonical(engine, enabled=True)
    calls = []
    original = CanonicalState.apply_event
    try:
        key = next(k for k in engine.state.entity_ids() if engine.state.get(k)[0] == "MEMORY")
        engine.append_event(new_event_id(), "ENTITY_LIFECYCLE_UPDATED",
            {"entity_type": "MEMORY", "entity_id": key,
             "changes": {"last_verified_at": "2026-09-07T00:00:00Z"}}, "INGESTOR")
        def observed(state, event_type, payload):
            calls.append(event_type)
            return original(state, event_type, payload)
        monkeypatch.setattr(CanonicalState, "apply_event", observed)
        engine.create_checkpoint()
        assert calls == ["ENTITY_LIFECYCLE_UPDATED"]
    finally:
        engine.close()
    assert opened(root)[0] == opened(root, True)[0]


@pytest.mark.parametrize("cut", PUBLICATION_CUTS)
def test_publication_death_restart_duplicate_retry(seeds, tmp_path, cut):
    result = publication_trial(clone(seeds / "legacy", tmp_path / "crash"), cut)
    assert result["restart"] == "EXACT_DOMAIN_STATE"
    assert result["duplicate_retry"] == "NO_JOURNAL_APPEND"
