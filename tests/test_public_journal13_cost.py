"""Cold segmented reads must prove JCS identity of every physical record."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runtime import jcs, journal, state_commitment
from runtime.segments import create_layout
from test_public_cold_cost import event


class JournalColdDigestTests(unittest.TestCase):
    def read(self, raw):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = root / "source"
        source.write_bytes(raw)
        create_layout(root, source, 4096)
        with patch.object(journal, "_segment_index", ()):
            store = journal.JournalStore(root)
            store.load(read_only=True, _indexed=True)
            return store.events

    def test_ascii_does_not_repeat_object_walks_but_still_reencodes(self):
        ev = event({"z": ["\t\n\"\\/", False, None, {"ok": jcs.SAFE_INT_MIN}],
                    "a": jcs.SAFE_INT_MAX})
        line = json.dumps(ev).replace('"ok": ', '"ok": -0, "ok": ').encode()
        with patch.object(state_commitment, "_ascii_keys",
                          wraps=state_commitment._ascii_keys) as inspect:
            self.assertEqual(self.read(line + b"\r\n"), [ev])
            self.assertEqual(inspect.call_count, 0)
        with self.assertRaises(journal.CorruptionError):
            self.read(line.replace(b"false", b"true"))

    def test_mixed_lines_choose_digest_per_record(self):
        items, lines = [], []
        for value, escape in (("ok", False), ("中文😀", False), ("é", True),
                              ("\x7f", False), ("final", False)):
            ev = event({"s": value})
            del ev["event_digest"]
            ev.update(sequence_number=len(items) + 1, event_id="EVT-" + str(len(items)).zfill(26),
                      previous_event_digest=items[-1]["event_digest"] if items else None)
            ev["event_digest"] = jcs.jcs_sha256_hex(ev)
            items.append(ev)
            lines.append(json.dumps(ev, ensure_ascii=escape).encode())
        with patch.object(journal, "_decoded_hash", wraps=journal._decoded_hash) as generic:
            self.assertEqual(self.read(b"\n".join(lines)), items)
            self.assertEqual(generic.call_count, 3)

    def test_escaped_digest_of_raw_delete_character_is_not_jcs(self):
        ev = event({"s": "\x7f"})
        del ev["event_digest"]
        wrong = json.dumps(ev, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        ev["event_digest"] = hashlib.sha256(wrong.encode()).hexdigest()
        with self.assertRaises(journal.CorruptionError):
            self.read(jcs.canonical_json(ev).encode())

    def test_ascii_encoder_matches_jcs_and_checks_integer_domain(self):
        text = "".join(map(chr, range(127)))
        payload = {text: [text[::-1], None, False, True, 0, jcs.SAFE_INT_MAX]}
        self.assertEqual(journal._ascii_hash(payload), jcs.jcs_sha256(payload))
        for value in (1.5, 2**53, -(2**53)):
            ev = event({})
            del ev["event_digest"]
            ev["payload"] = {"value": value}
            wrong = json.dumps(ev, sort_keys=True, separators=(",", ":"))
            ev["event_digest"] = hashlib.sha256(wrong.encode()).hexdigest()
            with self.subTest(value=value), self.assertRaises(jcs.JcsNumberDomainError):
                self.read(json.dumps(ev).encode())

    def test_decoder_does_not_ignore_extra_tokens_on_a_line(self):
        ev = event({"s": "ok"})
        line = jcs.canonical_json(ev).encode()
        for suffix in (b"{} \n", b"!\n", b"\0", b"\rnull\n"):
            with self.subTest(suffix=suffix), self.assertRaises(journal.CorruptionError):
                self.read(line + suffix)
        self.assertEqual(self.read(line + b" \t\r\n"), [ev])


if __name__ == "__main__":
    unittest.main()
