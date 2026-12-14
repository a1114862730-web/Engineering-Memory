"""Cold opens must never rely on speculative results alone."""
from contextlib import closing
import os
import threading
import unittest
from unittest.mock import patch

from ingestion.projection_restore import open_canonical
from runtime import replay_snapshot as disk, state_commitment as proof, state
from runtime.engine import JournalEngine
from runtime.journal import JournalStore, CorruptionError
import test_public_replay_snapshot as fixtures


class Cold15(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.PublicReplaySnapshotTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.enterContext(patch.object(proof, "_proven_snapshot_cache", {}))
        self.enterContext(patch.object(proof, "_INDEX_MIN_BYTES", 0))
        self.enterContext(patch.object(disk, "_PREPARE_MIN", 1, create=True))
        self.enterContext(patch.object(disk, "_PREPARE_EVENTS", 1, create=True))
        self.enterContext(patch.object(os, "cpu_count", return_value=8))

    def test_single_index_overlaps_scan_and_only_verified_state_is_published(self):
        finished = threading.Event()
        load = JournalStore.load
        index = proof._index_rows

        def build(*a):
            result = index(*a)
            finished.set()
            return result

        def verify(reader, *a, **kw):
            self.assertTrue(finished.wait(3))
            self.assertFalse(proof._proven_snapshot_cache)
            return load(reader, *a, **kw)

        with patch.object(proof, "_index_rows", side_effect=build) as built, \
                patch.object(JournalStore, "load", verify):
            self.assertEqual(self.f.read()["path"], "DIRECT_RESTORE")
            self.assertEqual(built.call_count, 1)
        with patch.object(disk, "_prepare", side_effect=AssertionError("warm")):
            self.assertEqual(self.f.read()["path"], "DIRECT_RESTORE")

    def test_same_stamp_content_change_after_preparation_cannot_pass(self):
        path = self.f.path
        stamp = path.stat()
        original = path.read_bytes()
        changed = original.replace(b"Storage test", b"Invalid text", 1)
        self.assertNotEqual(original, changed)
        self.assertEqual(len(original), len(changed))
        prepare = disk._prepare

        def edit(*a):
            result = prepare(*a)
            path.write_bytes(changed)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            return result

        with patch.object(disk, "_prepare", side_effect=edit):
            self.assertEqual(self.f.read()["fallback_reason"], "SNAPSHOT_INVALID")
        self.assertFalse(proof._proven_snapshot_cache)

    def test_failed_chain_does_not_accept_or_publish_an_index(self):
        with patch.object(JournalStore, "load", side_effect=CorruptionError("broken")), \
                patch.object(disk, "_prepare", wraps=disk._prepare) as started:
            with self.assertRaises(CorruptionError):
                self.f.read()
            self.assertEqual(started.call_count, 1)
        self.assertFalse(proof._proven_snapshot_cache)

    def test_preparation_unavailable_takes_normal_verified_path(self):
        with patch.object(disk, "_prepare", side_effect=OSError("unavailable")) as failed:
            self.assertEqual(self.f.read()["path"], "DIRECT_RESTORE")
            self.assertEqual(failed.call_count, 1)
        proof._proven_snapshot_cache.clear()
        with patch.object(disk.ThreadPoolExecutor, "submit", side_effect=RuntimeError):
            self.assertEqual(self.f.read()["path"], "DIRECT_RESTORE")

    def test_new_tail_and_checked_scope_survive_prepare(self):
        self.f.append_tail()
        with patch.object(disk, "_prepare", wraps=disk._prepare) as started:
            result = self.f.read()
            self.assertEqual(started.call_count, 1)
            self.assertEqual(result["path"], "RESTORE_PLUS_TAIL")
            self.assertEqual(result["replay_executed"], 1)

    def test_busy_slot_and_oversize_use_original_reader(self):
        with patch.object(disk, "_prepare", side_effect=AssertionError("extra worker")):
            with disk._prepare_slot:
                self.assertEqual(self.f.read()["path"], "DIRECT_RESTORE")
            proof._proven_snapshot_cache.clear()
            with patch.object(disk, "_PREPARE_MAX", 1):
                self.assertEqual(self.f.read()["path"], "DIRECT_RESTORE")

    def test_prepared_index_cannot_replace_the_current_scope_proof(self):
        with closing(JournalEngine(self.f.root)) as reader:
            reader.open(read_only=True)
            events = reader.journal.events
            with disk.prepare_while_scanning(self.f.root, len(events)) as pending:
                self.assertIsNotNone(pending)
            self.assertIsNotNone(pending.result())
            events[-1]["payload"]["scope_digest"] = "0" * 64
            with self.assertRaises(disk.SnapshotRejected):
                disk.restore_snapshot(reader, events, lambda *_: True, pending=pending)
            self.assertFalse(proof._proven_snapshot_cache)

    def test_preparation_checks_size_again_at_read_time(self):
        # Simulate a replacement between scheduling and the worker's own stat.
        with patch.object(disk, "_PREPARE_MAX", self.f.path.stat().st_size - 1), \
                patch.object(disk.Path, "open", side_effect=AssertionError("oversize")):
            self.assertIsNone(disk._prepare(self.f.path, 1 << 20))

    def test_failed_preparation_returns_no_exception_with_retained_data(self):
        with patch.object(proof, "_index_rows", side_effect=ValueError("bad last row")):
            with disk.prepare_while_scanning(self.f.root, 1) as pending:
                self.assertIsNotNone(pending)
            self.assertIsNone(pending.exception())
            self.assertIsNone(pending.result())
        self.assertFalse(proof._proven_snapshot_cache)

    def test_interrupt_during_submission_releases_reservation_and_propagates(self):
        slot = threading.BoundedSemaphore(1)
        with patch.object(disk, "_prepare_slot", slot), \
                patch.object(disk.ThreadPoolExecutor, "submit", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                with disk.prepare_while_scanning(self.f.root, 1):
                    self.fail("interrupted submission cannot continue")
            self.assertTrue(slot.acquire(blocking=False))
            slot.release()

    def test_search_text_is_derived_from_verified_fields_and_bounded(self):
        from runtime.search_text import search_text
        import json

        def indexed(value):
            item = dict(memory_id="k", room_id="r", status="ACTIVE", memory_type="FACT",
                        freshness_status="FRESH", claim=value, summary=None, topics=["甲", "乙"])
            item["entity_digest"] = state.entity_digest_of(item).hex()
            raw = json.dumps({"k": ["MEMORY", item]}, ensure_ascii=False, separators=(",", ":"))
            return proof._index_rows(raw, False)["k"], item

        row, item = indexed("工程 😀")
        self.assertEqual(row.search_text, "工程 😀\n甲 | 乙")
        self.assertEqual(row.search_text, search_text("MEMORY", item))
        row, item = indexed("z" * 4096)
        self.assertIsNotNone(row.summary)
        self.assertIsNone(row.search_text)
        self.assertTrue(search_text("MEMORY", item).endswith("甲 | 乙"))

    def test_writers_do_not_prepare(self):
        with patch.object(disk, "_prepare", side_effect=AssertionError("writer")):
            with closing(JournalEngine(self.f.root)) as engine:
                open_canonical(engine)
                self.assertEqual(engine.state.aggregate_digest(), self.f.proof["state_digest"])

    def test_summary_cannot_hide_changed_id_refs_or_alias_a_list(self):
        item = dict(memory_id="x", room_id="r", memory_type="FACT", status="ACTIVE",
                    freshness_status="KNOWN", provenance_refs=["a"])
        self.assertIsNone(state._snapshot_summary("MEMORY", "y", item))
        fields = state._snapshot_summary("MEMORY", "x", item)
        item["provenance_refs"].append([])
        self.assertEqual(fields, ("r", "FACT", "ACTIVE", "KNOWN", ("a",), None))
        self.assertIsNone(state._snapshot_summary("MEMORY", "x", item))
        for refs in (None, [1], ["r"] * 65, "raw"):
            item["provenance_refs"] = refs
            self.assertIsNone(state._snapshot_summary("MEMORY", "x", item))
