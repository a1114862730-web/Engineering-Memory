"""Cold, previously unseen input still has to prove every event and snapshot digest."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runtime import jcs, journal, state_commitment as proof
from runtime.segments import create_layout
from runtime.state import entity_digest_of, entity_digest_frame


def event(value):
    ev = dict(event_type="ENTITY_CREATED", payload=value, actor="demo",
              recorded_at="2026-01-01T00:00:00Z", event_schema_version="0.1",
              event_id="EVT-" + "0"*26, sequence_number=1, producer="INGESTOR",
              previous_event_digest=None)
    ev["event_digest"] = jcs.jcs_sha256_hex(ev)
    return ev


def snapshot_text(item):
    return '{"a":' + json.dumps(["MEMORY", item], ensure_ascii=True, separators=(",", ":")) + '}'


class ColdReadTests(unittest.TestCase):
    def read(self, raw, indexed=True):
        with tempfile.TemporaryDirectory() as dirname, patch.object(journal, "_segment_index", ()):
            root = Path(dirname)
            source = root / "input"
            source.write_bytes(raw)
            create_layout(root, source, 4096)
            store = journal.JournalStore(root)
            store.load(read_only=True, _indexed=indexed)
            return store.events

    def test_cold_journal_avoids_second_recursive_walk(self):
        ev = event({"z": [None, 0, False, {"nested": ["测试😀", jcs.SAFE_INT_MIN]}],
                    "a": jcs.SAFE_INT_MAX})
        raw = json.dumps(ev, ensure_ascii=False).encode("utf8")
        with patch.object(jcs, "_is_fast_jcs_safe", wraps=jcs._is_fast_jcs_safe) as walk:
            self.assertEqual(self.read(raw), [ev])
            self.assertEqual(walk.call_count, 0)
        with self.assertRaises(journal.CorruptionError):
            self.read(raw.replace(b"nested", b"edited"))

    def test_cold_snapshot_avoids_second_walk_and_rechecks_h1(self):
        item = {"z": ["测试😀", jcs.SAFE_INT_MIN, None], "a": jcs.SAFE_INT_MAX}
        h1 = entity_digest_of(item)
        item["entity_digest"] = h1.hex()
        raw = snapshot_text(item)
        with patch.object(jcs, "_is_fast_jcs_safe", wraps=jcs._is_fast_jcs_safe) as walk:
            row = proof._index_rows(raw, False)["a"]
            self.assertEqual(row.frame, entity_digest_frame("MEMORY", "a", h1))
            self.assertEqual(walk.call_count, 0)
        with self.assertRaisesRegex(ValueError, "ENTITY_DIGEST_INVALID"):
            proof._index_rows(raw.replace("null", "true"), False)

    def test_escaped_duplicate_keys_follow_each_format(self):
        ev = event({"a": 1})
        raw = json.dumps(ev).replace('"a": 1', r'"a": -0, "\u0061": 1').encode()
        self.assertEqual(self.read(raw), self.read(raw, False))
        shadow = raw.replace(b"-0,", b"0.3,")
        self.assertEqual(self.read(shadow), [ev])
        item = {"a": 1}
        item["entity_digest"] = entity_digest_of(item).hex()
        raw = snapshot_text(item).replace('"a":1', r'"a":0,"\u0061":1')
        with self.assertRaisesRegex(ValueError, "DUPLICATE_KEY"):
            proof._index_rows(raw, False)

    def test_utf16_key_order_and_utf8_decoding(self):
        item = {"v": [{"\ue000": True, "\U00010000": "x\t/😀"}, {"z": False, "a": -2}]}
        ev = event(item)
        for encoding in ("utf8", "utf-16-le", "utf-8-sig"):
            for escape in (True, False):
                data = json.dumps(ev, ensure_ascii=escape).encode(encoding)
                self.assertEqual(self.read(data), [ev])
        h1 = entity_digest_of(item)
        item["entity_digest"] = h1.hex()
        row = proof._index_rows(snapshot_text(item), False)["a"]
        self.assertEqual(row.frame, entity_digest_frame("MEMORY", "a", h1))

    def test_nonnative_numbers_cannot_pass_even_with_matching_hash(self):
        for num in (1.25, 2**53, -2**53, float("inf"), float("nan")):
            with self.subTest(number=num):
                item = {"a": [{"v": num}]}
                ev = event({})
                ev["payload"] = item
                del ev["event_digest"]
                for obj, field in ((ev, "event_digest"), (item, "entity_digest")):
                    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"))
                    obj[field] = hashlib.sha256(encoded.encode()).hexdigest()
                    if obj is ev:
                        with self.assertRaises(jcs.JcsNumberDomainError):
                            self.read(json.dumps(obj).encode())
                    else:
                        with self.assertRaises(jcs.JcsNumberDomainError):
                            proof._index_rows(snapshot_text(obj), False)


if __name__ == "__main__":
    unittest.main()
