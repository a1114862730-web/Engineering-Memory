"""Interrupted restore, safe resumption and proof renewal in another new copy."""
import asyncio
import json
import os
from pathlib import Path
import sys
import unittest

import test_public_workspace_backup as backup


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.case = case = backup.PublicWorkspaceBackup()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.args = ("backup", "restore", "--backup", case.archive, "--to", case.moved)
        self.parts = ("--segment-bytes", "4096")
        self.stage = case.moved.with_name("state.emh-partial")

    @unittest.skipUnless(os.name == "nt", "Windows checkpoint change notifications")
    def test_publication_releases_only_the_staging_watcher(self):
        case = self.case
        hook = """
from runtime import checkpoint as cp
cp._cp_watcher_min_count = 1
rename = b._rename_new
def check(src, dst):
    # The source remains cached. Only the staged copy must be released.
    remaining = list(cp._cp_watcher_cache)
    assert len(remaining) == 1 and not any(".emh-partial" in path for path in remaining)
    rename(src, dst)
b._rename_new = check
"""
        case.inject(hook, code=0)
        case.inject(hook, restoring=True, code=0)
        self.assertTrue(case.moved.is_dir())

    def test_invalid_plan_creates_nothing(self):
        case = self.case
        case.export()
        for flags, expected in (
                (self.parts, "SEGMENTED_HISTORY_REQUIRED"),
                (("--segment-bytes", "4095"), "INVALID_SEGMENT_BYTES"),
                (("--segment-bytes", "1073741825"), "INVALID_SEGMENT_BYTES"),
                (("--refresh-snapshot",), "SEGMENTED_JOURNAL_REQUIRED")):
            result = case.command(case.target, *self.args, *flags, "--dry-run", blocked=True)
            self.assertEqual(result["reason_code"], expected)
            self.assertFalse(case.moved.exists() or self.stage.exists())

    def test_interrupted_layout_resume_and_refresh_preserve_history(self):
        case = self.case
        with case.source.gateway() as url:
            receipt = backup.observation(case.source)
            committed = asyncio.run(case.source.write(url, receipt))
        # A complete legacy JSON record is legal even without a final LF.
        journal = case.state / backup.JOURNAL
        original = journal.read_bytes().removesuffix(b"\n")
        journal.write_bytes(original)
        head = journal.parent / "journal_head.json"
        meta = json.loads(head.read_bytes())
        meta["byte_offset"] = len(original)
        head.write_text(json.dumps(meta), encoding="utf-8")
        old = case.export()
        before = backup.fingerprints(case.archive)
        case.inject("""
sys.argv.extend(["--segment-bytes", "4096"])
create = b.create_layout
def interrupt(*args):
    create(*args)
    os._exit(73)
b.create_layout = interrupt
""", restoring=True)
        self.assertFalse(case.moved.exists())
        partial = backup.fingerprints(self.stage / "state")
        self.assertIn("data/canonical-main/journal-layout.json", partial)
        for flags in ((), ("--segment-bytes", "8192")):
            refused = case.command(case.target, *self.args, *flags, "--resume", blocked=True)
            self.assertEqual(refused["reason_code"], "RESUME_PLAN_MISMATCH")
            self.assertEqual(backup.fingerprints(self.stage / "state"), partial)
        result = case.command(case.target, *self.args, *self.parts, "--resume")
        self.assertEqual(result["history"], old["history"])
        self.assertTrue(result["proof_appended"])
        parts = sorted((case.moved / backup.JOURNAL).iterdir())
        self.assertTrue(b"".join(p.read_bytes() for p in parts).startswith(original + b"\n{"))
        self.assertEqual(result["restored_history"]["event_count"], old["history"]["event_count"] + 1)
        saved = case.moved.parent / result["interrupted_conversion_retained"]
        self.assertEqual(backup.fingerprints(saved), partial)
        self.assertEqual(backup.fingerprints(case.archive), before)
        self.assertFalse(self.stage.exists())
        case.target.token = case.source.token
        case.authorize(case.target)
        second = backup.observation(case.target)
        with case.target.gateway() as url:
            newer = asyncio.run(case.target.write(url, second))
        last = case.workspace()
        second_backup = last.root / "archive"
        snap = Path(backup.JOURNAL).parent / "replay-snapshot.json"
        (case.moved / snap).write_bytes(b"bad disposable cache")
        archive = case.command(case.target, "backup", "create", "--state-root", case.moved,
                               "--to", second_backup)
        self.assertFalse((second_backup / "state" / snap).exists())
        args = ("backup", "restore", "--backup", second_backup, "--to", last.root / "state")
        refused = case.command(last, *args, *self.parts, blocked=True)
        self.assertEqual(refused["reason_code"], "ALREADY_SEGMENTED")
        refreshed = case.command(last, *args, "--refresh-snapshot")
        self.assertTrue(refreshed["proof_appended"])
        self.assertEqual(refreshed["restored_history"]["event_count"],
                         archive["history"]["event_count"] + 1)
        self.assertEqual(json.loads((last.root / "state" / snap).read_bytes())["sequence"],
                         refreshed["restored_history"]["event_count"])
        last.token = case.source.token
        case.authorize(last)
        with last.gateway() as url:
            for request, original in ((receipt, committed), (second, newer)):
                case.recall(url, request, original, client=last)
                asyncio.run(last.confirm(url, request, original, "EXISTING_CANONICAL"))


if __name__ == "__main__":
    if "--installed" in sys.argv:
        backup.journey.USE_INSTALLED = True
        sys.argv.remove("--installed")
    unittest.main()
