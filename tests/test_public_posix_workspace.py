"""Standalone write admission under native POSIX ownership and mode bits."""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "console"), str(ROOT)]
from console_runtime.paths import ResolvedEmhRoots
from console_runtime.setup import StateGenesisError, verify_standalone_write_authority


@unittest.skipUnless(os.name == "posix", "requires POSIX ownership and mode bits")
class PosixWorkspaceTests(unittest.TestCase):
    def setUp(self):
        # /tmp may be a symlink on macOS. Test its physical sticky directory,
        # independent of any private ancestor supplied by a runner's TMPDIR.
        fixture = tempfile.TemporaryDirectory(prefix="emh-posix-", dir=Path("/tmp").resolve())
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.home = self.root / "profile"
        self.home.mkdir(mode=0o700)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("EMH_")}
        self.env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / ".config"))
        self.routes = ResolvedEmhRoots.resolve(
            state_root=self.root / "state", install_root=self.root / "install",
            resource_root=self.root / "resource")

    def initialize(self, *extra):
        return subprocess.run(
            [sys.executable, "-E", "-B", str(ROOT / "console" / "emh.py"), "setup", "init",
             "--state-root", str(self.routes.state_root), "--install-root", str(self.routes.install_root),
             "--resource-root", str(self.routes.resource_root), "--project-id", "project:demo",
             "--actor-id", "LOCAL_OWNER", "--actor-role", "OWNER", "--credential-stdin",
             "--enable-standalone-local-writes", *extra],
            input=secrets.token_urlsafe(32) + "\n", env=self.env, text=True,
            cwd=self.root, capture_output=True, timeout=60)

    def test_private_parent_admits_new_workspace_and_existing_0755_children(self):
        result = self.initialize()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(json.loads(result.stdout)["standalone_local_writes_enabled"])
        with patch.dict(os.environ, self.env, clear=True):
            for name in ("state_root", "data_root", "config_root", "run_root"):
                getattr(self.routes, name).chmod(0o755)
            self.assertTrue(verify_standalone_write_authority(self.routes)["enabled"])
            self.root.chmod(0o755)
            try:
                with self.assertRaises(StateGenesisError) as denied:
                    verify_standalone_write_authority(self.routes)
                self.assertEqual(denied.exception.code, "STANDALONE_POSIX_PRIVATE_WORKSPACE_REQUIRED")
            finally:
                self.root.chmod(0o700)

    def test_missing_private_ancestor_refuses_before_creating_state(self):
        self.root.chmod(0o755)
        result = self.initialize()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["reason_code"],
                         "STANDALONE_POSIX_PRIVATE_WORKSPACE_REQUIRED")
        self.assertFalse(self.routes.state_root.exists())
        status = subprocess.run(
            [sys.executable, "-E", "-B", str(ROOT / "console" / "emh.py"), "setup", "status",
             "--state-root", str(self.routes.state_root), "--install-root", str(self.routes.install_root),
             "--resource-root", str(self.routes.resource_root)],
            env=self.env, cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(status.returncode, 0)
        self.assertEqual(json.loads(status.stdout)["state_class"], "ABSENT")

    def test_serve_with_write_flag_refuses_before_creating_run_files(self):
        self.root.chmod(0o755)
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            result = subprocess.run(
                [sys.executable, "-E", "-B", str(ROOT / "console" / "emh.py"), "mcp-serve",
                 "--state-root", str(self.routes.state_root),
                 "--install-root", str(self.routes.install_root),
                 "--resource-root", str(self.routes.resource_root),
                 "--standalone-local-writes", "--port", str(reserved.getsockname()[1])],
                env=self.env, cwd=self.root, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["reason_code"],
                         "STANDALONE_POSIX_PRIVATE_WORKSPACE_REQUIRED")
        self.assertFalse(self.routes.state_root.exists())

    def test_custom_run_root_is_checked_independently(self):
        self.root.chmod(0o755)
        self.routes.state_root.mkdir(mode=0o700)
        run = self.root / "other-run"
        result = self.initialize("--run-root", str(run))
        self.assertEqual(result.returncode, 2)
        error = json.loads(result.stdout)
        self.assertEqual(error["reason_code"], "STANDALONE_POSIX_PRIVATE_WORKSPACE_REQUIRED")
        self.assertEqual(error["evidence"]["root"], "run_root")
        self.assertEqual(list(self.routes.state_root.iterdir()), [])
        self.assertFalse(run.exists())


if __name__ == "__main__":
    unittest.main()
