"""Offline standalone backup acceptance. Use --installed for the installed emh CLI."""
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import secrets
import subprocess
import sys
import unittest

import test_public_journey as journey


AUTHORITY = "config/standalone-write-authority.json"
JOURNAL = "data/canonical-main/events.jsonl"


def fingerprints(root):
    # Include empty directories as well as file contents in source drift checks.
    return {p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
            if p.is_file() else None for p in root.rglob("*")}


def observation(client):
    result = client.cli_run("--help")
    line = result.stdout.splitlines()[0].strip()
    term = "movecheck" + secrets.token_hex(6)
    fact = f"{term} ran emh --help, exit {result.returncode}, stdout: {line}"
    return {
        "producer_input_version": "EMH_RECEIPT_PRODUCER_INPUT_V1",
        "project_id": journey.PROJECT, "goal_id": "GOAL-MOVE", "task_id": "TASK-" + term.upper(),
        "executor": {"actor": journey.ACTOR, "actor_role": "READ_ONLY_REVIEWER"},
        "receipt_type": "VERIFICATION", "submission_key": term,
        "git_evidence_mode": "NOT_APPLICABLE",
        "outcome": {"result": "PASS", "resulting_state": {"cli_help_available": True}},
        "facts": [{"fact": fact}], "decisions": [], "friction": [],
        "verification": [{"command": "emh --help", "exit_code": result.returncode}],
        "evidence": [{"source": "emh --help stdout", "line": line}],
        "unresolved": [], "next_actions": [], "constraints": [],
        "extensions": {"observation": {
            "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "target": "emh --help", "target_revision": None,
        }},
    }


async def replay(url, client, receipt):
    async with journey.session(url, client.token) as connection:
        return await journey.call(connection, journey.SUBMIT, receipt=receipt)


def python_command(code):
    paths = [] if journey.USE_INSTALLED else [
        str(journey.SOURCE_CLI.parent), str(journey.SOURCE_CLI.parents[1])]
    return [sys.executable, "-B", "-c", f"import sys\nsys.path[:0] = {paths!r}\n" + code]


class ReceiptClaimTests(unittest.TestCase):
    def test_task_header_keeps_claim_without_exposing_credentials(self):
        result = subprocess.run(python_command(r"""
from console_runtime.gateway_contracts import sanitize_remote
header = "ENGINEERING_FACT_RECEIPT_V1\ngoal_id=GOAL-MOVE\ntask_id=TASK-"
suffix = "MOVECHECK123456789012\nreceipt_type=VERIFICATION\n"
claim = header + suffix
assert sanitize_remote(claim, "claim") == claim
for value in (claim + "Bearer example", claim + "api_key=example",
              claim + "sk-" + "x"*20, header + "SK-" + suffix,
              "unstructured TASK-" + suffix, "other\n" + claim):
    assert sanitize_remote(value, "claim") == "[REDACTED]"
assert sanitize_remote(claim, "token") == "[REDACTED]"
"""), capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)


