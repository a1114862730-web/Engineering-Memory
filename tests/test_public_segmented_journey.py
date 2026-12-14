"""Two offline restores and real MCP traffic. --records N writes N receipts per generation."""
import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import unittest

import test_public_workspace_backup as backup


RECORDS = 2
IDENTITY = ("receipt_id", "candidate_id", "canonical_revision")
CANONICAL = Path(backup.JOURNAL).parent
SNAPSHOT = CANONICAL / "replay-snapshot.json"


class PublicSegmentedJourney(unittest.TestCase):
    def setUp(self):
        # Share the offline backup fixture without inheriting its test cases.
        self.case = backup.PublicWorkspaceBackup()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def write_batch(self, client, url):
        records = []
        for _ in range(RECORDS):
            receipt = backup.observation(client)
            records.append((receipt, asyncio.run(client.write(url, receipt))))
        for receipt, item in records:
            self.case.recall(url, receipt, item, client=client)
            asyncio.run(client.confirm(url, receipt, item, "CANONICAL_COMMITTED"))
        return records

    def segments(self, client):
        root = client.root / "state" / CANONICAL
        self.assertTrue((root / "events.jsonl").is_dir())
        self.assertTrue((root / "journal-layout.json").is_file())
        # Keep installed-mode inspection independent of a checkout on sys.path.
        inspect = backup.python_command("""
from pathlib import Path
from runtime.segments import journal_files
import json
print(json.dumps([p.name for p in journal_files(Path(sys.argv[1]))]))
""")
        result = subprocess.run([*inspect, str(root)], cwd=client.root, env=client.env,
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        paths = [root / "events.jsonl" / name for name in json.loads(result.stdout)]
        self.assertGreater(len(paths), 1)
        self.assertCountEqual(paths, (root / "events.jsonl").iterdir())
        return paths

    def rebind(self, client):
        grant = client.root / "state" / backup.AUTHORITY
        self.assertFalse(grant.exists())
        client.check_status()
        client.token = self.case.source.token
        self.case.authorize(client)
        self.assertTrue(grant.is_file())

    def check_replays(self, client, url, records):
        before = backup.fingerprints(client.root / "state" / backup.JOURNAL)
        for receipt, original in records:
            self.case.recall(url, receipt, original, client=client)
            asyncio.run(client.confirm(url, receipt, original, "EXISTING_CANONICAL"))
            repeated = asyncio.run(backup.replay(url, client, receipt))
            self.assertEqual(repeated["canonical_effect"], "EXISTING_CANONICAL")
            for key in IDENTITY:
                self.assertEqual(repeated[key], original[key], key)
        self.assertEqual(backup.fingerprints(client.root / "state" / backup.JOURNAL), before)

    def check_snapshot(self, client, history):
        root = client.root / "state" / CANONICAL
        events = [json.loads(line) for line in history.splitlines()]
        proof = next(e for e in reversed(events) if e["event_type"] == "STATE_COMMITMENT")
        snapshot = json.loads((client.root / "state" / SNAPSHOT).read_bytes())
        self.assertEqual(snapshot["sequence"], proof["sequence_number"])
        checkpoints = [json.loads(p.read_bytes())
                       for p in (root / "checkpoints").glob("checkpoint-*.json")]
        matching = [cp for cp in checkpoints if cp["checkpoint_digest"] == snapshot["checkpoint_digest"]]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["last_event_digest"], proof["event_digest"])
        self.assertEqual(matching[0]["state_digest"], proof["payload"]["state_digest"])
        # A valid-looking file can still fall back to full replay. Check a new process.
        probe = backup.python_command("""
from contextlib import closing
from ingestion.projection_restore import measure_restore, open_canonical
from runtime.engine import JournalEngine
import json
with closing(JournalEngine(sys.argv[1])) as reader, measure_restore() as metrics:
    open_canonical(reader, read_only=True)
    m = metrics[-1]
    print(json.dumps([m["path"], m["replay_executed"], m.get("restore_source")]))
""")
        result = subprocess.run([*probe, str(root)], cwd=client.root, env=client.env,
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        tail = len(events) - snapshot["sequence"]
        self.assertEqual(json.loads(result.stdout),
                         ["RESTORE_PLUS_TAIL" if tail else "DIRECT_RESTORE", tail, "REPLAY_SNAPSHOT"])
        return snapshot["sequence"]

    def test_damaged_snapshot_and_interrupted_temp_on_new_write(self):
        case = self.case
        first = backup.observation(case.source)
        with case.source.gateway() as url:
            original = asyncio.run(case.source.write(url, first))
            case.recall(url, first, original, client=case.source)
        case.export()
        case.command(case.target, "backup", "restore", "--backup", case.archive,
                     "--to", case.moved, "--segment-bytes", "4096")
        case.state.rename(case.source.root / "detached")
        case.archive.rename(case.target.root / "detached-backup")
        self.rebind(case.target)
        snapshot = case.moved / SNAPSHOT
        temp = snapshot.with_name(snapshot.name + ".abcdefgh.tmp")
        temp.write_bytes(snapshot.read_bytes()[:32])
        snapshot.write_bytes(b"invalid disposable cache")
        journal = case.moved / backup.JOURNAL
        prefix = b"".join(p.read_bytes() for p in sorted(journal.iterdir()))
        case.target.check_status()
        second = backup.observation(case.target)
        with case.target.gateway() as url:
            self.check_replays(case.target, url, [(first, original)])
            current = asyncio.run(case.target.write(url, second))
        history = b"".join(p.read_bytes() for p in sorted(journal.iterdir()))
        self.assertTrue(history.startswith(prefix))
        self.check_snapshot(case.target, history)
        with case.target.gateway() as url:
            self.check_replays(case.target, url, [(first, original), (second, current)])
        destination = case.target.root / "new-backup"
        exported = case.command(case.target, "backup", "create", "--state-root", case.moved,
                                "--to", destination)
        self.assertEqual(exported["history"]["operations"], 2)
        self.assertFalse((destination / "state" / SNAPSHOT).exists())
        self.assertFalse((destination / "state" / CANONICAL / temp.name).exists())

    def test_two_generations_and_sealed_segment_integrity(self):
        case = self.case
        with case.source.gateway() as url:
            old = self.write_batch(case.source, url)
        original = backup.fingerprints(case.state)
        prefix = (case.state / backup.JOURNAL).read_bytes()
        first = case.export()
        self.assertEqual(first["history"]["operations"], RECORDS)
        detached = case.state.rename(case.source.root / "detached")
        self.assertEqual(backup.fingerprints(detached), original)
        archive_before = backup.fingerprints(case.archive)
        args = ("backup", "restore", "--backup", case.archive, "--to", case.moved,
                "--segment-bytes", "4096")
        preview = case.command(case.target, *args, "--dry-run")
        self.assertTrue(preview["dry_run"])
        self.assertFalse(case.moved.exists())
        self.assertFalse(case.moved.with_name("state.emh-partial").exists())
        case.command(case.target, *args)
        self.assertEqual(backup.fingerprints(case.archive), archive_before)
        case.archive.rename(case.target.root / "offline-export")
        canonical = case.moved / CANONICAL
        self.assertTrue((case.moved / SNAPSHOT).is_file())
        parts = self.segments(case.target)
        converted = b"".join(p.read_bytes() for p in parts)
        self.assertTrue(converted.startswith(prefix))
        proof = json.loads(converted[len(prefix):])
        self.assertEqual(proof["event_type"], "STATE_COMMITMENT")
        head = json.loads((canonical / "checkpoint_head.json").read_bytes())
        checkpoint = canonical / "checkpoints" / ("checkpoint-" + head["checkpoint_id"] + ".json")
        self.assertEqual(json.loads(checkpoint.read_bytes())["last_event_digest"],
                         proof["event_digest"])
        initial = self.check_snapshot(case.target, converted)
        self.assertEqual(initial, 2 * RECORDS + 2)
        self.rebind(case.target)
        with case.target.gateway() as url:
            self.check_replays(case.target, url, old)
            new = self.write_batch(case.target, url)
        records = old + new
        for key in IDENTITY:
            self.assertEqual(len({item[key] for _, item in records}), 2 * RECORDS)
        after = self.segments(case.target)
        self.assertGreater(len(after), len(parts))
        history = b"".join(p.read_bytes() for p in after)
        self.assertTrue(history.startswith(converted))
        added = [json.loads(line) for line in history[len(converted):].splitlines()]
        boundaries = [i for i, e in enumerate(added, 1) if e["event_type"] == "STATE_COMMITMENT"]
        self.assertEqual(boundaries, list(range(129, len(added) + 1, 129)))
        self.assertEqual(len(boundaries), RECORDS // 64)
        self.assertEqual(sum(e["event_type"] == "ENTITY_CREATED" for e in added), 2 * RECORDS)
        self.assertEqual(len(added), 2 * RECORDS + len(boundaries))
        advanced = self.check_snapshot(case.target, history)
        self.assertEqual(advanced, initial + 129 * len(boundaries))
        latest = json.loads((canonical / "checkpoint_head.json").read_bytes())
        self.assertEqual("journal:" + latest["checkpoint_digest"], new[-1][1]["canonical_revision"])
        if RECORDS % 64 == 0:
            self.assertEqual(json.loads((case.moved / SNAPSHOT).read_bytes())["checkpoint_digest"],
                             latest["checkpoint_digest"])
        with case.target.gateway() as url:
            self.check_replays(case.target, url, records)

        # The second generation must retain its layout without a conversion flag.
        last = case.workspace()
        archive = last.root / "export"
        restored = last.root / "state"
        second = case.command(case.target, "backup", "create", "--state-root", case.moved,
                              "--to", archive)
        self.assertEqual(second["history"]["operations"], len(records))
        self.assertEqual(second["history"]["ingestion_count"], len(records))
        self.assertFalse((archive / "state" / SNAPSHOT).exists())
        case.moved.rename(case.target.root / "detached")
        case.command(last, "backup", "restore", "--backup", archive, "--to", restored)
        archive.rename(last.root / "offline-export")
        self.assertTrue((restored / SNAPSHOT).is_file())
        final = self.segments(last)
        self.assertEqual(b"".join(p.read_bytes() for p in final), history)
        self.assertEqual(self.check_snapshot(last, history), advanced)
        self.rebind(last)
        with last.gateway() as url:
            self.check_replays(last, url, records)
        for path in (case.state, case.archive, case.moved, archive):
            self.assertFalse(path.exists())
        self.assertEqual(backup.fingerprints(detached), original)

        # Keep JSON valid and byte length unchanged. A rebuilt snapshot must
        # never hide an altered digest in the oldest sealed segment.
        data = final[0].read_bytes()
        digest = json.loads(data.splitlines()[0])["event_digest"].encode("ascii")
        changed = (b"0" if digest[:1] != b"0" else b"1") + digest[1:]
        final[0].write_bytes(data.replace(digest, changed, 1))
        self.assertEqual(final[0].stat().st_size, len(data))
        self.assertNotEqual(final[0].read_bytes(), data)
        refused = last.root / "corrupt-export"
        case.command(last, "backup", "create", "--state-root", restored, "--to", refused,
                     blocked=True)
        self.assertFalse(refused.exists())
        if __name__ == "__main__":
            print(json.dumps(dict(records_per_batch=RECORDS, operations=len(records),
                                  initial_snapshot=initial, latest_snapshot=advanced,
                                  automatic_proofs=len(boundaries),
                                  first_segments=len(parts), final_segments=len(final),
                                  journal_bytes=len(history), old_segment_corruption="BLOCKED")))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--installed", action="store_true")
    parser.add_argument("--records", type=int, default=RECORDS)
    options, args = parser.parse_known_args()
    if options.records < 2:
        parser.error("--records must be at least 2 per generation")
    RECORDS = options.records
    if options.installed:
        backup.journey.USE_INSTALLED = True
    unittest.main(argv=[sys.argv[0], *args])
