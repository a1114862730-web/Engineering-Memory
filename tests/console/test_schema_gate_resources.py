"""Schema resource reuse must preserve the full validator semantics."""
import copy
from pathlib import Path
import pytest
from runtime.schema_gate import SchemaGate, SchemaGateError


def test_schema_references_are_loaded_once_per_gate(world, monkeypatch):
    gate = SchemaGate()
    rows = [world["eng"].state.get(key) for key in world["eng"].state.entity_ids()]
    original = Path.read_text
    def guarded(path, *args, **kwargs):
        assert path.suffix != ".json" or not path.name.endswith(".schema.json"), "schema reread during validation"
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", guarded)
    for kind, entity in rows:
        gate.validate_entity(kind, entity)
        malformed = copy.deepcopy(entity)
        malformed["unrecognized_contract_field"] = True
        with pytest.raises(SchemaGateError):
            gate.validate_entity(kind, malformed)

@pytest.mark.parametrize('restore', [False, True])
def test_read_refresh_requires_a_new_durable_checkpoint(tmp_path, monkeypatch, restore):
    from tools.sqlite_restore_lab import freeze_seed
    from runtime.engine import JournalEngine
    from runtime.journal import JournalStore
    from runtime.ids import new_event_id
    from ingestion.projection_restore import open_canonical
    root = tmp_path / 'checkpoint-race'
    freeze_seed(root)
    writer = JournalEngine(str(root / 'canonical'))
    writer.open()
    memory_id = next(key for key in writer.state.entity_ids() if writer.state.get(key)[0] == 'MEMORY')
    original = JournalStore.load
    advanced = []
    def crossing(store, *args, **kwargs):
        if kwargs.get('read_only') and not advanced:
            advanced.append(True)
            writer.append_event(new_event_id(), 'ENTITY_LIFECYCLE_UPDATED',
                {'entity_type': 'MEMORY', 'entity_id': memory_id,
                 'changes': {'last_verified_at': '2026-09-19T00:00:00Z'}}, 'INGESTOR')
            scanned = original(store, *args, **kwargs)
            writer.create_checkpoint()
            return scanned
        return original(store, *args, **kwargs)
    monkeypatch.setattr(JournalStore, 'load', crossing)
    reader = JournalEngine(str(root / 'canonical'))
    try:
        open_canonical(reader, read_only=True, enabled=restore)
        assert advanced
        assert reader.state.aggregate_digest() == writer.state.aggregate_digest()
        assert reader.canonical_revision() == writer.canonical_revision()
    finally:
        reader.close()
        writer.close()

@pytest.mark.parametrize('restore', [False, True])
def test_read_refresh_does_not_accept_uncheckpointed_state(tmp_path, restore):
    from tools.sqlite_restore_lab import freeze_seed
    from runtime.engine import JournalEngine, StateMismatchError
    from runtime.ids import new_event_id
    from ingestion.projection_restore import open_canonical
    root = tmp_path / 'uncheckpointed'
    freeze_seed(root)
    writer = JournalEngine(str(root / 'canonical'))
    writer.open()
    memory_id = next(key for key in writer.state.entity_ids() if writer.state.get(key)[0] == 'MEMORY')
    writer.append_event(new_event_id(), 'ENTITY_LIFECYCLE_UPDATED',
        {'entity_type': 'MEMORY', 'entity_id': memory_id,
         'changes': {'last_verified_at': '2026-09-19T00:00:00Z'}}, 'INGESTOR')
    before = (root / 'canonical/events.jsonl').read_bytes()
    reader = JournalEngine(str(root / 'canonical'))
    try:
        with pytest.raises(StateMismatchError):
            open_canonical(reader, read_only=True, enabled=restore)
        assert (root / 'canonical/events.jsonl').read_bytes() == before
    finally:
        reader.close()
        writer.close()
