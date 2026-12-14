"""Projection reuse still requires the bytes and membership of every current row."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from runtime import sqlite_projection as projection
from runtime.engine import JournalEngine
from runtime.sqlite_projection import SQLiteProjection
import test_public_replay_snapshot as snapshot
from test_public_storage import append_room

if sys.flags.isolated:
    from console_runtime.canonical import CanonicalSession
else:
    with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "console"), *sys.path]):
        from console_runtime.canonical import CanonicalSession


class ProjectionTailTests(unittest.TestCase):
    def test_tail_reuses_verified_final_state_not_snapshot_prefix(self):
        fixture = snapshot.PublicReplaySnapshotTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        cp = fixture.append_tail()
        self.assertNotEqual(cp["state_digest"], fixture.proof["state_digest"])
        with closing(JournalEngine(fixture.root)) as engine, closing(SQLiteProjection(fixture.root)) as db:
            engine.open(read_only=True)
            db.rebuild(engine.journal.events, cp)
        with CanonicalSession(fixture.root) as session:
            self.assertEqual(session.engine._open_stats["projection_restore"]["path"], "RESTORE_PLUS_TAIL")
            with patch.object(session.engine.state, "aggregate_digest",
                              side_effect=AssertionError("recomputed confirmed final H4")):
                self.assertEqual(session.state_digest(), cp["state_digest"])
                session.require_current_projection()
                # A writer advances the Journal but leaves the pinned projection behind.
                with closing(JournalEngine(fixture.root)) as writer:
                    writer.open()
                    append_room(writer, 8)
                    newer = writer.create_checkpoint()
                self.assertNotEqual(cp["state_digest"], newer["state_digest"])
                self.assertEqual(session.state_digest(), cp["state_digest"])
                with CanonicalSession(fixture.root) as fresh:
                    self.assertEqual(fresh.state_digest(), newer["state_digest"])
                    self.assertEqual(fresh.read_gate()[0], "STALE_PROJECTION")


class ProjectionCostTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(projection, "_proj_verified_cache", {}))
        self.enterContext(patch.object(projection, "_proj_cache_min_entities", 1))
        self.engine = self.enterContext(closing(JournalEngine(self.root)))
        self.engine.open()
        for number in (2, 1, 3):
            append_room(self.engine, number)
        self.cp = self.engine.create_checkpoint()
        with closing(SQLiteProjection(self.root)) as db:
            db.rebuild(self.engine.journal.events, self.cp)
            self.path = db.db_path
        with closing(SQLiteProjection(self.root, read_only=True)) as reader:
            self.assertTrue(reader.verify(self.cp)[0])
            self.rows = reader.entities()
        self.assertEqual(len(projection._proj_verified_cache), 1)

    def update(self, statement, *args):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as other:
            other.execute(statement, args)

    def test_writer_reads_all_rows_but_rehashes_only_the_new_entity(self):
        with closing(SQLiteProjection(self.root)) as writer:
            writer.open()
            statements = []
            writer._conn.set_trace_callback(statements.append)
            before = {r["canonical_json"] for r in self.rows}
            event = append_room(self.engine, 4)
            cp = self.engine.create_checkpoint()
            digest = projection._entity_digest_from_canonical_json
            with patch.object(projection, "_entity_digest_from_canonical_json", wraps=digest) as compute:
                writer.apply_event(event)
            self.assertTrue(any("FROM canonical_entities" in sql for sql in statements))
            self.assertFalse(any(call.args[0] in before for call in compute.call_args_list))
            self.assertEqual(writer.metadata()["state_digest"], cp["state_digest"])
            writer.bind_checkpoint(cp)
        with closing(SQLiteProjection(self.root, read_only=True)) as reader:
            self.assertTrue(reader.verify(cp)[0])
            self.assertEqual(len(reader.entities()), 4)

    def test_cached_type_reads_preserve_order_and_detachment_without_redecoding(self):
        expected = [json.loads(r["canonical_json"]) for r in self.rows]
        with closing(SQLiteProjection(self.root, read_only=True)) as reader:
            reader.open()
            with patch.object(projection.json, "loads", side_effect=AssertionError("decoded again")):
                rooms = reader.entities_by_type("ROOM")
                self.assertEqual(rooms, expected)
                rooms[0].clear()
                self.assertEqual(reader.entities_by_type("ROOM"), expected)
                self.assertEqual(reader.entities_by_type("MEMORY"), [])
            reader.close()
            self.assertIsNone(reader._ro_by_type)
            self.update("UPDATE canonical_entities SET entity_digest=?", "a" * 64)
            reader.open()
            self.assertFalse(reader.verify(self.cp)[0])

    def test_new_generation_rechecks_rows_without_redigesting_unchanged_json(self):
        self.update("UPDATE projection_metadata SET rebuilt_at='2026-02-03T00:00:00Z'")
        with closing(SQLiteProjection(self.root, read_only=True)) as reader:
            reader.open()
            self.assertIsNone(reader._ro_verified_entry)
            with patch.object(projection, "entity_digest_of", wraps=projection.entity_digest_of) as digest:
                self.assertTrue(reader.verify(self.cp)[0])
                self.assertEqual(digest.call_count, 0)
            self.assertEqual(reader.entities(), self.rows)

    def test_changed_json_with_old_id_digest_and_length_is_rejected(self):
        raw = self.rows[0]["canonical_json"]
        changed = raw.replace("Storage test", "Changed test")
        self.assertNotEqual(raw, changed)
        self.assertEqual(len(raw), len(changed))
        self.update("UPDATE canonical_entities SET canonical_json=? WHERE entity_id=?",
                    changed, self.rows[0]["entity_id"])
        with closing(SQLiteProjection(self.root, read_only=True)) as reader:
            self.assertFalse(reader.verify(self.cp)[0])
            self.assertNotEqual(reader.state_digest(), self.cp["state_digest"])

    def test_current_ids_types_and_membership_determine_digest(self):
        with closing(SQLiteProjection(self.root)) as writer:
            writer.open()
            rows = [r.copy() for r in self.rows]
            for field, replacement in (("entity_id", "another"), ("entity_type", "PROVENANCE"),
                                       ("canonical_json", self.rows[1]["canonical_json"])):
                with self.subTest(field=field):
                    altered = [dict(rows[0], **{field: replacement}), *rows[1:]]
                    expected = writer._h4_from_rows(altered)
                    self.assertNotEqual(expected, self.cp["state_digest"])
                    self.assertEqual(writer._h4_from_rows(
                        iter(altered), writer._rw_cached_snap["parsed_by_id"]), expected)
            self.assertNotEqual(writer._h4_from_rows(
                rows[:-1], writer._rw_cached_snap["parsed_by_id"]), self.cp["state_digest"])

    def test_callback_cannot_mutate_prior_cached_generation(self):
        previous = next(iter(projection._proj_verified_cache.values()))
        expected = [json.loads(r["canonical_json"]) for r in self.rows]
        self.update("UPDATE projection_metadata SET rebuilt_at='2026-02-03T00:00:00Z'")
        with closing(SQLiteProjection(self.root, read_only=True)) as reader:
            reader.open()
            def consume(row, entity, digest):
                entity.clear()
            self.assertTrue(reader._verify_snapshot(self.cp, visit_row=consume)[0])
            self.assertEqual([p[2] for p in previous["parsed_entities"]], expected)
            self.assertEqual(reader.entities_by_type("ROOM"), expected)
        original = {"nested": [{"key": ["old"]}]}
        projection._copy_decoded_json(original)["nested"][0]["key"].append("new")
        self.assertEqual(original["nested"][0]["key"], ["old"])
