"""Check an independently retained receipt revision without trusting the backup tip."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import test_public_workspace_backup as backup

if "--installed" in sys.argv:
    backup.journey.USE_INSTALLED = True
    sys.argv.remove("--installed")
if not backup.journey.USE_INSTALLED:
    source = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(source / "console"), str(source)]

from console_runtime import workspace_backup as module
from runtime.jcs import jcs_sha256_hex


FLAG = "--require-revision"


class RevisionBackup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = case = backup.PublicWorkspaceBackup()
        cls.addClassCleanup(case.doCleanups)
        case.setUp()
        cls.earlier = case.target.root / "earlier"
        cls.records = []
        for archive in (cls.earlier, case.archive):
            receipt = backup.observation(case.source)
            with case.source.gateway() as url:
                saved = asyncio.run(case.source.write(url, receipt))
                case.recall(url, receipt, saved, client=case.source)
                asyncio.run(case.source.confirm(url, receipt, saved, "CANONICAL_COMMITTED"))
            cls.records.append((receipt, saved))
            case.export(to=archive)
        cls.first, cls.last = [saved["canonical_revision"] for _, saved in cls.records]
        cls.original = backup.fingerprints(case.state)
        cls.detached = case.source.root / "detached"
        case.state.rename(cls.detached)
        cls.before = [backup.fingerprints(p) for p in (cls.earlier, case.archive)]

    def setUp(self):
        case = self.case
        self.target = backup.journey.PublicJourney()
        self.addCleanup(self.target.doCleanups)
        self.target.setUp()
        self.to = self.target.root / "state"
        self.stage = self.to.with_name("state.emh-partial")
        self.restore = ("backup", "restore", "--backup", case.archive, "--to", self.to)

    def tearDown(self):
        self.assertFalse(self.case.state.exists())
        self.assertEqual(backup.fingerprints(self.detached), self.original)
        self.assertEqual(self.before, [backup.fingerprints(p) for p in (self.earlier, self.case.archive)])

    def command(self, *args, blocked=False):
        return self.case.command(self.target, *args, blocked=blocked)

    def test_no_reference_and_ancestor_do_not_change_manifest(self):
        verify = ("backup", "verify", "--backup", self.case.archive)
        plain = self.command(*verify)
        self.assertEqual(plain.pop("revision_check"), "NO_REFERENCE")
        for rev in (self.first, self.last):
            report = self.command(*verify, FLAG, rev)
            self.assertEqual(report.pop("revision_check"), "INCLUDED")
            self.assertEqual(report, plain)
        preview = self.command(*self.restore, "--dry-run", FLAG, self.first)
        self.assertEqual(preview["revision_check"], "INCLUDED")
        self.assertFalse(self.to.exists() or self.stage.exists())

    def test_old_copy_absent_revision_blocks_before_copy(self):
        self.assertEqual(self.command("backup", "verify", "--backup", self.earlier)["status"], "OK")
        for action in (("verify",), ("restore", "--to", self.to, "--dry-run"),
                       ("restore", "--to", self.to)):
            report = self.command("backup", *action, "--backup", self.earlier, FLAG, self.last, blocked=True)
            self.assertEqual(report["reason_code"], "REQUIRED_REVISION_NOT_FOUND")
            self.assertEqual(report["revision_check"], "NOT_INCLUDED")
            self.assertFalse(self.to.exists() or self.stage.exists())

    def test_longer_branch_with_common_first_receipt_is_not_enough(self):
        self.command("backup", "restore", "--backup", self.earlier, "--to", self.to,
                     FLAG, self.first)
        self.target.token = self.case.source.token
        self.case.authorize(self.target)
        with self.target.gateway() as url:
            for _ in range(2):
                asyncio.run(self.target.write(url, backup.observation(self.target)))
        fork = self.target.root / "fork"
        self.command("backup", "create", "--state-root", self.to, "--to", fork)
        before = backup.fingerprints(fork)
        common = self.command("backup", "verify", "--backup", fork, FLAG, self.first)
        original = self.command("backup", "verify", "--backup", self.case.archive, FLAG, self.last)
        self.assertGreater(common["history"]["event_count"], original["history"]["event_count"])
        self.assertEqual(common["revision_check"], "INCLUDED")
        missing = self.command("backup", "verify", "--backup", fork, FLAG, self.last, blocked=True)
        self.assertEqual(missing["revision_check"], "NOT_INCLUDED")
        self.assertEqual(before, backup.fingerprints(fork))

    def test_invalid_or_duplicate_input_never_weakens_the_request(self):
        for args in [(FLAG, v) for v in ("", "not-a-version", self.first[8:], self.first + "\n",
                                        "journal:" + "A"*64, self.first[:-1])] + [
                (FLAG, self.first, FLAG, self.last)]:
            report = self.command(*self.restore, *args, blocked=True)
            self.assertEqual(report, {"status": "BLOCKED", "reason_code": "INVALID_REQUIRED_REVISION"})
            self.assertFalse(self.to.exists() or self.stage.exists())

    def test_corruption_takes_precedence_over_missing_reference(self):
        archive = self.target.root / "broken"
        shutil.copytree(self.earlier, archive)
        path = archive / "manifest.json"
        path.write_bytes(path.read_bytes() + b" ")
        before = backup.fingerprints(archive)
        report = self.command("backup", "verify", "--backup", archive, FLAG, self.last, blocked=True)
        self.assertEqual(report["reason_code"], "BACKUP_INTEGRITY_MISMATCH")
        self.assertNotIn("revision_check", report)
        self.assertEqual(backup.fingerprints(archive), before)

    def test_segmented_restore_and_next_backup_keep_both_receipts(self):
        converted = self.command(*self.restore, FLAG, self.first, "--segment-bytes", "4096")
        self.assertTrue(converted["proof_appended"])
        self.assertEqual(converted["revision_check"], "INCLUDED")
        current = converted["restored_history"]["canonical_revision"]
        self.assertNotIn(current, (self.first, self.last))
        self.target.token = self.case.source.token
        self.case.authorize(self.target)
        with self.target.gateway() as url:
            for request, saved in self.records:
                self.case.recall(url, request, saved, client=self.target)
                asyncio.run(self.target.confirm(url, request, saved, "EXISTING_CANONICAL"))
                replay = asyncio.run(backup.replay(url, self.target, request))
                self.assertEqual(replay["canonical_effect"], "EXISTING_CANONICAL")
                for key in ("canonical_revision", "receipt_id", "candidate_id"):
                    self.assertEqual(replay[key], saved[key])
        next_copy = self.target.root / "next"
        result = self.command("backup", "create", "--state-root", self.to, "--to", next_copy)
        self.assertEqual(result["history"]["canonical_revision"], current)
        for rev in (self.first, self.last):
            checked = self.command("backup", "verify", "--backup", next_copy, FLAG, rev)
            self.assertEqual(checked["revision_check"], "INCLUDED")

    def inject(self, hook, args, code):
        script = ("import os, emh\nfrom console_runtime import workspace_backup as b\n" +
                  hook + "\nsys.exit(emh.main(sys.argv[1:]))")
        result = subprocess.run([*backup.python_command(script), *map(str, args)],
                                cwd=self.target.root, env=self.target.env, capture_output=True,
                                text=True, encoding="utf-8", timeout=90)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def test_resume_cannot_drop_or_replace_required_revision(self):
        self.inject("b._copy = lambda *a, **k: os._exit(73)", (*self.restore, FLAG, self.last), 73)
        partial = backup.fingerprints(self.stage)
        self.assertIn("plan.json", partial)
        for flags in ((), (FLAG, self.first)):
            report = self.command(*self.restore, "--resume", *flags, blocked=True)
            self.assertEqual(report["reason_code"], "RESUME_PLAN_MISMATCH")
            self.assertFalse(self.to.exists())
            self.assertEqual(partial, backup.fingerprints(self.stage))
        result = self.command(*self.restore, "--resume", FLAG, self.last)
        self.assertEqual(result["revision_check"], "INCLUDED")
        self.assertEqual(result["history"]["canonical_revision"], self.last)
        self.assertNotIn("proof_appended", result)
        self.assertFalse(self.stage.exists())

    def test_one_observation_and_recheck_before_publication(self):
        body = self.inject("""
