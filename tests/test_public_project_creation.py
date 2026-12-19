"""Provision only in an isolated workspace. Never use implicit live routes."""
import json
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "console" / "emh.py").is_file():
    sys.path[:0] = [str(ROOT), str(ROOT / "console")]

from console_runtime import project_creation, setup
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.paths import ResolvedEmhRoots

FIRST = "project:alpha"
SECOND = "project:design"
ACTOR = "LOCAL_OWNER"


class ProjectCreation(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("install", "resources", "design"):
            (self.base / name).mkdir()
        self.roots = ResolvedEmhRoots.resolve(
            state_root=self.base / "state", install_root=self.base / "install",
            resource_root=self.base / "resources")
        setup.initialize_setup_state(
            self.roots, project_id=FIRST, actor_id=ACTOR, actor_role="OWNER",
            credential=secrets.token_urlsafe(32))
        self.gateway = OrchestratorGateway(root_routes=self.roots)
        self.args = dict(project_id=SECOND, title="视觉工作室",
                         directory=str(self.base / "design"), actor_id=ACTOR)

    def create(self, apply=True, **changes):
        return project_creation.create_project(
            self.roots, **{**self.args, **changes}, apply=apply)

    def snapshot(self):
        return {f: f.read_bytes() for f in self.base.rglob("*") if f.is_file()}

    def test_preview_commit_discover_and_noop(self):
        original = self.snapshot()
        self.assertEqual(self.create(False)["status"], "READY")
        self.assertEqual(original, self.snapshot())
        created = self.create()
        self.assertEqual(created["status"], "CREATED")
        self.assertTrue(created["bound"])
        self.assertEqual(self.gateway.list_project_actors(FIRST)[0]["actor_id"], ACTOR)
        self.assertEqual([b["actor_id"] for b in self.gateway.list_project_actors(SECOND)], [ACTOR])
        for key in ({"query": self.args["title"]}, {"working_dir": self.args["directory"]},
                    {"project_id": SECOND}):
            response = self.gateway.project_discover(**key, transport_actor=ACTOR)
            self.assertEqual(response["status"], "OK", response)
            result = response["result"]
            self.assertEqual(result["project_id"], SECOND)
            self.assertTrue(result["verified"])
            self.assertEqual(result["membership"], "BOUND")
        for project in (FIRST, SECOND):
            obs = setup.observe_setup_write_state(self.roots, project_id=project)
            self.assertEqual(obs["candidate_count"], 0)
        with self.assertRaises(setup.StateGenesisError):
            setup.observe_setup_write_state(self.roots, project_id=FIRST, require_genesis=True)
        history = setup._load_canonical_identity(self.roots)
        self.assertEqual(len(history["rooms"]), 2)
        self.assertEqual(history["rooms"][-1]["room_id"], created["room_id"])
        self.assertNotIn(str(self.base), json.dumps(history["rooms"], ensure_ascii=False))
        committed = self.snapshot()
        self.assertEqual(self.create()["status"], "EXISTS")
        self.assertEqual(committed, self.snapshot())

    def test_no_implicit_actor_or_reactivation(self):
        self.gateway.actors.register("OTHER_USER")
        self.gateway.actors.set_enabled("OTHER_USER", False)
        before = self.snapshot()
        for actor_id in ("MISSING_OWNER", "OTHER_USER"):
            with self.assertRaisesRegex(ValueError, "PROJECT_ENABLED_ACTOR_REQUIRED"):
                self.create(actor_id=actor_id)
        self.assertEqual(before, self.snapshot())
        self.create()
        self.assertTrue(self.gateway.unbind_actor_project(ACTOR, SECOND)["removed"])
        revoked = self.snapshot()
        with self.assertRaisesRegex(ValueError, "PROJECT_EXPLICIT_BIND_REQUIRED"):
            self.create()
        self.assertEqual(revoked, self.snapshot())

    def test_guard_journal_tail(self):
        path = self.roots.canonical_root / "events.jsonl"
        with path.open("ab") as stream:
            stream.write(b'{"incomplete":')
        before = self.snapshot()
        with self.assertRaises(Exception):
            self.create()
        self.assertEqual(before, self.snapshot())

    def test_unknown_binding_failure_requires_explicit_membership(self):
        with patch.object(project_creation.ActorProjectBindings, "_write_locked",
                          side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(ValueError, "RECONCILE_REQUIRED"):
                self.create()
        with self.assertRaisesRegex(ValueError, "PROJECT_EXPLICIT_BIND_REQUIRED"):
            self.create()
        self.assertFalse(self.gateway.actor_project_bindings.check(ACTOR, SECOND))
        self.assertEqual(len(setup._load_canonical_identity(self.roots)["rooms"]), 2)

    def test_resume_checked_room_after_interrupted_registration(self):
        with patch.object(project_creation.ProjectRegistry, "register_locked",
                          side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(ValueError, "RECONCILE_REQUIRED"):
                self.create()
        self.assertFalse(self.gateway.actor_project_bindings.check(ACTOR, SECOND))
        with self.assertRaises(ValueError):
            self.create(directory=str(self.base / "install"))
        self.assertEqual(self.create(False)["status"], "RESUME_REGISTRATION")
        self.assertEqual(self.create()["status"], "CREATED")
        self.assertEqual(len(setup._load_canonical_identity(self.roots)["rooms"]), 2)

    def test_unrelated_directory_and_rejected_alias_cannot_publish(self):
        before = self.snapshot()
        for args in (dict(directory=str(self.roots.data_root)),
                     dict(directory=str(self.base / "missing")),
                     dict(project_id=FIRST), dict(actor_id="invalid/id")):
            with self.assertRaises(ValueError):
                self.create(**args)
        self.assertEqual(before, self.snapshot())


class LocalOwnerCLI(unittest.TestCase):
    def test_real_workspace_applies_only_on_explicit_ack(self):
        import subprocess
        import test_public_journey as journey

        workspace = journey.PublicJourney()
        self.addCleanup(workspace.doCleanups)
        workspace.setUp()
        directory = workspace.root / "design"
        directory.mkdir()
        workspace.cli_run("setup", "init", *workspace.roots, "--project-id", FIRST,
                          "--actor-id", ACTOR, "--actor-role", "OWNER",
                          "--enable-standalone-local-writes", "--credential-stdin",
                          stdin=workspace.token + "\n")
        create = ["project", "create", *workspace.roots, "--project-id", SECOND,
                  "--title", "视觉工作室", "--directory", str(directory), "--actor-id", ACTOR]
        def rejected(args, reason):
            result = subprocess.run([*workspace.cli, *args], cwd=workspace.root, env=workspace.env,
                                    capture_output=True, encoding="utf-8", timeout=90)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(json.loads(result.stdout)["reason_code"], reason)
        rejected([*create, "--apply"], "PROJECT_BACKUP_LIMIT_ACK_REQUIRED")
        rejected([*create[:-1], "UNRELATED", "--ack-backup-limit", "--apply"],
                 "STANDALONE_OWNER_ACTOR_REQUIRED")
        preview = json.loads(workspace.cli_run(*create).stdout)
        self.assertEqual(preview["status"], "READY")
        self.assertEqual(preview["backup_limit"], "SINGLE_OWNER_PROJECT_REQUIRED")
        commit = json.loads(workspace.cli_run(*create, "--apply", "--ack-backup-limit").stdout)
        self.assertEqual(commit["status"], "CREATED")
        repeat = json.loads(workspace.cli_run(*create, "--apply", "--ack-backup-limit").stdout)
        self.assertEqual(repeat["status"], "EXISTS")
        self.assertEqual(repeat["room_id"], commit["room_id"])
        workspace.check_status()
