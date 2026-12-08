"""Actor credential lifecycle and compatibility with existing V3 records."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "console"), str(ROOT)]
from console_runtime.actor_registry import ActorRegistry, ActorRegistryError


class PublicCredentialTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.registry = ActorRegistry(directory.name)

    def assert_code(self, code, operation, *args, **kwargs):
        with self.assertRaises(ActorRegistryError) as error:
            operation(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_registration_and_owner_provision_reserve_disabled_credentials(self):
        token = secrets.token_urlsafe(32)
        self.registry.provision_owner_credential("TEAM_ONE", token)
        self.registry.set_enabled("TEAM_ONE", False)
        before = self.registry.path.read_bytes()
        for operation in (self.registry.register, self.registry.provision_owner_credential):
            self.assert_code("ACTOR_CREDENTIAL_CONFLICT", operation, "TEAM_TWO",
                             credential=token)
        self.assertTrue(self.registry.path.read_bytes() == before)
        self.assert_code("ACTOR_DISABLED", self.registry.authenticate, token)
        self.registry.set_enabled("TEAM_ONE", True)
        self.assertEqual(self.registry.authenticate(token)["actor_id"], "TEAM_ONE")

        self.registry.set_enabled("CODEX", False)
        self.assert_code("ACTOR_CREDENTIAL_CONFLICT", self.registry.register,
                         "CODEX", credential=token)
        second = self.registry.register("TEAM_TWO")["credential"]
        with patch("console_runtime.actor_registry.secrets.token_urlsafe", return_value=token):
            self.assert_code("ACTOR_CREDENTIAL_CONFLICT", self.registry.rotate_credential,
                             "TEAM_TWO")
        self.assertEqual(self.registry.authenticate(second)["actor_id"], "TEAM_TWO")

    def test_concurrent_registration_assigns_one_actor(self):
        root = self.registry.root
        token = secrets.token_urlsafe(32)

        def register(actor_id):
            try:
                ActorRegistry(root).register(actor_id, credential=token)
                return "CREATED"
            except ActorRegistryError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(register, ["TEAM_ONE", "TEAM_TWO"]))
        self.assertCountEqual(outcomes, ["CREATED", "ACTOR_CREDENTIAL_CONFLICT"])

    def test_merged_v3_registries_require_rotation_to_resolve_ambiguity(self):
        # Two independent V3 workspaces can contribute colliding credentials.
        token = secrets.token_urlsafe(32)
        other = ActorRegistry(self.registry.root / "other")
        self.registry.register("TEAM_ONE", credential=token)
        other.register("TEAM_TWO", credential=token)
        original = json.loads(self.registry.path.read_text(encoding="utf-8"))
        original["actors"].update(json.loads(other.path.read_text(encoding="utf-8"))["actors"])
        self.registry.path.write_text(json.dumps(original), encoding="utf-8")
        self.assert_code("ACTOR_CREDENTIAL_INVALID", self.registry.authenticate, token)
        self.assert_code("ACTOR_CREDENTIAL_CONFLICT", self.registry.provision_owner_credential,
                         "TEAM_ONE", token)
        self.registry.set_enabled("TEAM_TWO", False)
        self.assert_code("ACTOR_CREDENTIAL_INVALID", self.registry.authenticate, token)
        replacement = self.registry.rotate_credential("TEAM_TWO")["credential"]
        self.assert_code("ACTOR_DISABLED", self.registry.authenticate, replacement)
        first = self.registry.rotate_credential("TEAM_ONE")["credential"]
        self.assert_code("ACTOR_CREDENTIAL_INVALID", self.registry.authenticate, token)
        self.assertEqual(self.registry.authenticate(first)["actor_id"], "TEAM_ONE")
        self.registry.set_enabled("TEAM_TWO", True)
        self.assertEqual(self.registry.authenticate(replacement)["actor_id"], "TEAM_TWO")


if __name__ == "__main__":
    unittest.main()
