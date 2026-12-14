"""A verified projection may defer full objects, never their identity or scope."""
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

from runtime import sqlite_projection as db
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.readmodel_v2_sharded import _BuildEntities
import test_public_fast_projection as fast
import test_public_typed_reads as typed
from runtime.engine import JournalEngine
from runtime.readmodel_builder import BuildNotPublishableError
from runtime.readmodel_v2_sharded import ReadModelBuilderV2
from runtime.jcs import canonical_json


class DeferredProjectionTests(unittest.TestCase):
    def setUp(self):
        f = fast.FastProjectionTests()
        self.addCleanup(f.doCleanups)
        self.reader, self.fixture = f.replay()
        self.enterContext(patch.object(db, "_proj_cache_min_entities", 1))
        self.enterContext(patch.object(db, "_PREVERIFY_MIN_BYTES", 1))
        self.records = {row["entity_id"]: json.loads(row["canonical_json"])
                        for row in self.fixture.rows}
        self.memory = next(r for r in self.fixture.rows if r["entity_type"] == "MEMORY")

    def test_exact_snapshot_objects_not_decoded_for_open_scope_or_filters(self):
        with patch.object(json, "loads", wraps=json.loads) as decode:
            self.assertTrue(self.reader.verify()[0])
            self.assertEqual(self.reader.memory_candidates(policy=True), [])
            self.assertEqual(self.reader.memory_candidates(statuses=("ARCHIVED", "SUPERSEDED")), [])
            index = Fts5DiscoveryIndex(self.fixture.root, self.reader, read_only=True)
            for row, parsed in index._projection_rows():
                if row["entity_type"] not in ("MEMORY", "PROVENANCE"):
                    continue
                expected = self.records[row["entity_id"]]
                scope = expected.get("room_id", expected.get("room_scope"))
                self.assertEqual(index._scoped_entity(row, parsed)[1], scope)
                self.assertEqual(parsed.get("provenance_refs"), expected.get("provenance_refs"))
                self.assertEqual(parsed.get("evidence_refs"), expected.get("evidence_refs"))
        self.assertFalse(any('"memory_id"' in c.args[0] or '"provenance_id"' in c.args[0]
                             for c in decode.call_args_list))

    def test_read_interfaces_return_complete_detached_json(self):
        self.assertTrue(self.reader.verify()[0])
        for kind in ("MEMORY", "PROVENANCE"):
            expected = [self.records[r["entity_id"]] for r in self.fixture.rows if r["entity_type"] == kind]
            result = self.reader.entities_by_type(kind)
            self.assertEqual(result, expected)
            self.assertIs(type(result[0]), dict)
            self.assertEqual(list(self.reader.iter_fields(kind, (*expected[0], "missing"))), expected)
            result[0].clear()
            self.assertEqual(self.reader.entities_by_type(kind), expected)
        mid = self.memory["entity_id"]
        recall = self.reader.memory_candidates(superseded_ids={mid})
        self.assertEqual(recall, [self.records[mid]])
        recall[0]["provenance_refs"].clear()
        with closing(db.SQLiteProjection(self.fixture.root)) as writer:
            writer.open()
            self.assertIsNotNone(writer._rw_cached_snap)
            for source in (self.reader, writer):
                for eid, kind, entity, digest in source.entities_parsed():
                    self.assertEqual(entity, self.records[eid])
                    self.assertEqual(entity["entity_digest"], digest)
                    entity.clear()
            self.assertEqual(writer._state.get(mid)[1], self.records[mid])

    def test_touching_snapshot_disables_summary_reuse(self):
        key = self.memory["entity_id"]
        self.reader._replay_state._entities[key][1].clear()
        with patch.object(db, "entity_digest_of", wraps=db.entity_digest_of) as digest:
            self.assertTrue(self.reader.verify()[0])
        self.assertIn(self.records[key], [call.args[0] for call in digest.call_args_list])

    def test_same_size_scope_edit_cannot_borrow_identity(self):
        key = self.memory["entity_id"]
        room = self.records[key]["room_id"]
        other = next(k for k, value in self.records.items() if k != room and "room_type" in value)
        self.assertEqual(len(room), len(other))
        with closing(db.SQLiteProjection(self.fixture.root)) as writer:
            writer.open()
            writer._conn.execute("UPDATE canonical_entities SET canonical_json=replace(canonical_json,?,?) "
                                 "WHERE entity_id=?", (room, other, key))
        self.assertFalse(self.reader.verify()[0])
        self.assertIsNone(self.reader._ro_verified_entry)

    def test_read_model_gets_all_fields_and_private_values_are_immutable(self):
        self.assertTrue(self.reader.verify()[0])
        with closing(db.SQLiteProjection(self.fixture.root)) as writer:
            writer.open()
            parsed = writer._rw_cached_snap["parsed_by_id"]
            key = self.memory["entity_id"]
            view = parsed[key][2]
            expected = self.records[key]
            with self.assertRaises(AttributeError):
                view.key = "unexpected"
            for k, value in expected.items():
                self.assertEqual(view[k], value)
                self.assertEqual(view.get(k), value)
            self.assertEqual(view.get("unknown", "missing"), "missing")
            with self.assertRaises(KeyError):
                view["unknown"]
            view.get("provenance_refs").clear()
            self.assertEqual(view["provenance_refs"], expected["provenance_refs"])
            rendered = _BuildEntities(parsed)[key]["entity"]
            self.assertEqual(rendered, expected)
            rendered["provenance_refs"].clear()
            self.assertEqual(_BuildEntities(parsed)[key]["entity"], expected)

    def test_callback_across_generations_receives_a_full_copy(self):
        self.assertTrue(self.reader.verify()[0])
        self.reader.close()
        with closing(sqlite3.connect(self.reader.db_path, isolation_level=None)) as other:
            other.execute("UPDATE projection_metadata SET rebuilt_at='2026-02-03T00:00:00Z'")
        seen = []

        def visit(row, entity, digest):
            seen.append(row["entity_id"])
            self.assertEqual(entity, self.records[row["entity_id"]])
            self.assertEqual(entity["entity_digest"], digest.hex())
            entity.clear()

        with closing(db.SQLiteProjection(self.fixture.root, read_only=True)) as fresh:
            fresh.open(_skip_ro_state_restore=True)
            self.assertTrue(fresh._verify_snapshot(None, visit_row=visit)[0])
            self.assertCountEqual(seen, self.records)
            self.assertEqual(fresh.entities_by_type("MEMORY"), [self.records[self.memory["entity_id"]]])

    def test_embedded_id_mismatch_cannot_be_hidden_by_a_summary(self):
        key = self.memory["entity_id"]
        raw = self.memory["canonical_json"]
        changed = raw.replace(key, key[:-1] + ("1" if key.endswith("0") else "0"))
        with closing(sqlite3.connect(self.reader.db_path, isolation_level=None)) as other:
            other.execute("UPDATE canonical_entities SET canonical_json=? WHERE entity_id=?", (changed, key))
        ok, errors = self.reader.verify()
        self.assertFalse(ok)
        self.assertTrue(any("entity_id" in msg for msg in errors))
        self.assertIsNone(self.reader._ro_verified_entry)


class PersistedDigestTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(db, "_proj_verified_cache", {}))
        f = typed.PublicTypedReads()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.root = f.root
        self.row = next(r for r in f.rows if r["entity_type"] == "MEMORY")

    def damage(self, variant):
        entity = json.loads(self.row["canonical_json"])
        if variant == "missing":
            del entity["entity_digest"]
        else:
            entity["entity_digest"] = None if variant == "null" else "f" * 64
        with closing(sqlite3.connect(self.root / db.DEFAULT_DB_FILENAME, isolation_level=None)) as conn:
            conn.execute("UPDATE canonical_entities SET canonical_json=? WHERE entity_id=?",
                         (canonical_json(entity), self.row["entity_id"]))

    def test_corruption_denied_by_read_gate_and_output_builder(self):
        self.damage("changed")
        with typed.CanonicalSession(self.root) as view:
            self.assertEqual(view.read_gate()[0], "PROJECTION_INTEGRITY_FAILED")
            self.assertFalse(view.projection.verify_rows()[0])
            self.assertFalse(view.projection.verify()[0])
            self.assertEqual(view.projection.health(), db.HEALTH_REBUILD_REQUIRED)
        with closing(db.SQLiteProjection(self.root)) as writer:
            with self.assertRaises(BuildNotPublishableError):
                ReadModelBuilderV2(writer, self.root / "model").build(commit=False)

    def test_failed_bound_verification_never_publishes_a_snapshot(self):
        with patch.object(db, "_proj_cache_min_entities", 1), patch.object(db, "_PREVERIFY_MIN_BYTES", 1):
            for variant in ("changed", "missing", "null"):
                self.damage(variant)
                with self.subTest(variant=variant), typed.CanonicalSession(self.root) as view:
                    self.assertFalse(view.projection.verify()[0])
                    self.assertFalse(view.projection.verify_rows()[0])
                    self.assertIsNone(view.projection._ro_verified_entry)
                    self.assertFalse(db._proj_verified_cache)

    def test_missing_or_null_projection_digest_rebuilt_from_unmodified_journal(self):
        journal = self.root / "events.jsonl"
        original = journal.read_bytes()
        for variant in ("missing", "null"):
            self.damage(variant)
            with self.subTest(variant=variant), closing(JournalEngine(self.root)) as engine:
                engine.open(read_only=True)
                with closing(db.SQLiteProjection(self.root)) as writer:
                    writer.open()
                    self.assertFalse(writer.verify_rows()[0])
                    writer.rebuild(engine.journal.events, engine.checkpoints.latest)
                    self.assertTrue(writer.verify(engine.checkpoints.latest)[0])
                    self.assertEqual(writer.get_entity(self.row["entity_id"]), self.row)
            self.assertEqual(journal.read_bytes(), original)

    def test_legacy_cache_with_invalid_embedded_identity_is_not_reused(self):
        with patch.object(db, "_proj_cache_min_entities", 1):
            with closing(db.SQLiteProjection(self.root, read_only=True)) as reader:
                self.assertTrue(reader.verify()[0])
                cached = reader._ro_verified_entry
                self.assertIsNotNone(cached)
                cached["embedded_digests_ok"] = False
            with closing(db.SQLiteProjection(self.root, read_only=True)) as fresh:
                fresh.open()
                self.assertIsNone(fresh._ro_verified_entry)
                self.assertTrue(fresh.verify()[0])
                self.assertIsNot(fresh._ro_verified_entry, cached)
