"""Disposable multi-project backups. Do not use the host's discovery or credentials."""
import argparse
import asyncio
from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "console" / "emh.py").is_file():
    sys.path[:0] = [str(ROOT), str(ROOT / "console")]

import test_public_journey as journey
from console_runtime import project_creation, setup, workspace_backup as backup
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.projects import ProjectRegistryError, archived_directory
from test_public_receipt_reconciliation import client_for, build_mcp_application


class MultiBackup(unittest.TestCase):
    def setUp(self):
        client = journey.PublicJourney()
        self.addCleanup(client.doCleanups)
        client.setUp()
        self.enterContext(patch.dict(os.environ, client.env, clear=True))
        self.root = client.root
        self.src = self.root / "state"
        self.archive = self.root / "archive"
        self.dest = self.root / "recovered"
        self.old = self.root / "旧目录"
        self.new = self.root / "new 中文"
        self.old.mkdir()
        self.new.mkdir()
        self.args = dict(project_id="project:zeta", actor_id="OWNER", actor_role="OWNER",
                         credential=client.token, enable_standalone_local_writes=True)
        roots = backup._roots(self.src)
        setup.initialize_setup_state(roots, **self.args)
        project_creation.create_project(roots, project_id="project:alpha", actor_id="OWNER",
                                        title="设计", directory=str(self.old), apply=True)
        self.locator = "project:alpha=" + str(self.new)
        self.gateway = OrchestratorGateway(root_routes=roots)
        self.identity = self.gateway.actors.register("MEMBER")["credential"]
        self.gateway.bind_actor_project("MEMBER", "project:alpha")
        self.old.rename(self.root / "offline")
        self.parser = argparse.ArgumentParser()
        backup.register(self.parser.add_subparsers())

    def command(self, action, *options):
        args = ["backup", action]
        if action in ("plan", "create"):
            args.extend(["--state-root", str(self.src), "--to", str(self.archive)])
        else:
            args.extend(["--backup", str(self.archive)])
        if action == "restore":
            args.extend(["--to", str(self.dest)])
        with ExitStack() as stack:
            return backup._run(self.parser.parse_args([*args, *options]), stack)

    def test_one_replay_multiple_projects_original_identity_and_rebackup(self):
        self.gateway.unbind_actor_project("MEMBER", "project:alpha")
        plan = self.command("plan")
        self.assertEqual(plan["format"], backup.MULTI_FORMAT)
        self.assertEqual(plan["required_mappings"], ["project:alpha"])
        self.assertEqual(plan["history"]["project_id"], "project:zeta")
        self.assertEqual(plan["history"]["actor_count"], 2)
        self.assertNotIn(str(self.old), str(plan))
        self.assertFalse(self.archive.exists())
        original = self.command("create")
        self.assertEqual(original["manifest_sha256"], plan["manifest_sha256"])
        self.src.rename(self.root / "source-gone")
        pin = ["--require-manifest", original["manifest_sha256"]]
        self.command("verify", *pin)
        args = ["--map", self.locator, *pin]
        preview = self.command("restore", *args, "--dry-run")
        self.assertEqual(preview["mapped_projects"], ["project:alpha"])
        self.assertFalse(self.dest.exists())
        self.command("restore", *args)
        self.archive.rename(self.root / "backup-gone")
        self.assertFalse(self.old.exists())
        roots = backup._roots(self.dest)
        self.assertFalse((roots.config_root / setup.STANDALONE_WRITE_AUTHORITY_FILE).exists())
        setup.initialize_setup_state(roots, **self.args)
        gateway = OrchestratorGateway(root_routes=roots)
        self.assertFalse(gateway.actor_project_bindings.check("MEMBER", "project:alpha"))
        self.assertEqual(gateway.actors.authenticate(self.identity)["actor_id"], "MEMBER")
        resolved = gateway.project_discover(working_dir=str(self.new), transport_actor="OWNER")
        self.assertEqual(resolved["result"]["project_id"], "project:alpha")
        self.src = self.dest
        self.assertEqual(self.command("create")["history"], original["history"])

    def test_reject_ambiguous_missing_nested_or_untrusted_mappings_before_copy(self):
        self.command("create")
        child = self.new / "child"
        child.mkdir()
        for values in [[], [self.locator, self.locator], ["project:none=" + str(self.new)],
                       ["project:alpha=relative"], ["project:alpha=" + str(self.archive)],
                       ["project:alpha=" + str(self.root)], [self.locator, "project:zeta=" + str(child)]]:
            args = [part for value in values for part in ("--map", value)]
            with self.subTest(values=values), self.assertRaises(ProjectRegistryError):
                self.command("restore", *args)
            self.assertFalse(self.dest.exists())
            self.assertFalse(self.dest.with_name("recovered.emh-partial").exists())

    def test_wrong_manifest_pin_is_not_accepted_even_for_an_intact_archive(self):
        with self.assertRaisesRegex(backup.Blocked, "BACKUP_MANIFEST_PIN_MISMATCH"):
            self.command("create", "--require-manifest", "0" * 64)
        self.assertFalse(self.archive.exists())
        self.command("create")
        for action in ("verify", "restore"):
            with self.assertRaisesRegex(backup.Blocked, "BACKUP_MANIFEST_PIN_MISMATCH"):
                self.command(action, "--require-manifest", "0" * 64)
        self.assertFalse(self.dest.exists())

    def test_git_receipt_survives_lost_repository_without_recompiling_or_resubmitting(self):
        offline = self.root / "offline"
        offline.rename(self.old)
        for options in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.org",
                                   "commit", "--allow-empty", "-m", "Synthetic move"]):
            subprocess.run(["git", "-C", str(self.old), *options], check=True,
                           capture_output=True, timeout=30)
        request = {
            "producer_input_version": "EMH_RECEIPT_PRODUCER_INPUT_V1",
            "project_id": "project:alpha", "goal_id": "GOAL-MOVE",
            "task_id": "TASK-GIT-MOVE", "submission_key": "move-once",
            "executor": {"actor": "OWNER", "actor_role": "ORCHESTRATOR"},
            "receipt_type": "CONSTRUCTION", "git_evidence_mode": "CURRENT_PROJECT_STATE",
            "working_dir": str(self.old),
            "outcome": {"result": "PASS", "resulting_state": {"fixture": True}},
            "facts": [{"fact": "The disposable repository has an initial commit."}],
            "decisions": [], "friction": [], "verification": [], "evidence": [],
            "unresolved": [], "next_actions": [], "constraints": [],
        }

        async def submit(roots, **kwargs):
            app, _, _ = build_mcp_application(root_routes=roots, host="127.0.0.1", port=8790,
                                              delegation_mode="DELEGATED", standalone_local_writes=True)
            async with client_for(app, self.args["credential"]) as client:
                return await journey.call(client, journey.SUBMIT, receipt=request, **kwargs)

        first = asyncio.run(submit(backup._roots(self.src)))
        self.assertEqual(first.get("canonical_effect"), "CANONICAL_COMMITTED", first.get("reason_code"))
        self.old.rename(offline)
        original = self.command("create")
        self.assertEqual(original["history"]["operations"], 1)
        self.src.rename(self.root / "lost")
        self.command("restore", "--map", self.locator, "--segment-bytes", "4096")
        roots = backup._roots(self.dest)
        setup.initialize_setup_state(roots, **self.args)
        before = backup._inventory(self.dest)
        for flags in (dict(status_only=True), {}):
            replay = asyncio.run(submit(roots, **flags))
            if flags:
                self.assertEqual(replay["query_status"], "RESOLVED")
                replay = replay["result"]
            else:
                self.assertEqual(replay.get("canonical_effect"), "EXISTING_CANONICAL")
            self.assertEqual(replay.get("receipt_id"), first["receipt_id"], replay.get("reason_code"))
            self.assertEqual(replay.get("candidate_id"), first["candidate_id"])
        self.assertEqual(backup._inventory(self.dest), before)
        self.assertFalse(self.old.exists())
        shutil.copytree(offline / ".git", self.new / ".git")
        request.update(task_id="TASK-AFTER-MOVE", submission_key="after-move",
                       working_dir=str(self.new))
        current = asyncio.run(submit(roots))
        self.assertEqual(current.get("canonical_effect"), "CANONICAL_COMMITTED",
                         current.get("reason_code"))
        self.assertNotEqual(first["receipt_id"], current["receipt_id"])
        self.assertFalse(self.old.exists())

    def test_interrupted_registry_rewrite_is_not_a_published_workspace(self):
        self.command("create")
        apply_mapping = backup._apply_mapping

        def lost_response(*args):
            apply_mapping(*args)
            raise OSError("lost response before exclusive rename")

        with patch.object(backup, "_apply_mapping", lost_response), self.assertRaises(OSError):
            self.command("restore", "--map", self.locator)
        self.assertFalse(self.dest.exists())
        self.new.rename(self.root / "old-target")
        self.new.mkdir()
        with self.assertRaisesRegex(backup.Blocked, "RESUME_PLAN_MISMATCH"):
            self.command("restore", "--map", self.locator, "--resume")
        self.assertFalse(self.dest.exists())
        self.new.rmdir()
        (self.root / "old-target").rename(self.new)
        result = self.command("restore", "--map", self.locator, "--resume")
        self.assertIn("interrupted_conversion_retained", result)
        self.assertEqual(self.command("verify")["history"], result["history"])

    @unittest.skipUnless(os.name == "nt", "Windows checkpoint change notifications")
    def test_failed_validation_releases_staged_watchers_before_same_process_resume(self):
        from runtime import checkpoint as cp

        def watched(state):
            root = backup._roots(state).canonical_root
            key = os.path.normcase(str(root / cp.CHECKPOINT_DIR))
            return key in cp._cp_watcher_cache

        export = self.root / "archive.emh-partial/archive/state"
        restore = self.root / "recovered.emh-partial/state"
        for state in (self.src, self.archive / "state", export, restore):
            self.addCleanup(cp.release_checkpoint_watchers, backup._roots(state).canonical_root)
        self.enterContext(patch.object(cp, "_cp_watcher_min_count", 1))
        verify = backup._verify

        def interrupt(folder):
            verify(folder)
            self.assertTrue(watched(export))
            raise OSError("after staged verification")

        with patch.object(backup, "_verify", interrupt), self.assertRaises(OSError):
            self.command("create")
        self.assertTrue(watched(self.src))
        self.assertFalse(watched(export))
        plan = self.command("create", "--resume")
        remap = backup._apply_mapping

        def interrupt_mapping(*args):
            remap(*args)
            self.assertTrue(watched(restore))
            raise OSError("after staged remapping")

        with patch.object(backup, "_apply_mapping", interrupt_mapping), self.assertRaises(OSError):
            self.command("restore", "--map", self.locator)
        self.assertTrue(watched(self.archive / "state"))
        self.assertFalse(watched(restore))
        # Reading the interrupted workspace can repopulate the cache before resume.
        backup._snapshot(restore)
        self.assertTrue(watched(restore))
        result = self.command("restore", "--map", self.locator, "--resume")
        self.assertTrue((self.root / result["interrupted_conversion_retained"]).is_dir())
        self.assertEqual(result["history"], plan["history"])
        self.assertTrue(watched(self.archive / "state"))
        self.assertFalse(watched(restore))

    def test_directory_rename_failures_are_diagnostic_and_never_blindly_retried(self):
        rename = backup._rename_new

        def fail(action, step, code, *, moved=False, displaced=False, resume=False):
            args = (["create", "--state-root", self.src, "--to", self.archive]
                    if action == "create" else
                    ["restore", "--backup", self.archive, "--to", self.dest, "--map", self.locator])
            if resume:
                args.append("--resume")
            parsed = self.parser.parse_args(["backup", *map(str, args)])

            def injected(src, dst):
                if moved:
                    rename(src, dst)
                if displaced:
                    rename(src, self.root / "unexpected-location")
                exc = OSError("private diagnostic", str(src))
                exc.winerror = code
                raise exc

            output = StringIO()
            with patch.object(backup, "_rename_new", side_effect=injected) as move, redirect_stdout(output):
                self.assertEqual(backup.main(parsed), 2)
            move.assert_called_once()
            self.assertNotIn("private diagnostic", output.getvalue())
            self.assertNotIn(self.root.name, output.getvalue())
            report = json.loads(output.getvalue())
            self.assertEqual(report["reason_code"], "BACKUP_IO_ERROR")
            self.assertEqual(report["winerror"], code)
            self.assertEqual(report["step"], step)
            return report["next_step"]

        self.assertIn("--resume", fail("create", "publish", 5))
        self.assertFalse(self.archive.exists())
        plan = self.command("create", "--resume")
        self.assertIn("--resume", fail("restore", "publish", 32))
        self.assertFalse(self.dest.exists())
        self.assertIn("--resume", fail("restore", "retain_conversion", 33, resume=True))
        self.assertFalse(self.dest.exists())
        self.command("restore", "--map", self.locator, "--resume")
        self.assertEqual(self.command("verify")["history"], plan["history"])
        self.archive = self.root / "lost-reply"
        self.assertNotIn("--resume", fail("create", "publish", 5, moved=True))
        self.assertEqual(self.command("verify")["history"], plan["history"])
        with self.assertRaisesRegex(backup.Blocked, "TARGET_EXISTS"):
            self.command("create", "--resume")
        self.archive = self.root / "missing-stage"
        self.assertNotIn("--resume", fail("create", "publish", 32, displaced=True))
        self.assertFalse(self.archive.exists())
        self.assertTrue((self.root / "unexpected-location").is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows path length")
    def test_resume_keeps_deep_conversion_readable_and_refuses_name_collision(self):
        self.command("create")
        partial = self.root / "recovered.emh-partial/state"
        with patch.object(backup, "_apply_mapping", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.command("restore", "--map", self.locator)

        # A longer name can make the evidence unreadable even if rename succeeds.
        prefix = partial / "data"
        length = len(str(prefix).encode("utf-16-le")) // 2
        leaf = "📁" * 10 + "a" * (256 - length - 21)
        original = prefix / leaf
        original.write_bytes(b"preserve the interrupted conversion")
        before = {p.relative_to(partial): p.read_bytes() for p in partial.rglob("*") if p.is_file()}
        self.assertIn(original.relative_to(partial), before)
        collision = self.root / "c123456.emh-partial"
        collision.mkdir()
        (collision / "prior").write_bytes(b"prior")
        with patch.object(backup.secrets, "token_urlsafe", return_value="123456"), self.assertRaisesRegex(
                backup.Blocked, "TARGET_EXISTS"):
            self.command("restore", "--map", self.locator, "--resume")
        self.assertFalse(self.dest.exists())
        self.assertEqual((collision / "prior").read_bytes(), b"prior")
        self.assertEqual(original.read_bytes(), before[original.relative_to(partial)])
        result = self.command("restore", "--map", self.locator, "--resume")
        saved = self.root / result["interrupted_conversion_retained"]
        self.assertRegex(saved.name, r"^c[-_a-zA-Z0-9]{6}\.emh-partial$")
        self.assertEqual({p.relative_to(saved): p.read_bytes() for p in saved.rglob("*") if p.is_file()}, before)
        self.assertTrue(self.dest.exists())

    @unittest.skipUnless(os.name == "nt", "Windows path length")
    def test_interrupted_indexes_stay_readable_under_a_short_name(self):
        payload = self.root / "recovered.emh-partial/state"
        model = payload / "data/readmodel"
        model.mkdir(parents=True)
        (payload / "run").mkdir()
        leaf = "b" * (257 - len(str(model).encode("utf-16-le")) // 2)
        (model / leaf).write_bytes(b"interrupted index")
        with patch.object(backup.secrets, "token_urlsafe", return_value="abcdef"):
            self.assertTrue(backup._restart_indexes(payload, {"data": None}, target=self.dest))
        saved = self.root / "iabcdef.emh-partial/readmodel"
        self.assertEqual((saved / leaf).read_bytes(), b"interrupted index")

    def test_legacy_unmapped_setup_id_is_not_rewritten(self):
        self.src = self.root / "legacy"
        self.args.update(project_id="project:Original")
        setup.initialize_setup_state(backup._roots(self.src), **self.args)
        plan = self.command("plan")
        self.assertEqual(plan["format"], backup.FORMAT)
        self.command("create", "--require-manifest", plan["manifest_sha256"])
        self.src.rename(self.root / "departed")
        result = self.command("restore")
        self.assertEqual(result["history"]["project_id"], self.args["project_id"])
        setup.initialize_setup_state(backup._roots(self.dest), **self.args)

    def test_preexisting_destination_not_replaced(self):
        self.command("create")
        self.dest.mkdir()
        marker = self.dest / "my-work"
        marker.write_bytes(b"prior")
        with self.assertRaisesRegex(backup.Blocked, "TARGET_EXISTS"):
            self.command("restore", "--map", self.locator)
        self.assertEqual(marker.read_bytes(), b"prior")

    def test_historic_roots_are_inert_not_live_path_inputs(self):
        for value in (r"D:\offline\repo", "/old/project"):
            self.assertTrue(archived_directory(value))
        for value in ("bad", "/old/../moved", r"\\server\share\dir", "/"):
            self.assertFalse(archived_directory(value))


if __name__ == "__main__":
    unittest.main()