from unittest.mock import patch
from contextlib import ExitStack
with ExitStack() as stack:
    calls = [stack.enter_context(patch.object(obj, name, autospec=True, side_effect=getattr(obj, name)))
             for obj, name in ((b.setup.JournalStore, 'load'), (b.setup.CheckpointStore, 'load'))]
    code = emh.main(sys.argv[1:])
    assert [x.call_count for x in calls] == [1, 1]
    sys.exit(code)
""", ("backup", "verify", "--backup", self.case.archive, FLAG, self.first), 0)
        self.assertEqual(json.loads(body)["revision_check"], "INCLUDED")
        body = self.inject("""
original = b._require_revision
calls = 0
def observe(history, revision):
    global calls
    calls += 1
    if calls == 2:
        raise b.Blocked("CHECKPOINT_HISTORY_MISMATCH")
    return original(history, revision)
b._require_revision = observe
""", (*self.restore, FLAG, self.first), 2)
        self.assertEqual(json.loads(body)["reason_code"], "CHECKPOINT_HISTORY_MISMATCH")
        self.assertFalse(self.to.exists())


class CheckpointBinding(unittest.TestCase):
    def test_parent_must_bind_to_actual_prefix_despite_valid_self_hash(self):
        from runtime.checkpoint import CheckpointStore
        temp = self.enterContext(tempfile.TemporaryDirectory())
        index = CheckpointStore(temp)
        events = [{"event_id": "EVT-" + str(i).zfill(26), "event_digest": str(i)*64,
                   "sequence_number": i, "event_type": "ENTITY_CREATED"} for i in (1, 2)]

        def checkpoint(n, parent=None, **changes):
            event = events[n-1]
            record = dict(checkpoint_id="CHK-" + str(n).zfill(26),
                          previous_checkpoint_digest=parent, last_event_sequence=n, event_count=n,
                          last_event_id=event["event_id"], last_event_digest=event["event_digest"],
                          schema_version="0.1", event_schema_version="0.1", stream_id="canonical-main",
                          created_at="2026-01-01T00:00:00Z", state_digest="a"*64)
            record.update(changes)
            record["checkpoint_digest"] = jcs_sha256_hex(record)
            index.verify_record(record)
            index._all[record["checkpoint_digest"]] = record
            return record

        for change in ({"last_event_id": events[1]["event_id"]}, {"last_event_digest": "e"*64},
                       {"last_event_sequence": 0, "event_count": 0}):
            index._all = {}
            parent = checkpoint(1, **change)
            tip = checkpoint(2, parent["checkpoint_digest"])
            record = dict(checkpoint=tip, checkpoints=index, events=events)
            for ref in (parent, tip):
                with self.assertRaisesRegex(module.Blocked, "CHECKPOINT_HISTORY_MISMATCH"):
                    module._require_revision(record, "journal:" + ref["checkpoint_digest"])


if __name__ == "__main__":
    unittest.main()
