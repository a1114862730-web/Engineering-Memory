"""Standalone recovery never converts project membership into Owner authority."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "console" / "emh.py").is_file():
    sys.path[:0] = [str(ROOT), str(ROOT / "console")]

import test_public_journey as journey
from console_runtime import project_creation, setup
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.paths import ResolvedEmhRoots


FIRST = "project:studio"
SECOND = "project:design"
OWNER = "ORIGINAL_OWNER"
MEMBER = "ANOTHER_MEMBER"


class RestoreOwnerTests(unittest.TestCase):
    def setUp(self):
        workspace = journey.PublicJourney()
        self.addCleanup(workspace.doCleanups)
        workspace.setUp()
        self.enterContext(patch.dict(os.environ, workspace.env, clear=True))
        root = workspace.root
        self.roots = ResolvedEmhRoots.resolve(
            state_root=root / "state", install_root=root / "install", resource_root=root / "resource")
        self.authority = self.roots.config_root / setup.STANDALONE_WRITE_AUTHORITY_FILE
        self.token = workspace.token
        self.init(activate=False)
        self.gateway = OrchestratorGateway(root_routes=self.roots)
        self.other = self.gateway.actors.register(MEMBER)["credential"]
        self.gateway.bind_actor_project(MEMBER, FIRST)

    def init(self, *, project=FIRST, actor=OWNER, credential=None, activate=True):
        return setup.initialize_setup_state(
            self.roots, project_id=project, actor_id=actor, actor_role="OWNER",
            credential=self.token if credential is None else credential,
            enable_standalone_local_writes=activate)

    def add_project(self):
        directory = self.roots.state_root.parent / "设计"
        directory.mkdir()
        project_creation.create_project(
            self.roots, project_id=SECOND, title="设计工作室",
            directory=str(directory), actor_id=OWNER, apply=True)
        self.gateway.bind_actor_project(MEMBER, SECOND)
        # Historical locators need not be mounted to verify identities.
        directory.rename(directory.with_name("detached"))

    def read_history(self):
        history = {}
        setup._observe_setup_write_state(self.roots, project_id=FIRST, history=history)
        return history

    def snapshot(self):
        root = self.roots.state_root
        return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def reject(self, code, **kwargs):
        before = self.snapshot()
        with self.assertRaises(setup.StateGenesisError) as caught:
            self.init(**kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.authority.exists())

    def test_genesis_owner_activated_without_undoing_revocation(self):
        self.add_project()
        self.gateway.unbind_actor_project(OWNER, SECOND)
        self.gateway.actors.set_enabled(MEMBER, False)
        before = self.snapshot()
        owner, genesis, rooms = setup._portable_project_identity(self.roots, self.read_history())
        self.assertEqual((owner, genesis), (OWNER, FIRST))
        self.assertEqual(set(rooms), {FIRST, SECOND})
        self.assertEqual(len(set(rooms.values())), 2)
        self.assertTrue(self.init()["authority_changed"])
        self.assertFalse(self.init()["changed"])
        self.assertFalse(self.gateway.actor_project_bindings.check(OWNER, SECOND))
        self.assertTrue(self.gateway.actor_project_bindings.check(MEMBER, SECOND))
        after = self.snapshot()
        authority = after.pop(self.authority.relative_to(self.roots.state_root))
        self.assertEqual(json.loads(authority)["provisioned_by_actor"], OWNER)
        self.assertEqual(before, after)

    def test_member_cannot_take_over_even_when_bound_to_all_projects(self):
        self.add_project()
        self.reject("PROJECT_IDENTITY_CONFLICT", activate=False)
        self.reject("ACTOR_IDENTITY_CONFLICT", actor=MEMBER, credential=self.other)
        self.reject("ACTOR_CREDENTIAL_CONFLICT", credential=self.other)
        self.reject("PROJECT_IDENTITY_CONFLICT", project=SECOND)
        self.gateway.unbind_actor_project(OWNER, FIRST)
        self.reject("OWNER_PROJECT_BINDING_INVALID")

    def test_single_project_multiple_actors_use_original_owner(self):
        self.reject("ACTOR_IDENTITY_CONFLICT", actor=MEMBER, credential=self.other)
        self.assertTrue(self.init()["authority_changed"])

    def test_uncommitted_tail_between_restore_and_rebind_blocks_writes(self):
        self.add_project()
        with (self.roots.canonical_root / "events.jsonl").open("ab") as stream:
            stream.write(b'{"partial":')
        self.reject("SETUP_WRITE_JOURNAL_TAIL")

    def test_current_room_must_match_creation_and_registry(self):
        self.add_project()
        state = self.read_history()
        rooms = state["current_rooms"]
        second = next(r for r in rooms.values() if r.get("project_id") == SECOND)
        for change in ({"status": "ARCHIVED"}, {"default_detail_search": False},
                       {"project_id": FIRST}, {"title": "其他项目"}):
            with self.subTest(change=change), patch.dict(second, change):
                with self.assertRaises(setup.StateGenesisError):
                    setup._portable_project_identity(self.roots, state)
        with patch.dict(rooms, {}, clear=True), self.assertRaises(setup.StateGenesisError):
            setup._portable_project_identity(self.roots, state)

    def test_ambiguous_credential_and_disabled_owner_do_not_grant_authority(self):
        registry = self.gateway.actors.path
        original = registry.read_bytes()
        actors = json.loads(original)
        for key in ("credential_salt", "credential_verifier"):
            actors["actors"][MEMBER][key] = actors["actors"][OWNER][key]
        registry.write_text(json.dumps(actors), encoding="utf-8")
        self.reject("ACTOR_CREDENTIAL_CONFLICT")
        registry.write_bytes(original)
        self.gateway.actors.set_enabled(OWNER, False)
        self.reject("UNSUPPORTED_PROJECT_OR_ACTOR")
