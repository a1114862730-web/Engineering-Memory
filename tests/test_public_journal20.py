"""A local reader of a segment cannot decide a global commitment binding."""
from unittest import TestCase
from unittest.mock import patch
from runtime import journal, segments
from runtime.jcs import jcs_sha256_hex
from runtime.state_commitment import COMMITMENT_EVENT, COMMITMENT_EVENT_VERSION
import test_public_resident_journal as fixtures


class SealedCommitments(TestCase):
    def setUp(self):
        self.f = fixtures.ResidentJournalTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.enterContext(patch.object(journal, "_segment_index", ()))
        self.enterContext(patch.object(segments, "_COLD_MIN_BYTES", 1))
        self.enterContext(patch.object(segments, "_PARALLEL_MIN_BYTES", 1))

    def layout(self, name, changed=None, escaped=False):
        rows = []
        for i, event in enumerate(self.f.events):
            prev = rows[-1]["event_digest"] if i else None
            row = dict(event, previous_event_digest=prev)
            if i in (3, 4, 8, 13, 18, 26, 31):
                payload = dict(proof_version=1, prefix_sequence=i,
                               prefix_event_digest=prev, genesis_event_digest=rows[0]["event_digest"],
                               scope_digest="1" * 64, state_digest="2" * 64)
                if i == 13 and changed:
                    payload.update(changed)
                row.update(event_type=COMMITMENT_EVENT, event_schema_version=COMMITMENT_EVENT_VERSION,
                           payload=payload)
            if i == 5:
                row["actor"] = COMMITMENT_EVENT  # coincidental match does not make this a proof
            del row["event_digest"]
            row["event_digest"] = jcs_sha256_hex(row)
            rows.append(row)
        source = self.f.root / (name + "-input")
        raw = b"".join((journal.canonical_json(e) + "\n").encode() for e in rows)
        if escaped:
            raw = raw.replace(b'"STATE_COMMITMENT"', b'"\\u0053TATE_COMMITMENT"')
        source.write_bytes(raw)
        root = self.f.root / name
        root.mkdir()
        segments.create_layout(root, source, 4096)
        self.assertGreater(len(segments.journal_files(root)), 5)
        return root, rows

    def test_only_active_segment_needs_full_serial_decode(self):
        for escaped in (False, True):
            root, rows = self.layout(str(escaped), escaped=escaped)
            with self.subTest(escaped=escaped), patch.object(journal, "_segment_index", ()), patch.object(
                    journal._ReplayEvents, "_decode_batch",
                    wraps=journal._ReplayEvents._decode_batch) as decode, patch.object(
                    journal, "verify_prefix", wraps=journal.verify_prefix) as check:
                store = self.f.load(root)
                self.assertEqual(store.events, rows)
                self.assertEqual([c.args[0]["sequence_number"] for c in check.call_args_list],
                                 [4, 5, 9, 14, 19, 27, 32])
                self.assertEqual(decode.call_count, 1)
                self.assertEqual(self.f.load(root).events, rows)

    def test_local_digest_cannot_establish_a_forged_prefix(self):
        cases = [dict(genesis_event_digest="0" * 64), dict(prefix_sequence=12),
                 dict(prefix_event_digest="0" * 64), dict(proof_version=2)]
        for i, damage in enumerate(cases):
            root, _ = self.layout("bad" + str(i), damage, escaped=i % 2 == 0)
            with self.subTest(damage=damage), self.assertRaisesRegex(journal.CorruptionError, "COMMITMENT"):
                self.f.load(root)
            self.assertEqual(journal._segment_index, ())

    def test_wrong_worker_digest_for_a_proof_is_not_published(self):
        import hashlib
        import json
        root, rows = self.layout("reply")
        request = journal._request
        forged = []

        def alter(*args, **kwargs):
            reply = request(*args, **kwargs)
            if reply and reply != b"-":
                start, prev, block = json.loads(reply[64:])
                if start <= 13 < start + len(block):
                    block[13 - start][1] = "a" * 64
                    body = json.dumps((start, prev, block)).encode()
                    forged.append(True)
                    # Keep the transport checksum valid to reach the independent proof check.
                    return reply[:32] + hashlib.sha256(reply[:32] + body).digest() + body
            return reply

        with patch.object(journal, "_request", alter):
            self.assertEqual(self.f.load(root).events, rows)
        self.assertEqual(forged, [True])
        self.assertEqual(self.f.load(root)._by_id[rows[13]["event_id"]], rows[13]["event_digest"])

    def test_missing_worker_rechecks_the_proof(self):
        root, _ = self.layout("serial", dict(genesis_event_digest="0" * 64))
        with patch.object(journal, "_request", return_value=None):
            with self.assertRaisesRegex(journal.CorruptionError, "COMMITMENT_JOURNAL_BINDING"):
                self.f.load(root)
        self.assertEqual(journal._segment_index, ())
