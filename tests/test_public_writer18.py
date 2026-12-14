"""Verified writer reuse must not lend objects or trust FTS metadata alone."""
from contextlib import closing
import unittest

from runtime.sqlite_projection import SQLiteProjection
from runtime.state import CanonicalState, aggregate_digest_of


class WriterColumnsTests(unittest.TestCase):
    def test_projection_columns_keep_only_scalars_until_touched(self):
        from test_public_projection_cost import ProjectionCostTests
        fixture = ProjectionCostTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with closing(SQLiteProjection(fixture.root)) as writer:
            writer.open()
            snap = writer._rw_cached_snap
            self.assertIsNotNone(snap)
            view = writer._state._entities
            self.assertTrue(all(type(v) is str for v in view._rows.values()))
            self.assertEqual(writer._state.aggregate_digest(), fixture.cp["state_digest"])
            self.assertEqual(list(view), list(snap["parsed_by_id"]))
            key = next(iter(view))
            other = CanonicalState()
            other._restore_verified_projection(snap["parsed_by_id"].values())
            value = view[key][1]
            self.assertNotIn(key, view._texts)
            self.assertNotIn(key, view._digests)
            value["nested"] = [{"value": "writer only"}]
            self.assertNotIn("nested", other._entities[key][1])
            self.assertNotIn("nested", snap["parsed_by_id"][key][2])
            self.assertNotEqual(writer._state.aggregate_digest(), fixture.cp["state_digest"])
            self.assertEqual(other.aggregate_digest(), fixture.cp["state_digest"])
            self.assertEqual(writer._state.aggregate_digest(), aggregate_digest_of(dict(view)))

    def test_unread_replacement_deletion_and_type_filter(self):
        from test_public_projection_cost import ProjectionCostTests
        fixture = ProjectionCostTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with closing(SQLiteProjection(fixture.root)) as db:
            db.open()
            view = db._state._entities
            keys = list(view)
            view[keys[0]] = "MEMORY", {"x": 1}
            del view[keys[1]]
            self.assertEqual(set(view._texts), set(keys[2:]))
            self.assertEqual(set(view._digests), set(keys[2:]))
            self.assertEqual(list(view.by_type("MEMORY")), [(keys[0], {"x": 1})])
            self.assertEqual({k for k, _ in view.by_type("ROOM")}, set(keys[2:]))
            self.assertEqual(db._state.aggregate_digest(), aggregate_digest_of(dict(view)))


class FtsDeltaTests(unittest.TestCase):
    def test_rowid_lookup_is_limited_to_changed_and_orphan_docs(self):
        from test_public_fts_cost import FtsVerificationTests
        f = FtsVerificationTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        conn = f.index._conn
        traces = []
        conn.set_trace_callback(traces.append)
        self.addCleanup(conn.set_trace_callback, None)
        self.assertEqual(f.index.sync()["documents_changed"], 0)
        self.assertFalse(any("SELECT ROWID" in s.upper() for s in traces))
        f.change_digest()
        self.assertEqual(f.index.sync()["documents_changed"], 1)
        self.assertEqual(sum("SELECT ROWID" in s.upper() for s in traces), 1)
        self.assertEqual(f.index.verify(), (True, []))
