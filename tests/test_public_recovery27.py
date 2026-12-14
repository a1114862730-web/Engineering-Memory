"""Only a final incomplete append can be considered for single-file recovery."""
from contextlib import closing
from pathlib import Path
import os
import json
import tempfile
import unittest
from unittest.mock import patch

from ingestion.projection_restore import open_canonical
from runtime import checkpoint, journal
from runtime.jcs import canonical_json, jcs_sha256_hex
from runtime.engine import JournalEngine, CheckpointMismatchError, StateMismatchError
from test_public_storage import append_room


class RecoveryBoundary(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(journal, "_JOURNAL_PREFIX_CACHE", {}))
        self.enterContext(patch.object(journal, "_JOURNAL_PREFIX_CACHE_MIN_BYTES", 1))

    def make(self, total=1, checkpoint=1, offset=0):
        root = self.base / str(len(list(self.base.iterdir())))
        with closing(JournalEngine(root)) as engine:
            engine.open()
            for i in range(1, total + 1):
                append_room(engine, i + offset)
                if i == checkpoint:
                    engine.create_checkpoint()
        return root

    @staticmethod
    def evidence(root):
        return {f.name: f.read_bytes() for f in root.iterdir()
                if f.name in ("journal_head.json", "events.jsonl")}

    def rejected(self, root, reader, error=journal.CorruptionError, adapter=False):
        before = self.evidence(root)
        try:
            with closing(JournalEngine(root)) as engine, self.assertRaises(error):
                if adapter:
                    open_canonical(engine, read_only=reader, enabled=True)
                else:
                    engine.open(read_only=reader)
        finally:
            self.assertEqual(self.evidence(root), before)

    def test_malformed_line_never_discards_valid_successor(self):
        for limit in (1, 65536):
            for cp in (0, 1, 3):
                for reader in (True, False):
                    with self.subTest(limit=limit, cp=cp, reader=reader), \
                            patch.object(journal, "_JOURNAL_PREFIX_CACHE_MAX_BYTES", limit):
                        root = self.make(3, cp)
                        path = root / "events.jsonl"
                        a, b, c = path.read_bytes().splitlines(True)
                        path.write_bytes(a + b"!" + b[1:] + c)
                        if cp == 0:
                            (root / "journal_head.json").unlink()
                        self.rejected(root, reader)

    def test_complete_bad_last_line_cannot_be_torn_append(self):
        for tail in (b'{"x":\n', b'{"x":\r\n', b'{"x":}\n', b'!\n\n'):
            for reader in (True, False):
                with self.subTest(tail=tail, reader=reader):
                    root = self.make()
                    with (root / "events.jsonl").open("ab") as stream:
                        stream.write(tail)
                    self.rejected(root, reader, adapter=True)

    def test_warm_prefix_does_not_hide_later_damage(self):
        root = self.make(3)
        path = root / "events.jsonl"
        a, b, c = path.read_bytes().splitlines(True)
        path.write_bytes(a)
        # A genuine older generation cannot already have the future head.
        (root / "journal_head.json").unlink()
        journal.JournalStore(root).load(read_only=True)
        self.assertIn(os.path.abspath(path), journal._JOURNAL_PREFIX_CACHE)
        path.write_bytes(a + b[:-3] + b"!!\n" + c)
        self.rejected(root, False)

    def test_wrong_checkpoint_never_repairs_head_or_fragment(self):
        root = self.make()
        other = self.make(offset=8)
        (root / "events.jsonl").write_bytes((other / "events.jsonl").read_bytes() + b'{"a":')
        self.rejected(root, False, CheckpointMismatchError)

    def test_failed_state_replay_never_repairs_tail(self):
        root = self.make(2)
        with (root / "events.jsonl").open("ab") as stream:
            stream.write(b'{"a":')
        self.rejected(root, False, StateMismatchError)

    def test_replay_failure_never_regenerates_missing_journal_head(self):
        root = self.make(2)
        (root / "journal_head.json").unlink()
        self.rejected(root, False, StateMismatchError)

    def test_inconsistent_but_self_checksummed_checkpoint_rejected(self):
        for count in (0, 2):
            with self.subTest(count=count):
                root = self.make()
                path, = (root / "checkpoints").glob("checkpoint-*.json")
                cp = json.loads(path.read_bytes())
                cp.pop("checkpoint_digest")
                cp["event_count"] = count
                cp["checkpoint_digest"] = jcs_sha256_hex(cp)
                path.write_bytes(canonical_json(cp).encode() + b"\n")
                before = path.read_bytes()
                self.rejected(root, True, checkpoint.CorruptionError)
                self.rejected(root, False, checkpoint.CorruptionError)
                self.assertEqual(path.read_bytes(), before)

    def test_invalid_unterminated_value_and_merged_records_must_survive(self):
        for tail in (b'not json', b'{"a":}', b'{"a":q', b'{}{"pending":'):
            with self.subTest(tail=tail):
                root = self.make()
                with (root / "events.jsonl").open("ab") as stream:
                    stream.write(tail)
                self.rejected(root, False)

    def test_durable_head_ahead_of_truncated_last_record_preserves_it(self):
        root = self.make(2)
        path = root / "events.jsonl"
        path.write_bytes(path.read_bytes()[:-18])
        self.rejected(root, False)

    def test_exact_boundary_loss_must_not_erase_the_more_recent_head(self):
        for suffix in (b"", b"\n"):
            for reader in (True, False):
                with self.subTest(suffix=suffix, reader=reader):
                    root = self.make(2)
                    path = root / "events.jsonl"
                    path.write_bytes(path.read_bytes().splitlines(True)[0] + suffix)
                    self.rejected(root, reader)

    def test_head_observed_after_reader_started_cannot_invalidate_a_short_view(self):
        root = self.make(2)
        path = root / "events.jsonl"
        first = path.read_bytes().splitlines(True)[0]
        target = root / "journal_head.json"
        ahead = target.read_bytes()
        target.unlink()
        fstat = os.fstat
        def observe(fd):
            from types import SimpleNamespace
            if fstat(fd).st_size == path.stat().st_size:
                target.write_bytes(ahead)
                return SimpleNamespace(st_size=len(first))
            return fstat(fd)
        with patch.object(os, "fstat", observe):
            events, head, _ = journal.JournalStore(root).load(read_only=True)
        self.assertEqual(len(events), 1)
        self.assertEqual(head["last_event_sequence"], 1)
        self.assertEqual(target.read_bytes(), ahead)

    def test_hardlink_cannot_redirect_recovery_into_another_copy(self):
        root = self.make()
        path = root / "events.jsonl"
        path.write_bytes(path.read_bytes() + b'{"t":')
        alias = self.base / "alias"
        os.link(path, alias)
        before = alias.read_bytes()
        self.rejected(root, False)
        self.assertEqual(before, alias.read_bytes())

    def test_changed_stream_during_replay_rejected_before_truncate(self):
        replay = JournalEngine._replay_state
        for limit in (1, 65536):
            for edit in ("append", "same stamp", "replace"):
                with self.subTest(limit=limit, edit=edit), \
                        patch.object(journal, "_JOURNAL_PREFIX_CACHE_MAX_BYTES", limit):
                    root = self.make()
                    path = root / "events.jsonl"
                    start = path.read_bytes() + b'{"a":'
                    path.write_bytes(start)
                    changed = start + b"1}\n" if edit == "append" else start.replace(b'"a":', b'"b":')
                    stamp = path.stat()

                    def concurrent(engine, events, latest):
                        value = replay(engine, events, latest)
                        if edit == "replace":
                            path.rename(root / "old")
                        path.write_bytes(changed)
                        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                        return value

                    with patch.object(JournalEngine, "_replay_state", concurrent), \
                            closing(JournalEngine(root)) as engine, self.assertRaises(journal.CorruptionError):
                        engine.open()
                    self.assertEqual(path.read_bytes(), changed)
                    if edit == "replace":
                        self.assertEqual((root / "old").read_bytes(), start)

    def test_real_partial_recovers_only_after_read_only_and_full_replay(self):
        for limit in (1, 65536):
            with self.subTest(limit=limit), patch.object(journal, "_JOURNAL_PREFIX_CACHE_MAX_BYTES", limit):
                root = self.make()
                path = root / "events.jsonl"
                good = path.read_bytes()
                path.write_bytes(good + b'{"payload":{"message":"unfinished')
                (root / "journal_head.json").unlink()
                before = self.evidence(root)
                with closing(JournalEngine(root)) as reader:
                    reader.open(read_only=True)
                    self.assertTrue(reader.partial_tail_detected)
                self.assertEqual(before, self.evidence(root))
                with closing(JournalEngine(root)) as writer:
                    writer.open()
                    self.assertFalse(writer.partial_tail_detected)
                    self.assertEqual(path.read_bytes(), good)
                    self.assertTrue((root / "journal_head.json").is_file())
                    append_room(writer, 2)
                    writer.create_checkpoint()
                with closing(JournalEngine(root)) as reader:
                    self.assertEqual(reader.open(read_only=True)["events"], 2)
