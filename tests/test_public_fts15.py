"""Verify scopes and both copies of discovery text against the pinned projection."""
from contextlib import closing
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from runtime.fts5_discovery import FTS_HEALTH_REBUILD_REQUIRED, FtsIndexNotReadyError

if sys.flags.isolated:
    from console_runtime.orchestrator import OrchestratorGateway
else:
    with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "console"), *sys.path]):
        from console_runtime.orchestrator import OrchestratorGateway


class FtsAlignedTests(unittest.TestCase):
    def setUp(self):
        from test_public_fts_cost import FtsVerificationTests
        self.f = FtsVerificationTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def test_direct_single_room_checks_need_no_scoped_tuple(self):
        idx = self.f.read_index()
        with patch.object(idx, "_scoped_entity", side_effect=AssertionError("extra tuples")):
            self.assertEqual(idx.verify(), (True, []))

    def test_missing_extra_and_misbound_virtual_records_reject_search(self):
        conn = self.f.index._conn
        for sql in (
            "UPDATE fts5_discovery SET entity_id='different' WHERE rowid=1",
            "INSERT INTO fts5_discovery(entity_id,body) VALUES ('extra','Storage')",
            "DELETE FROM fts5_discovery WHERE rowid=1",
            "UPDATE fts5_discovery SET rowid=-1 WHERE rowid=1",
        ):
            with self.subTest(sql=sql):
                self.f.index.rebuild()
                self.assertEqual(conn.execute(sql).rowcount, 1)
                self.assertEqual(self.f.read_index().health(), FTS_HEALTH_REBUILD_REQUIRED)

    def test_two_character_text_change_invalidates_a_warm_witness(self):
        idx = self.f.read_index()
        args = dict(allowed_room_scope=[self.f.first], eligible_ids=[self.f.first])
        self.assertTrue(idx.search("St", **args)["candidates"])
        self.f.index._conn.execute(
            "UPDATE search_documents SET searchable_text=replace(searchable_text,'Storage','qxample')"
            " WHERE entity_id=?", (self.f.first,))
        with self.assertRaises(FtsIndexNotReadyError):
            self.f.read_index().search("qx", **args)

    def test_duplicate_scope_after_valid_first_row_cannot_escape_last_document(self):
        conn = self.f.index._conn
        last = conn.execute("SELECT max(entity_id) FROM search_documents").fetchone()[0]
        conn.execute("INSERT INTO search_document_rooms VALUES (?, 'ZZZ')", (last,))
        idx = self.f.read_index()
        self.assertEqual(idx.verify(), (False, ["stale room scope: " + last]))
        self.assertEqual(idx.health(), FTS_HEALTH_REBUILD_REQUIRED)
        with self.assertRaises(FtsIndexNotReadyError):
            idx.search("Storage", allowed_room_scope=["ZZZ"])

    def test_aligned_but_wrong_denormalized_and_membership_pair_is_rejected(self):
        conn = self.f.index._conn
        values = (self.f.second, self.f.first)
        conn.execute("UPDATE search_documents SET room_scope=? WHERE entity_id=?", values)
        conn.execute("UPDATE search_document_rooms SET room_id=? WHERE entity_id=?", values)
        self.assertEqual(self.f.read_index().verify(),
                         (False, ["stale room scope: " + self.f.first]))

    def test_extra_leading_scope_and_missing_next_scope_still_reported_in_order(self):
        conn = self.f.index._conn
        conn.execute("INSERT INTO search_document_rooms VALUES ('AA', 'AA')")
        conn.execute("DELETE FROM search_document_rooms WHERE entity_id=?", (self.f.second,))
        self.assertEqual(self.f.read_index().verify(),
                         (False, ["orphan room scope row: AA",
                                  "stale room scope: " + self.f.second]))


class FtsRecallTextTests(unittest.TestCase):
    def test_same_length_damage_never_silently_replaces_a_history_match(self):
        from runtime.fts5_discovery import Fts5DiscoveryIndex
        from runtime.sqlite_projection import SQLiteProjection
        from test_public_typed_reads import PublicTypedReads
        fixture = PublicTypedReads()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        root = fixture.root
        gateway = OrchestratorGateway(root, root / "run", root / "model", read_only=True)

        def history(query):
            return gateway.recall(project_id="project:sample", query=query, intent="HISTORY")

        with closing(SQLiteProjection(root)) as db, closing(Fts5DiscoveryIndex(root, db)) as index:
            for both in (False, True):
                with self.subTest(both=both):
                    index.rebuild()
                    conn = index._conn
                    rid, text = conn.execute(
                        "SELECT rowid,searchable_text FROM search_documents WHERE entity_type='MEMORY'"
                    ).fetchone()
                    bad = text.replace("typed read", "qxysamplez")
                    self.assertNotEqual(bad, text)
                    conn.execute("UPDATE fts5_discovery SET body=? WHERE rowid=?", (bad, rid))
                    if both:
                        conn.execute("UPDATE search_documents SET searchable_text=? WHERE rowid=?", (bad, rid))
                    wrong = history("qxysamplez")
                    self.assertFalse(wrong["result"]["included"]["memories"])
                    self.assertTrue(wrong["warnings"])
                    self.assertFalse(index.verify()[0])
                    self.assertEqual(db.entities(), fixture.rows)
            index.rebuild()
            self.assertTrue(history("typed read")["result"]["included"]["memories"])
            self.assertFalse(history("qxysamplez")["result"]["included"]["memories"])
