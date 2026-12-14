"""A verified writer must still prove every live row before publishing H4."""
from contextlib import closing
from unittest.mock import patch
import unittest

from runtime import sqlite_projection as db
import test_public_projection_cost as cost
from test_public_storage import append_room


class WriterOrderTests(unittest.TestCase):
    def setUp(self):
        fixture = self.f = cost.ProjectionCostTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.writer = self.enterContext(closing(db.SQLiteProjection(fixture.root)))
        self.writer.open()
        self.assertIsNotNone(self.writer._rw_cached_snap)

    def test_apply_and_bind_do_not_resort_history(self):
        writer = self.writer
        writer._conn.execute("PRAGMA reverse_unordered_selects=ON")
        for index in (5, 4):
            event = append_room(self.f.engine, index)
            cp = self.f.engine.create_checkpoint()
            with patch.object(db, "sorted", create=True, side_effect=AssertionError("sorted history")):
                writer.apply_event(event)
                writer.bind_checkpoint(cp)
            self.assertEqual(writer.metadata()["state_digest"], cp["state_digest"])
            with closing(db.SQLiteProjection(self.f.root, read_only=True)) as reader:
                self.assertTrue(reader.verify(cp)[0])
                self.assertEqual(reader.entities(), writer.entities())

    def test_trigger_edit_outside_upsert_rolls_back(self):
        writer = self.writer
        writer._conn.execute("CREATE TEMP TRIGGER unexpected AFTER INSERT ON canonical_entities "
                             "BEGIN UPDATE canonical_entities SET entity_digest=lower(hex(zeroblob(32))) "
                             "WHERE rowid=1; END")
        event = append_room(self.f.engine, 4)
        with self.assertRaises(db.ProjectionError):
            writer.apply_event(event)
        self.assertIsNone(writer._rw_cached_snap)
        self.assertEqual(writer.entities(), self.f.rows)
        self.assertTrue(writer.verify(self.f.cp)[0])

    def test_direct_apply_rejects_valid_digest_with_conflicting_inner_id(self):
        event = append_room(self.f.engine, 4)
        wrong = dict(event["payload"]["entity"], room_id="ROOM-%026d" % 5)
        altered = dict(event, payload=dict(event["payload"], entity=wrong))
        del altered["event_digest"]
        altered["event_digest"] = db.jcs_sha256_hex(altered)
        with self.assertRaisesRegex(db.ProjectionEventRejectedError, "entity_id"):
            self.writer.apply_event(altered)
        self.assertEqual(self.writer.entities(), self.f.rows)
        self.assertTrue(self.writer.verify(self.f.cp)[0])
        self.writer.apply_event(event)
        self.writer.bind_checkpoint(self.f.engine.create_checkpoint())

    def test_update_replaces_one_frame_and_preserves_old_reader(self):
        writer = self.writer
        row = self.f.rows[1]
        event = self.f.engine.append_event(
            event_id="EVT-%026d" % 4, event_type="ENTITY_LIFECYCLE_UPDATED", producer="INGESTOR",
            recorded_at="2026-01-02T00:00:00Z",
            payload={"entity_type": "ROOM", "entity_id": row["entity_id"], "changes": {"status": "CLOSED"}},
        )
        cp = self.f.engine.create_checkpoint()
        with closing(db.SQLiteProjection(self.f.root, read_only=True)) as old:
            self.assertTrue(old.verify(self.f.cp)[0])
            writer.apply_event(event)
            writer.bind_checkpoint(cp)
            self.assertEqual(old.entities(), self.f.rows)
        with closing(db.SQLiteProjection(self.f.root, read_only=True)) as reader:
            self.assertTrue(reader.verify(cp)[0])
            actual = reader.entities()
            self.assertEqual(len(actual), len(self.f.rows))
            self.assertEqual(actual[1]["created_sequence"], row["created_sequence"])
            self.assertEqual(actual[1]["updated_sequence"], event["sequence_number"])
            self.assertNotEqual(actual[1]["entity_digest"], row["entity_digest"])

    def test_trigger_edit_during_bind_never_reaches_published_snapshot(self):
        writer = self.writer
        writer._conn.execute("CREATE TEMP TRIGGER unexpected AFTER UPDATE ON projection_metadata "
                             "BEGIN DELETE FROM canonical_entities WHERE rowid=1; END")
        with self.assertRaises(db.ProjectionError):
            writer.bind_checkpoint(self.f.cp)
        self.assertIsNone(writer._rw_cached_snap)
        self.assertEqual(writer.entities(), self.f.rows)
        with closing(db.SQLiteProjection(self.f.root, read_only=True)) as reader:
            self.assertTrue(reader.verify(self.f.cp)[0])
            self.assertEqual(reader.entities(), self.f.rows)

    def test_trigger_cannot_replace_expected_sql_with_an_unrelated_change(self):
        writer = self.writer
        conn = writer._conn
        event = append_room(self.f.engine, 4)
        conn.execute("CREATE TEMP TABLE unrelated (id INTEGER)")
        for operation in ("insert", "apply_metadata", "bind_metadata"):
            target = "INSERT ON canonical_entities" if operation == "insert" else "UPDATE ON projection_metadata"
            conn.execute(f"CREATE TEMP TRIGGER substitute BEFORE {target} BEGIN "
                         "INSERT INTO unrelated VALUES (1); SELECT RAISE(IGNORE); END")
            with self.subTest(operation=operation), self.assertRaises(db.ProjectionError):
                if operation == "bind_metadata":
                    self.assertIsNone(writer._rw_cached_snap)
                    writer.bind_checkpoint(self.f.cp)
                else:
                    writer.apply_event(event)
            conn.execute("DROP TRIGGER substitute")
            self.assertEqual(conn.execute("SELECT count(*) FROM unrelated").fetchone()[0], 0)
            self.assertEqual(writer.entities(), self.f.rows)
            self.assertTrue(writer.verify(self.f.cp)[0])

    def test_live_membership_and_each_frame_input_are_mandatory(self):
        writer = self.writer
        snap = writer._rw_cached_snap
        eid, kind, _, _, _, raw = next(iter(snap["parsed_by_id"].values()))
        query = "SELECT entity_id, entity_type, canonical_json FROM canonical_entities"
        for sql in (query + " WHERE rowid<>1", query + " UNION ALL " + query,
                    query.replace("entity_type", "'PROVENANCE'"),
                    query.replace("entity_id", "entity_id || 'x'"),
                    query.replace("canonical_json", "replace(canonical_json,'Storage test','Changed test')")):
            with self.subTest(sql=sql), self.assertRaises(db.ProjectionError):
                writer._upsert_h4(writer._conn.execute(sql), snap, eid, kind, raw, snap["frames"][eid])

    def test_same_writer_after_binding_keeps_only_verified_state(self):
        writer = self.writer
        writer.bind_checkpoint(self.f.cp)
        with patch.object(writer, "_restore_state", wraps=writer._restore_state) as restore:
            writer.apply_event(append_room(self.f.engine, 4))
            self.assertEqual(restore.call_count, 0)
            writer.bind_checkpoint(self.f.engine.create_checkpoint())
            prior = writer._rw_mutation_token()
            self.f.update("UPDATE canonical_entities SET created_sequence=created_sequence+1 WHERE rowid=1")
            self.assertNotEqual(prior, writer._rw_mutation_token())
            writer.apply_event(append_room(self.f.engine, 5))
            self.assertEqual(restore.call_count, 1)
            self.assertIsNone(writer._rw_cached_snap)
