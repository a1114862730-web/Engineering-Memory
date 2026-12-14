"""Segmented restore must prove bytes even on a warm process."""
from contextlib import closing
import os
from unittest.mock import patch
import unittest

from ingestion.projection_restore import open_canonical
from runtime import journal
from runtime.engine import JournalEngine
from runtime.segments import create_layout, journal_files
from test_public_storage import append_room
import test_public_replay_snapshot as fixtures


class IndexedJournalTests(unittest.TestCase):
    def setUp(self):
        f = fixtures.PublicReplaySnapshotTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.root = f.root
        self.original = journal.JournalStore(self.root).load(read_only=True)[0]
        with closing(JournalEngine(self.root)) as first:
            open_canonical(first, read_only=True)
            first.journal.events[0]["payload"]["entity"]["title"] = "mutated copy"

    def test_same_bytes_skip_chain_recalculation_without_sharing_events(self):
        with closing(JournalEngine(self.root)) as a, closing(JournalEngine(self.root)) as b:
            with patch.object(journal, "jcs_sha256_hex", wraps=journal.jcs_sha256_hex) as h:
                open_canonical(a, read_only=True)
                open_canonical(b, read_only=True)
                self.assertEqual(h.call_count, 0)
            a.journal.events[0]["payload"].clear()
            self.assertEqual(b.journal.events, self.original)
            self.assertTrue(b.journal.has_event(self.original[0]["event_id"]))
            self.assertEqual(b.journal.last_event, self.original[-1])

    def test_unchanged_stamp_and_resealed_layout_are_not_content_proof(self):
        paths = journal_files(self.root)
        raw = paths[0].read_bytes()
        st = paths[0].stat()
        changed = raw.replace(b"Storage test", b"StoragE test", 1)
        self.assertNotEqual(raw, changed)
        paths[0].write_bytes(changed)
        os.utime(paths[0], ns=(st.st_atime_ns, st.st_mtime_ns))
        with closing(JournalEngine(self.root)) as bad:
            with self.assertRaises(journal.CorruptionError):
                open_canonical(bad, read_only=True)
        replaced = self.root.parent / "changed.jsonl"
        replaced.write_bytes(b"".join(p.read_bytes() for p in paths))
        (self.root / "events.jsonl").rename(self.root.parent / "old")
        (self.root / "journal-layout.json").rename(self.root.parent / "marker")
        create_layout(self.root, replaced, 4096)
        with closing(JournalEngine(self.root)) as bad:
            with self.assertRaises(journal.CorruptionError):
                open_canonical(bad)
            self.assertFalse(bad._writer_lock.held)

    def test_changed_tail_still_checks_prefix_ids_and_independent_replay(self):
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            ev = append_room(writer, 7)
            writer.create_checkpoint()
            expected = self.original + [ev]
            self.assertEqual(writer.journal.events, expected)
        with closing(JournalEngine(self.root)) as other:
            open_canonical(other)
            self.assertEqual(other.journal.events, expected)
            duplicate = dict(ev, event_id=self.original[0]["event_id"],
                             previous_event_digest=ev["event_digest"],
                             sequence_number=ev["sequence_number"]+1)
            del duplicate["event_digest"]
            duplicate["event_digest"] = journal.jcs_sha256_hex(duplicate)
            other.journal.append(duplicate)
        with closing(JournalEngine(self.root)) as reader:
            with self.assertRaisesRegex(journal.CorruptionError, "same event_id"):
                open_canonical(reader, read_only=True)

    def test_verified_lazy_rows_match_full_load_for_noncanonical_input(self):
        raw = b"\n  " + b"".join(p.read_bytes() for p in journal_files(self.root)).rstrip()
        raw = raw.replace(b"Storage test", b"Storage\\u0020test", 1)
        source = self.root.parent / "noncanonical.jsonl"
        source.write_bytes(raw)
        other = self.root.parent / "noncanonical"
        other.mkdir()
        create_layout(other, source, 4096)
        for indexed in (False, True, True):
            store = journal.JournalStore(other)
            store.load(read_only=True, _indexed=indexed)
            self.assertEqual(store.events, self.original)
            self.assertEqual(store.head["byte_offset"], len(raw))

    def test_actor_match_and_collision_rechecked_against_original_events(self):
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            ev = self.original[0]
            payload = dict(ev["payload"])
            new_id = "ROOM-" + "0"*25 + "8"
            payload.update(entity_id=new_id, entity=dict(payload["entity"], room_id=new_id))
            added = writer.append_event(event_id="EVT-" + "0"*25 + "8",
                                        event_type="ENTITY_CREATED", producer="INGESTOR",
                                        payload=payload, actor="ingestion:demo")
            writer.create_checkpoint()
        with patch.object(journal, "hash", return_value=0, create=True):
            for _ in range(2):
                with closing(JournalEngine(self.root)) as reader:
                    open_canonical(reader, read_only=True)
                    store = reader.journal
                    end = added["sequence_number"]
                    self.assertEqual(list(store.events_for_actor("ingestion:other", end)), [])
                    self.assertEqual(list(store.events_for_actor("ingestion:demo", end - 1)), [])
                    self.assertEqual(list(store.events_for_actor("ingestion:demo", end)), [added])
                    self.assertEqual(list(store.events_for_actor("ingestion:demo", end + 1)), [added])
                    self.assertEqual(list(store.events_for_actor("ingestion:demo", -1)), [])

    def test_fallback_with_small_index_and_oversize_segment(self):
        for limit in (0, 1):
            with patch.object(journal, "_INDEX_MAX_SEGMENTS", limit):
                for _ in range(2):
                    with closing(JournalEngine(self.root)) as reader:
                        open_canonical(reader, read_only=True)
                        self.assertEqual(reader.journal.events, self.original)
        with patch.object(journal, "_INDEX_MAX_BATCH", 1):
            with closing(JournalEngine(self.root)) as reader:
                open_canonical(reader, read_only=True)
                self.assertEqual(reader.journal.events, self.original)

    def test_actor_filter_matches_export_and_stops_at_bound(self):
        with closing(JournalEngine(self.root)) as reader:
            open_canonical(reader, read_only=True)
            store = reader.journal
            for actor in ("unknown", self.original[0].get("actor")):
                for stop in (-1, 0, 1, len(self.original)-1, len(self.original)):
                    expected = [e for e in self.original[:stop] if e.get("actor") == actor]
                    self.assertEqual(list(store.events_for_actor(actor, stop)), expected)
            self.assertEqual(store.events, self.original)