class PublicWorkspaceBackup(unittest.TestCase):
    def workspace(self):
        case = journey.PublicJourney()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def setUp(self):
        self.source = self.workspace()
        self.target = self.workspace()
        self.state = self.source.root / "state"
        self.archive = self.target.root / "export"
        self.moved = self.target.root / "state"
        self.init = ("--project-id", journey.PROJECT, "--actor-id", journey.ACTOR,
                     "--actor-role", "OWNER", "--enable-standalone-local-writes",
                     "--credential-stdin")
        self.authorize(self.source)

    def authorize(self, client):
        result = client.cli_run("setup", "init", *client.roots, *self.init,
                                stdin=client.token + "\n")
        self.assertIs(json.loads(result.stdout)["standalone_local_writes_enabled"], True)

    def command(self, client, *args, blocked=False, credential=None):
        result = subprocess.run([*client.cli, *map(str, args)], cwd=client.root, env=client.env,
                                capture_output=True, text=True, encoding="utf-8", timeout=90,
                                input=credential + "\n" if credential else "")
        output = result.stdout + result.stderr
        if any(token and token in output for token in (self.source.token, client.token, credential)):
            self.fail("CLI exposed a disposable credential")
        self.assertEqual(result.returncode, 2 if blocked else 0, output)
        body = json.loads(result.stdout)
        self.assertEqual(body["status"], "BLOCKED" if blocked else "OK")
        return body

    def export(self, action="create", *, blocked=False, to=None):
        return self.command(self.source, "backup", action, "--state-root", self.state,
                            "--to", to or self.archive, blocked=blocked)

    def check(self, *, blocked=False):
        return self.command(self.target, "backup", "verify", "--backup", self.archive,
                            blocked=blocked)

    def restore(self, *, blocked=False):
        return self.command(self.target, "backup", "restore", "--backup", self.archive,
                            "--to", self.moved, blocked=blocked)

    def recall(self, url, receipt, committed, *, client=None):
        asyncio.run((client or self.target).recall(
            url, receipt["submission_key"], receipt["facts"][0]["fact"], committed["receipt_id"]))

    def test_long_task_claim_in_history_after_restart(self):
        receipt = observation(self.source)
        reason = "恢复归档需要独立证据校验，仅凭文件名无法确认内容完整。"
        receipt["decisions"] = [{"decision": "恢复前核对摘要", "reason": reason}]
        with self.source.gateway() as url:
            committed = asyncio.run(self.source.write(url, receipt))

        async def read_history(url):
            async with journey.session(url, self.source.token) as client:
                return await journey.call(client, "emh_inspect", kind="epistemic",
                                          project_id=journey.PROJECT, history_query="独立证据校验")

        with self.source.gateway() as url:
            self.recall(url, receipt, committed, client=self.source)
            history = asyncio.run(read_history(url))["result"]["decision_history"]
        note, = history["notes"]
        self.assertTrue(note["text_complete"])
        self.assertNotIn("INCOMPLETE_TEXT", history["gaps"])
        self.assertIn(receipt["task_id"], note["claim"])
        self.assertIn(reason, note["claim"])

    def test_offline_restore_without_original_path(self):
        receipt = observation(self.source)
        with self.source.gateway() as url:
            old = asyncio.run(self.source.write(url, receipt))
            self.recall(url, receipt, old, client=self.source)
            asyncio.run(self.source.confirm(url, receipt, old, "CANONICAL_COMMITTED"))
            self.export(blocked=True)
            self.assertFalse(self.archive.exists())

        original = fingerprints(self.state)
        plan = self.export("plan")
        self.assertFalse(self.archive.exists())
        self.assertEqual(fingerprints(self.state), original)
        backup = self.export()
        self.assertEqual(backup["manifest_sha256"], plan["manifest_sha256"])
        self.assertEqual(fingerprints(self.state), original)
        self.assertTrue((self.archive / "manifest.json").is_file())
        payload = self.archive / "state"
        self.assertFalse((payload / AUTHORITY).exists())
        self.assertFalse((payload / "run/discovery.json").exists())
        for path in self.archive.rglob("*"):
            if path.is_file() and self.source.token.encode() in path.read_bytes():
                self.fail("Archive contains a plaintext credential")

        # Simulate an absent old state path. Never operate on the user's original workspace.
        detached = self.state.rename(self.source.root / "detached")
        frozen = fingerprints(self.archive)
        checked = self.check()
        preview = self.command(self.target, "backup", "restore", "--backup", self.archive,
                               "--to", self.moved, "--dry-run")
        self.assertTrue(preview["dry_run"])
        self.assertFalse(self.moved.exists())
        result = self.restore()
        for report in (checked, preview, result):
            self.assertEqual(report["history"], plan["history"])
            self.assertEqual(report["manifest_sha256"], plan["manifest_sha256"])
        self.assertEqual(fingerprints(self.archive), frozen)
        self.archive.rename(self.target.root / "offline-export")
        self.assertFalse((self.moved / AUTHORITY).exists())
        self.assertFalse((self.moved / "run/discovery.json").exists())
        self.target.check_status()
        restored = fingerprints(self.moved)
        for key in (JOURNAL, "data/candidates/candidates.jsonl",
                    "data/candidates/producer-operations.sqlite3",
                    "data/candidates/producer-operations.initialized"):
            self.assertEqual(restored[key], original[key], key)

        # The new machine's random token must not replace the original owner's verifier.
        rejected = self.command(self.target, "setup", "init", *self.target.roots, *self.init,
                                blocked=True, credential=self.target.token)
        self.assertEqual(rejected["reason_code"], "ACTOR_CREDENTIAL_CONFLICT")
        self.assertFalse((self.moved / AUTHORITY).exists())
        self.target.token = self.source.token
        self.authorize(self.target)
        self.assertTrue((self.moved / AUTHORITY).is_file())
        self.assertNotEqual((self.moved / AUTHORITY).read_bytes(),
                            (detached / AUTHORITY).read_bytes())

        with self.target.gateway() as url:
            self.recall(url, receipt, old)
            asyncio.run(self.target.confirm(url, receipt, old, "EXISTING_CANONICAL"))
            repeated = asyncio.run(replay(url, self.target, receipt))
            self.assertEqual(repeated["canonical_effect"], "EXISTING_CANONICAL")
            for key in ("candidate_id", "receipt_id", "canonical_revision"):
                self.assertEqual(repeated[key], old[key], key)
            self.assertEqual(sha256((self.moved / JOURNAL).read_bytes()).hexdigest(),
                             original[JOURNAL])
            new_receipt = observation(self.target)
            new = asyncio.run(self.target.write(url, new_receipt))
            self.assertNotEqual(new["receipt_id"], old["receipt_id"])
            self.recall(url, new_receipt, new)
        with self.target.gateway() as url:
            self.recall(url, receipt, old)
            self.recall(url, new_receipt, new)
        self.assertFalse(self.state.exists())
        self.assertEqual(fingerprints(detached), original)

    def inject(self, hook, *, restoring=False, resume=False, code=73):
        client = self.target if restoring else self.source
        args = (["restore", "--backup", self.archive, "--to", self.moved] if restoring
                else ["create", "--state-root", self.state, "--to", self.archive])
        if resume:
            args.append("--resume")
        script = ("import os, emh\nfrom console_runtime import workspace_backup as b\n"
                  + hook + "\nsys.exit(emh.main(sys.argv[1:]))")
        result = subprocess.run([*python_command(script), "backup", *map(str, args)],
                                cwd=client.root, env=client.env, capture_output=True,
                                text=True, encoding="utf-8", timeout=90)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def test_resume_copy_manifest_and_rebuild(self):
        source = fingerprints(self.state)
        self.inject("""
copy = b.shutil.copyfileobj
def stop_in_journal(src, out, length):
    if str(src.name).endswith("events.jsonl"):
        out.write(src.read(17))
        out.flush()
        os._exit(73)
    copy(src, out, length)
b.shutil.copyfileobj = stop_in_journal
""")
        self.assertFalse(self.archive.exists())
        stage = self.archive.with_name("export.emh-partial")
        part = stage / "archive/state" / JOURNAL
        prefix = part.read_bytes()
        self.assertEqual(prefix, (self.state / JOURNAL).read_bytes()[:17])
        self.assertEqual(self.export(blocked=True)["reason_code"], "PARTIAL_EXISTS_USE_RESUME")
        args = ("backup", "create", "--state-root", self.state, "--to", self.archive, "--resume")
        plan = stage / "plan.json"
        expected = plan.read_bytes()
        plan.write_bytes(expected.replace(b'"create"', b'"other"'))
        self.assertEqual(self.command(self.source, *args, blocked=True)["reason_code"],
                         "RESUME_PLAN_MISMATCH")
        plan.write_bytes(expected)
        part.write_bytes(b"!" + prefix[1:])
        self.assertEqual(self.command(self.source, *args, blocked=True)["reason_code"],
                         "PARTIAL_COPY_MISMATCH")
        part.write_bytes(prefix)
        self.inject("""
write = b._metadata
def partial(path, data, **options):
    if path.name == "manifest.json":
        write(path, data[:33], **options)
        os._exit(73)
    write(path, data, **options)
b._metadata = partial
""", resume=True)
        self.assertFalse(self.archive.exists())
        self.assertEqual((stage / "archive/manifest.json").stat().st_size, 33)
        report = self.command(self.source, *args)
        self.assertEqual(report["reused_files"], report["files"])
        self.assertFalse(stage.exists())
        self.assertEqual(report["manifest_sha256"], self.check()["manifest_sha256"])
        self.assertEqual(source, fingerprints(self.state))

        self.inject("""
import subprocess
build = b.setup._ensure_derived
def stop_after_indexes(roots):
    build(roots)
    # While the first process owns the staging area, even an exact resume
    # must leave its in-progress indexes alone.
    child = subprocess.run([sys.executable, "-B", emh.__file__, *sys.argv[1:], "--resume"],
                           capture_output=True, text=True, timeout=30)
    if child.returncode != 2 or b.json.loads(child.stdout).get("reason_code") != "PARTIAL_COPY_BUSY":
        os._exit(74)
    os._exit(73)
b.setup._ensure_derived = stop_after_indexes
""", restoring=True)
        self.assertFalse(self.moved.exists())
        staged = self.moved.with_name("state.emh-partial") / "state"
        args = ("backup", "restore", "--backup", self.archive, "--to", self.moved, "--resume")
        self.assertEqual(self.command(self.target, *args, "--dry-run", blocked=True)["reason_code"],
                         "DRY_RUN_REQUIRES_NEW_TARGET")
        # A leftover local write grant must never be silently accepted.
        (staged / AUTHORITY).write_bytes(b"unexpected")
        self.assertEqual(self.command(self.target, *args, blocked=True)["reason_code"],
                         "LOCAL_STATE_IN_ARCHIVE")
        (staged / AUTHORITY).unlink()
        index = staged / "data/canonical-main/canonical_projection.sqlite3"
        self.assertTrue(index.is_file())
        index.write_bytes(b"interrupted index")
        result = self.command(self.target, *args)
        self.assertTrue(result["interrupted_indexes_retained"])
        self.assertEqual(result["reused_files"], report["files"])
        self.assertFalse((self.moved / AUTHORITY).exists())
        self.target.check_status()
        self.assertEqual(source, fingerprints(self.state))

    def test_disk_preflight_and_aliased_workspace(self):
        output = self.inject("""
from types import SimpleNamespace
b.shutil.disk_usage = lambda path: SimpleNamespace(free=0)
""", code=2)
        self.assertEqual(json.loads(output)["reason_code"], "INSUFFICIENT_FREE_SPACE")
        self.assertFalse(self.archive.exists())
        self.assertFalse(self.archive.with_name("export.emh-partial").exists())
        alias = self.source.root / "duplicate"
        alias.hardlink_to(self.state / JOURNAL)
        self.assertEqual(self.export(blocked=True)["reason_code"], "UNSAFE_WORKSPACE_PATH")
        self.assertFalse(self.archive.exists())

    def test_each_observation_reads_history_once_and_checks_every_evidence_object(self):
        data = b"independent evidence"
        digest = sha256(data).hexdigest()
        path = self.state / "data/canonical-main/ingestion"
        result = subprocess.run([*python_command(
            "from ingestion.evidence_store import EvidenceStore\n"
            "EvidenceStore(sys.argv[1]).store_bytes(bytes.fromhex(sys.argv[2]))"), str(path), data.hex()],
            cwd=self.source.root, env=self.source.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        with self.source.gateway() as url:
            asyncio.run(self.source.write(url, observation(self.source)))
        original = fingerprints(self.state)
        result = self.inject("""
from console_runtime.candidate_store import CandidateStore
from unittest.mock import patch
from contextlib import ExitStack
cmd = emh.main
def counted(args):
    with ExitStack() as stack:
        checks = []
        for cls, name in [(b.setup.JournalStore, 'load'), (b.setup.CheckpointStore, 'load'),
                          (CandidateStore, '_read_state')]:
            checks.append(stack.enter_context(patch.object(
                cls, name, autospec=True, side_effect=getattr(cls, name))))
        code = cmd(args)
        # One full source observation, then one independent archive verification.
        assert [m.call_count for m in checks] == [2, 2, 2], [m.call_count for m in checks]
        return code
emh.main = counted
""", code=0)
        history = json.loads(result)["history"]
        self.assertEqual(history["operations"], 1)
        self.assertNotIn("events", history)
        self.assertNotIn("candidates", history)
        self.assertEqual(original, fingerprints(self.state))
        self.check()
        raw = path / "evidence" / digest / "source.bin"
        raw.write_bytes(b"!" + data[1:])
        self.assertEqual(self.export("plan", to=self.target.root / "bad", blocked=True)["reason_code"],
                         "EVIDENCE_OBJECT_INVALID")
        self.assertFalse((self.target.root / "bad").exists())

    def test_uncommitted_tail_cannot_be_packaged(self):
        journal = self.state / JOURNAL
        with journal.open("ab") as file:
            file.write(b'{"partial":')
        original = fingerprints(self.state)
        self.assertEqual(self.export(blocked=True)["reason_code"], "SETUP_WRITE_JOURNAL_TAIL")
        self.assertEqual(fingerprints(self.state), original)
        self.assertFalse(self.archive.exists())

    def test_unmatched_receipts_and_envelopes_block_export(self):
        ingestion = self.state / "data/canonical-main/ingestion/ingestion"
        for name in ("receipts", "envelopes"):
            with self.subTest(directory=name):
                directory = ingestion / name
                directory.mkdir(parents=True, exist_ok=True)
                extra = directory / ("ING-" + "0" * 26 + ".json")
                extra.write_bytes(b"{}")
                before = fingerprints(self.state)
                try:
                    reason = self.export("plan", blocked=True)["reason_code"]
                    self.assertEqual(reason, "INGESTION_EVIDENCE_INCOMPLETE")
                    self.assertEqual(before, fingerprints(self.state))
                    self.assertFalse(self.archive.exists())
                finally:
                    extra.unlink()

    def test_rejected_attempt_audit_survives_without_a_committed_row(self):
        output = self.inject("""
from ingestion.envelope import build_envelope
from ingestion.pipeline import IngestionPipeline, STATUS_DUPLICATE_SOURCE
root = b.Path(sys.argv[sys.argv.index('--state-root') + 1])
pipeline = IngestionPipeline(root / 'data/canonical-main/ingestion')
for status in ('REJECTED', STATUS_DUPLICATE_SOURCE):
    env = build_envelope(b'isolated audit', 'file:///fixture.txt', 'TEST_RESULT',
                         'ROOM-' + '0'*26, 'INGESTOR', 'local-file-adapter-v1', '0.1.0', 'fixture.txt')
    pipeline._rejection(env, {}, status)
""", code=0)
        self.assertEqual(json.loads(output)["history"]["ingestion_count"], 0)
        self.check()
        self.restore()
        path = Path("data/canonical-main/ingestion/ingestion/receipts")
        receipts = fingerprints(self.state / path)
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts, fingerprints(self.moved / path))

    def test_lock_resource_exhaustion_is_not_misreported_as_an_active_writer(self):
        original = fingerprints(self.state)
        output = self.inject("""
import errno
def exhausted(fd):
    raise OSError(errno.EMFILE, "injected limit")
b.WriterLock._platform_lock = staticmethod(exhausted)
""", code=2)
        self.assertEqual(json.loads(output)["reason_code"], "WORKSPACE_LOCK_CAPACITY_EXCEEDED")
        self.assertEqual(fingerprints(self.state), original)
        self.assertFalse(self.archive.exists())
        self.assertFalse(self.archive.with_name("export.emh-partial").exists())

    def test_post_publish_error_reports_visible_target(self):
        output = self.inject("""
unlink = b.Path.unlink
def fail_cleanup(path, *args, **kwargs):
    if path.name == "plan.json":
        raise OSError("injected cleanup failure")
    return unlink(path, *args, **kwargs)
b.Path.unlink = fail_cleanup
""", code=2)
        self.assertEqual(json.loads(output)["reason_code"], "TARGET_PUBLISHED_CHECK_REQUIRED")
        self.check()
        self.assertEqual(self.export(blocked=True)["reason_code"], "TARGET_EXISTS")

    def test_other_workspace_archive_and_product_roots_protected(self):
        other = self.workspace()
        self.authorize(other)
        before = fingerprints(other.root)
        nested = other.root / "state" / "data" / "wrong"
        for action in ("plan", "create"):
            self.assertEqual(self.export(action, to=nested, blocked=True)["reason_code"],
                             "NESTED_WORKSPACE_OR_ARCHIVE")
        self.export()
        self.assertEqual(self.export(to=self.archive / "nested", blocked=True)["reason_code"],
                         "NESTED_WORKSPACE_OR_ARCHIVE")
        for name in ("install", "resource"):
            dest = self.target.root / "profile" / name
            for flags in (["--dry-run"], []):
                status = self.command(self.target, "backup", "restore", "--backup", self.archive,
                                      "--to", dest, *flags, blocked=True)
                self.assertEqual(status["reason_code"], "INVALID_RESTORE_LAYOUT")
                self.assertFalse(dest.exists())
        self.assertEqual(fingerprints(other.root), before)
        self.check()

    def test_overlap_and_existing_targets_are_preserved(self):
        before = fingerprints(self.state)
        self.export("plan", to=self.state / "nested", blocked=True)
        self.export(to=self.state / "nested", blocked=True)
        self.assertEqual(fingerprints(self.state), before)
        self.moved.mkdir()
        (self.moved / "keep.txt").write_bytes(b"do not overwrite")
        protected = fingerprints(self.moved)
        self.export(to=self.moved, blocked=True)
        self.assertEqual(fingerprints(self.moved), protected)
        self.export()
        self.restore(blocked=True)
        self.assertEqual(fingerprints(self.moved), protected)
        self.assertEqual(fingerprints(self.state), before)

    def test_backup_checks_owner_and_every_committed_receipt(self):
        from contextlib import closing, contextmanager
        import sqlite3

        with self.source.gateway() as url:
            first = asyncio.run(self.source.write(url, observation(self.source)))
            second = asyncio.run(self.source.write(url, observation(self.source)))
        original = fingerprints(self.state)
        target = fingerprints(self.target.root)
        history = self.export("plan")["history"]
        self.assertEqual(history["operations"], 2)
        self.assertEqual(history["ingestion_count"], 2)
        self.assertEqual(fingerprints(self.target.root), target)

        @contextmanager
        def rejected_change(path, reason):
            saved = path.read_bytes()
            try:
                yield
                self.assertEqual(self.export(blocked=True)["reason_code"], reason)
                self.assertEqual(fingerprints(self.target.root), target)
            finally:
                path.write_bytes(saved)
            self.assertEqual(fingerprints(self.state), original)

        # Exercise an older receipt even when the latest checkpoint is valid.
        receipts = self.state / "data/canonical-main/ingestion/ingestion/receipts"
        older = next(p for p in receipts.glob("*.json")
                     if json.loads(p.read_bytes())["checkpoint"]["canonical_revision"]
                     == first["canonical_revision"])
        incomplete = "INGESTION_EVIDENCE_INCOMPLETE"
        cases = (
            ("empty bindings", self.state / "config/actor-project-bindings.json",
             "OWNER_PROJECT_BINDING_INVALID", lambda d: d["bindings"].clear()),
            ("missing verifier", self.state / "config/actor-registry.json",
             "OWNER_VERIFIER_INVALID", lambda d: d["actors"][journey.ACTOR].pop("credential_verifier")),
            ("missing checkpoint", older, incomplete, lambda d: d.pop("checkpoint")),
            ("wrong checkpoint", older, incomplete,
             lambda d: d["checkpoint"].update(canonical_revision=second["canonical_revision"])),
            ("missing events", older, incomplete, lambda d: d["journal"].update(event_ids=[])),
            ("missing evidence", older, incomplete, lambda d: d.pop("evidence")),
            ("wrong evidence digest", older, incomplete,
             lambda d: d["evidence"].update(content_hash="a" * 64)),
            ("wrong evidence size", older, incomplete, lambda d: d["evidence"].update(bytes=0)),
            ("missing attachment", older, incomplete,
             lambda d: d.update(additional_ingestion_ids=["ING-" + "0" * 26])),
        )
        for name, path, reason, change in cases:
            with self.subTest(case=name), rejected_change(path, reason):
                record = json.loads(path.read_bytes())
                change(record)
                path.write_text(json.dumps(record), encoding="utf-8")

        ledger = self.state / "data/candidates/producer-operations.sqlite3"
        with rejected_change(ledger, "RECONCILE_SUBMISSIONS_FIRST"):
            with closing(sqlite3.connect(ledger)) as db:
                db.execute("UPDATE operations SET outcome = NULL")
                db.commit()

    def test_archive_membership_and_same_size_corruption(self):
        self.export()
        self.check()
        payload = self.archive / "state"
        extra = payload / "data/unlisted.bin"
        extra.write_bytes(b"unexpected")
        self.check(blocked=True)
        self.restore(blocked=True)
        self.assertFalse(self.moved.exists())
        extra.unlink()
        self.check()
        journal = payload / JOURNAL
        original = journal.read_bytes()
        journal.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        self.check(blocked=True)
        self.restore(blocked=True)
        self.assertFalse(self.moved.exists())


if __name__ == "__main__":
    if "--installed" in sys.argv:
        journey.USE_INSTALLED = True
        sys.argv.remove("--installed")
    unittest.main()
