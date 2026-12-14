"""Typed reads must leave the pinned projection and returned values independent."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from ingestion.envelope import build_envelope
from ingestion.normalizer import Normalizer
from runtime.engine import JournalEngine
from runtime.envelope import ID_FIELD_BY_TYPE
from runtime import sqlite_projection as projection
from runtime.sqlite_projection import ProjectionError, SQLiteProjection
from test_public_storage import append_room

if sys.flags.isolated:
    from console_runtime.canonical import CanonicalProjectionStaleError, CanonicalSession
else:
    with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "console"), *sys.path]):
        from console_runtime.canonical import CanonicalProjectionStaleError, CanonicalSession


class ProjectionGenerationTests(unittest.TestCase):
    """Change the real database between observation and use. Do not fake hashes."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(projection, "_proj_verified_cache", {}))
        with closing(JournalEngine(self.root)) as engine, closing(SQLiteProjection(self.root)) as db:
            engine.open()
            for i in range(1, 52):
                append_room(engine, i)
            self.cp = engine.create_checkpoint()
            db.rebuild(engine.journal.events, self.cp)
        with closing(SQLiteProjection(self.root, read_only=True)) as reader:
            self.assertTrue(reader.verify(self.cp)[0])
            self.first = reader.entities()[0]["entity_id"]
        self.assertEqual(len(projection._proj_verified_cache), 1)
        self.changed = False

    def interleave(self, db, method):
        def run(*args, **kwargs):
            if not self.changed:
                self.changed = True
                with closing(sqlite3.connect(db.db_path, isolation_level=None)) as other:
                    updated = other.execute(
                        "UPDATE canonical_entities SET entity_digest = ? WHERE entity_id = ?",
                        ("c" * 64, self.first))
                    self.assertEqual(updated.rowcount, 1)
            return method(*args, **kwargs)
        return run

    def check_changed(self, db):
        self.assertTrue(self.changed)
        self.assertFalse(db.verify_rows()[0])
        self.assertFalse(db.verify(self.cp)[0])
        self.assertEqual(db.entities()[0], db.get_entity(self.first))

    def test_external_commit_during_writer_attach_discards_old_generation(self):
        with closing(SQLiteProjection(self.root)) as writer:
            copy = self.interleave(writer, projection._copy_decoded_json)
            with patch.object(projection, "_copy_decoded_json", copy):
                writer.open()
            self.check_changed(writer)

    def test_external_commit_during_checkpoint_cache_publication(self):
        with closing(SQLiteProjection(self.root)) as writer:
            writer.open()
            sign = self.interleave(writer, projection._full_db_wal_signature)
            with patch.object(projection, "_full_db_wal_signature", sign):
                writer.bind_checkpoint(self.cp)
            with closing(SQLiteProjection(self.root, read_only=True)) as reader:
                reader.open()
                self.check_changed(reader)

    def test_external_commit_during_close_is_not_certified_by_old_writer(self):
        with closing(SQLiteProjection(self.root)) as writer:
            writer.open()
            writer.bind_checkpoint(self.cp)
            retire = self.interleave(writer, writer._invalidate_write_caches)
            with patch.object(writer, "_invalidate_write_caches", retire):
                writer.close()
        with closing(SQLiteProjection(self.root, read_only=True)) as reader:
            reader.open()
            self.check_changed(reader)


class PublicTypedReads(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with closing(JournalEngine(self.root)) as engine, closing(SQLiteProjection(self.root)) as db:
            engine.open()
            append_room(engine, 2, "project:other")
            room = append_room(engine, 1, "project:sample")["payload"]["entity"]
            env = build_envelope(b"typed read", "fixture://read", "TEST_RESULT",
                                 room["room_id"], "INGESTOR", "local-file-adapter-v1", "1", "read.txt")
            rows = Normalizer().normalize(env, room, claim_text="typed read", sensitivity_class="PUBLIC")
            for i, (kind, entity) in enumerate(rows.candidates, 3):
                engine.append_event(
                    event_id="EVT-%026d" % i, event_type="ENTITY_CREATED", producer="INGESTOR",
                    payload={"entity_type": kind, "entity_id": entity[ID_FIELD_BY_TYPE[kind]],
                             "entity": entity})
            db.rebuild(engine.journal.events, engine.create_checkpoint())
            self.rows = db.entities()

    def test_narrow_read_before_and_after_full_materialization(self):
        with CanonicalSession(self.root) as session:
            session.require_current_projection()
            db = session.projection
            for cached in (False, True):
                if cached:
                    self.assertEqual(db.entities(), self.rows)
                with self.subTest(cached=cached), patch.object(
                        db, "entities", side_effect=AssertionError("copied the whole projection")):
                    for kind in ("ROOM", "MEMORY", "PROVENANCE", "RELATION", "ROOM' OR 1=1 --"):
                        expected = [json.loads(row["canonical_json"]) for row in self.rows
                                    if row["entity_type"] == kind]
                        self.assertEqual(session.entities_by_type(kind), expected)
                    rooms = session.rooms()
                    self.assertEqual([r["project_id"] for r in rooms], ["project:sample", "project:other"])
                    rooms[0].clear()
                    self.assertEqual(session.rooms()[0]["project_id"], "project:sample")
            self.assertEqual(db.entities(), self.rows)

    def test_pinned_reader_validates_once_without_a_writer_state(self):
        with CanonicalSession(self.root) as session:
            db = session.projection
            self.assertEqual(db._state.entity_count(), 0)
            statements = []
            db._conn.set_trace_callback(statements.append)
            session.require_current_projection()
            self.assertTrue(db.verify()[0])
            self.assertEqual(db.state_digest(), session.state_digest())
            scans = [s for s in statements if "FROM canonical_entities" in s]
            self.assertEqual(len(scans), 1, scans)

    def test_read_open_rejects_malformed_json_even_outside_requested_type(self):
        with closing(SQLiteProjection(self.root)) as db:
            db.open()
            db._conn.execute("UPDATE canonical_entities SET canonical_json = '{' WHERE entity_type = 'MEMORY'")
        with closing(SQLiteProjection(self.root, read_only=True)) as reader:
            with self.assertRaises(ProjectionError):
                reader.open()
            self.assertIsNone(reader._conn)

    def test_old_projection_entry_retires_but_existing_reader_stays_pinned(self):
        with patch.object(projection, "_proj_cache_min_entities", 1), \
                patch.object(projection, "_proj_verified_cache", {}):
            with closing(SQLiteProjection(self.root, read_only=True)) as first:
                self.assertTrue(first.verify()[0])
            with closing(SQLiteProjection(self.root, read_only=True)) as pinned:
                pinned.open()
                self.assertEqual(pinned._state.entity_count(), 0)
                old = pinned.entities()
                self.assertEqual(old, self.rows)
                # Publish the next byte identity without modifying an in-use reader.
                prior = pinned._ro_verified_entry
                self.assertIsNotNone(prior)
                key = next(iter(projection._proj_verified_cache))
                projection._proj_cache_put(key[0], "new-main", None, {})
                self.assertIsNone(projection._proj_cache_get(*key))
                self.assertEqual(pinned.entities(), old)

    def test_current_gate_detects_damage_outside_requested_type(self):
        with closing(SQLiteProjection(self.root)) as db:
            db.open()
            db._conn.execute("UPDATE canonical_entities SET entity_digest = ? WHERE entity_type = 'MEMORY'",
                             ("f" * 64,))
        with CanonicalSession(self.root) as session:
            with self.assertRaises(CanonicalProjectionStaleError):
                session.require_current_projection()
