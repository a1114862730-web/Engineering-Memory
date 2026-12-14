"""Cached H4 frames are only reusable for exact live SQL rows."""
from contextlib import closing
from unittest.mock import patch
import unittest

from runtime import sqlite_projection as db
from runtime import state
import test_public_projection_cost as cost
from test_public_storage import append_room


class ProjectionFrameTests(unittest.TestCase):
    def setUp(self):
        fixture = self.f = cost.ProjectionCostTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()

    def writer(self):
        w = self.enterContext(closing(db.SQLiteProjection(self.f.root)))
        w.open()
        return w

    def test_two_appends_reframe_only_new_rows_and_preserve_pinned_reader(self):
        old = self.enterContext(closing(db.SQLiteProjection(self.f.root, read_only=True)))
        old.open()
        w = self.writer()
        self.assertTrue("frames" in w._rw_cached_snap)
        with patch.object(db, "entity_digest_frame", wraps=state.entity_digest_frame) as frame:
            for i in (4, 5):
                event = append_room(self.f.engine, i)
                cp = self.f.engine.create_checkpoint()
                w.apply_event(event)
                self.assertEqual(w.state_digest(), cp["state_digest"])
                self.assertEqual(w.metadata()["state_digest"], cp["state_digest"])
            self.assertTrue(frame.called)
            original = {r["entity_id"] for r in self.f.rows}
            self.assertFalse(any(c.args[1] in original for c in frame.call_args_list))
        w.bind_checkpoint(cp)
        self.assertTrue(old.verify(self.f.cp)[0])
        self.assertEqual(old.entities(), self.f.rows)

    def test_type_content_and_membership_always_come_from_current_sql(self):
        w = self.writer()
        snap = w._rw_cached_snap
        w._conn.execute("BEGIN IMMEDIATE")
        try:
            for sql in ("UPDATE canonical_entities SET entity_type='PROVENANCE' WHERE rowid=1",
                        "UPDATE canonical_entities SET canonical_json=replace(canonical_json,'Storage test','Changed test')",
                        "DELETE FROM canonical_entities WHERE rowid=1"):
                w._conn.execute("SAVEPOINT one")
                w._conn.execute(sql)
                rows = w._conn.execute("SELECT entity_id, entity_type, canonical_json FROM canonical_entities")
                live = w._transaction_h4(rows, snap)
                self.assertNotEqual(live, self.f.cp["state_digest"])
                self.assertEqual(live, w.state_digest())
                w._conn.execute("ROLLBACK TO one")
                w._conn.execute("RELEASE one")
        finally:
            w._conn.execute("ROLLBACK")

    def test_rollover_checks_every_column_and_reuses_only_exact_frames(self):
        prev = db._previous_projection(self.f.path)
        self.f.update("UPDATE canonical_entities SET created_sequence=123 WHERE entity_id=?",
                      self.f.rows[0]["entity_id"])
        with closing(db.SQLiteProjection(self.f.root, read_only=True)) as reader:
            self.assertTrue(reader.verify(self.f.cp)[0])
            self.assertEqual(reader.entities()[0]["created_sequence"], 123)
            self.assertIsNot(reader._ro_entities_rows, prev["rows_dicts"])
            for key, frame in reader._ro_verified_entry["frames"].items():
                self.assertIs(frame, prev["frames"][key])

    def test_missing_row_must_not_survive_a_wal_generation_change(self):
        self.f.update("DELETE FROM canonical_entities WHERE entity_id=?", self.f.rows[-1]["entity_id"])
        with closing(db.SQLiteProjection(self.f.root, read_only=True)) as reader:
            self.assertFalse(reader.verify(self.f.cp)[0])
            self.assertIsNone(reader._ro_verified_entry)

    def test_identical_table_after_metadata_change_reuses_exact_order_without_redecoding(self):
        prev = db._previous_projection(self.f.path)
        self.f.update("UPDATE projection_metadata SET rebuilt_at='2026-02-03T00:00:00Z'")
        with patch.object(db, "_PREVERIFY_MIN_BYTES", 1), \
                closing(db.SQLiteProjection(self.f.root, read_only=True)) as reader:
            reader._replay_state = self.f.engine.state
            with patch.object(reader, "_snapshot_rows", side_effect=AssertionError("second decode")):
                reader.open()
            self.assertTrue(reader.verify(self.f.cp)[0])
            self.assertIs(reader._ro_entities_rows, prev["rows_dicts"])
            self.assertIsNot(reader._ro_verified_entry, prev)
            self.assertEqual(reader.metadata()["rebuilt_at"], "2026-02-03T00:00:00Z")
            self.assertEqual(reader.entities(), self.f.rows)

    def test_same_shape_altered_record_rejected_after_metadata_change(self):
        self.f.update("UPDATE canonical_entities SET canonical_json=replace(canonical_json,?,?) "
                      "WHERE entity_id=?", "Storage test", "Changed test", self.f.rows[-1]["entity_id"])
        with patch.object(db, "_PREVERIFY_MIN_BYTES", 1), \
                closing(db.SQLiteProjection(self.f.root, read_only=True)) as reader:
            reader._replay_state = self.f.engine.state
            self.assertFalse(reader.verify(self.f.cp)[0])
            self.assertIsNone(reader._ro_verified_entry)

    def test_duplicate_live_identity_never_collapses_into_a_valid_digest(self):
        w = self.writer()
        sql = "SELECT entity_id, entity_type, canonical_json FROM canonical_entities"
        rows = w._conn.execute(sql + " UNION ALL " + sql)
        with self.assertRaisesRegex(db.ProjectionError, "duplicate entity_id"):
            w._transaction_h4(rows, w._rw_cached_snap)

    def test_old_reader_keeps_its_proven_order_after_writer_commits_wal_change(self):
        w = self.writer()
        w._conn.execute("UPDATE projection_metadata SET rebuilt_at='2026-02-03T00:00:00Z'")
        with patch.object(db, "_PREVERIFY_MIN_BYTES", 1), \
                closing(db.SQLiteProjection(self.f.root, read_only=True)) as old:
            old._replay_state = self.f.engine.state
            self.assertTrue(old.verify(self.f.cp)[0])
            w._conn.execute("UPDATE canonical_entities SET entity_digest=? WHERE entity_id=?",
                            ("c" * 64, self.f.rows[0]["entity_id"]))
            self.assertEqual(old.entities(), self.f.rows)
            self.assertTrue(old.verify(self.f.cp)[0])
            with closing(db.SQLiteProjection(self.f.root, read_only=True)) as fresh:
                fresh._replay_state = self.f.engine.state
                self.assertFalse(fresh.verify(self.f.cp)[0])
                self.assertIsNone(fresh._ro_verified_entry)
