"""Lazy projection reads keep replay, writer and search proofs independent."""
from contextlib import closing
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from runtime import sqlite_projection as db, state_commitment as proof
from runtime.fts5_discovery import (
    Fts5DiscoveryIndex, FTS_HEALTH_CURRENT_AT_PROJECTION, FTS_HEALTH_REBUILD_REQUIRED,
)
from runtime.state import CanonicalState
import test_public_fts_cost as fts
import test_public_typed_reads as typed


class FastProjectionTests(unittest.TestCase):
    def fixture(self, case):
        item = case()
        self.addCleanup(item.doCleanups)
        item.setUp()
        return item

    def replay(self):
        self.enterContext(patch.object(db, "_proj_verified_cache", {}))
        self.enterContext(patch.object(proof, "_proven_snapshot_cache", {}))
        self.enterContext(patch.object(proof, "_INDEX_MIN_BYTES", 1))
        fixture = self.fixture(typed.PublicTypedReads)
        state = CanonicalState()
        for row in fixture.rows:
            state.restore_entity(row["entity_id"], row["entity_type"], json.loads(row["canonical_json"]))
        payload = dict(proof_version=1, prefix_sequence=1, prefix_event_digest="0"*64,
                       genesis_event_digest="0"*64, state_digest=state.aggregate_digest(),
                       scope_digest=proof.scope_digest(state))
        events = [dict(event_digest="0"*64),
                  dict(event_type=proof.COMMITMENT_EVENT, sequence_number=2,
                       previous_event_digest="0"*64, payload=payload)]
        reader = self.enterContext(closing(db.SQLiteProjection(fixture.root, read_only=True)))
        reader._replay_state = proof.restore_proven_snapshot(
            proof.snapshot(state, 2), events, state._schema_gate)[0]
        return reader, fixture

    def test_snapshot_marker_uses_the_same_clock_as_the_pinned_handle(self):
        reader, _ = self.replay()
        path = reader.db_path
        stat = os.stat
        actual = stat(path)
        with open(path, "rb") as stream:
            expected = db._stat_id(os.fstat(stream.fileno()))

        def creation_time(name, *args, **kwargs):
            if name != path:
                return stat(name, *args, **kwargs)
            # Windows can return creation time here and ChangeTime on the handle.
            return SimpleNamespace(st_dev=actual.st_dev, st_ino=actual.st_ino,
                                   st_size=actual.st_size, st_mtime_ns=actual.st_mtime_ns,
                                   st_ctime_ns=expected[-1] - 1)

        with patch.object(db, "_WINDOWS_HANDLE_TIMES", True), patch.object(os, "stat", creation_time):
            marker = db._pre_snapshot_marker(path)
            self.assertEqual(marker[0], expected)
            reader.open()
        self.assertIsNotNone(reader._ro_pin_signature)
        self.assertTrue(reader.verify()[0])

    def test_handle_change_after_marker_prevents_reusing_the_pin(self):
        reader, _ = self.replay()
        marker = db._pre_snapshot_marker(reader.db_path)
        self.assertIsNotNone(marker)
        main, wal, digest = marker
        changed = (*main[:4], main[4] + 1)
        with patch.object(db, "_pre_snapshot_marker", return_value=(changed, wal, digest)):
            reader.open()
        self.assertIsNone(reader._ro_pin_signature)
        self.assertIsNone(reader._ro_verified_entry)

    def test_same_snapshot_reuses_only_untouched_h1_and_rechecks_rows(self):
        reader, fixture = self.replay()
        key = next(r["entity_id"] for r in fixture.rows if r["entity_type"] == "MEMORY")
        reader._replay_state._entities[key][1].clear()
        with patch.object(db, "entity_digest_of", wraps=db.entity_digest_of) as digest:
            reader.open()
            statements = []
            reader._conn.set_trace_callback(statements.append)
            rooms = reader.entities_by_type("ROOM")
            self.assertEqual(len(rooms), 2)
            self.assertFalse(any("canonical_entities" in s for s in statements))
            self.assertTrue(reader.verify()[0])
            # scope_digest() already exposed the two rooms during replay.
            # Rehash those and the materialized memory, never untouched provenance.
            actual = [c.args[0].get("memory_id") or c.args[0].get("room_id")
                      for c in digest.call_args_list]
            self.assertCountEqual(actual, [key, *(r["room_id"] for r in rooms)])
            self.assertGreater(len(fixture.rows), len(actual))
            self.assertEqual(reader.entities(), fixture.rows)

    def test_same_size_edit_with_old_digest_is_rejected(self):
        reader, fixture = self.replay()
        room = next(r for r in fixture.rows if r["entity_type"] == "ROOM")
        changed = room["canonical_json"].replace("project:", "pr0ject:")
        self.assertNotEqual(changed, room["canonical_json"])
        with closing(db.SQLiteProjection(fixture.root)) as writer:
            writer.open()
            writer._conn.execute("UPDATE canonical_entities SET canonical_json=? WHERE entity_id=?",
                                 (changed, room["entity_id"]))
        ok, errors = reader.verify()
        self.assertFalse(ok)
        self.assertTrue(any("entity_digest" in s for s in errors), errors)

    def test_writer_only_decodes_accessed_rows_and_detaches_mutable_values(self):
        item = self.fixture(typed.ProjectionGenerationTests)
        with closing(db.SQLiteProjection(item.root)) as writer:
            writer.open()
            self.assertIsNotNone(writer._rw_cached_snap)
            expected = item.cp["state_digest"]
            with patch.object(json, "loads", wraps=json.loads) as loads:
                self.assertEqual(writer._state.aggregate_digest(), expected)
                self.assertEqual(loads.call_count, 0)
                row = writer._state._entities[item.first][1]
                self.assertEqual(loads.call_count, 1)
                row.clear()
                self.assertNotEqual(writer._state.aggregate_digest(), expected)
            self.assertTrue(writer._rw_cached_snap["parsed_by_id"][item.first][2])
            with closing(db.SQLiteProjection(item.root, read_only=True)) as reader:
                self.assertTrue(reader.verify(item.cp)[0])
                self.assertTrue(reader.entities_by_type("ROOM")[0])

    def test_segmented_fts_reuse_requires_both_file_generations(self):
        item = self.fixture(fts.FtsVerificationTests)

        def index():
            reader = self.enterContext(closing(db.SQLiteProjection(item.root, read_only=True)))
            return self.enterContext(closing(Fts5DiscoveryIndex(
                item.root, reader, read_only=True, projection_pinned=True)))

        self.assertEqual(index().health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        current = index()
        with patch.object(current, "verify", side_effect=AssertionError("duplicate verification")):
            self.assertEqual(current.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        item.change_digest()
        self.assertNotEqual(current.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        self.assertEqual(index().health(), FTS_HEALTH_REBUILD_REQUIRED)
