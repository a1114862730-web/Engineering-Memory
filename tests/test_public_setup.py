"""Public CLI regression for the discovery record left by a standalone Gateway."""
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


CLI = Path(__file__).resolve().parents[1] / "console" / "emh.py"
with patch.object(sys, "path", [str(CLI.parent), str(CLI.parents[1]), *sys.path]):
    from console_runtime import setup


class PublicSetupTests(unittest.TestCase):
    def setUp(self):
        # Standalone write authority on Windows requires private ancestry.
        if os.name == "nt":
            self.root = Path.home() / ("emh-setup-test-" + secrets.token_hex(16))
            self.root.mkdir()
        else:
            self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.run_root = self.root / "state" / "run"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("EMH_")}
        for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME"):
            self.env[key] = str(self.root)
        self.command = [sys.executable, "-E", "-B", str(CLI)]
        self.routes = []
        for name in ("state", "install", "resource"):
            path = self.root / name
            path.mkdir()
            self.routes.extend(["--" + name + "-root", str(path)])

    def setup_command(self, action, *args, credential=None, expected_exit=0):
        result = subprocess.run(
            [*self.command, "setup", action, *self.routes, *args],
            input=None if credential is None else credential + "\n",
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, expected_exit, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def assert_gateway_cycle(self, port):
        process = subprocess.Popen(
            [*self.command, "mcp-serve", *self.routes, "--port", str(port),
             "--standalone-local-writes"],
            cwd=self.root, env=self.env,
        )
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                self.assertIsNone(process.poll(), "Gateway exited before accepting connections")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("Gateway startup timed out")
            record = json.loads((self.run_root / "discovery.json").read_text(encoding="utf-8"))
            self.assertEqual(record["gateway"], f"http://127.0.0.1:{port}/mcp")
            self.assertEqual(self.setup_command("status")["state_class"], "RECOGNIZED_COMPLETE_EMH")
        finally:
            if process.poll() is None:
                (self.run_root / "gateway-stop.request").write_text("{}", encoding="utf-8")
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
                    raise
        self.assertEqual(process.returncode, 0)
        self.assertEqual(self.setup_command("status")["state_class"], "RECOGNIZED_COMPLETE_EMH")

    def test_status_after_standalone_gateway_restart_preserves_identity(self):
        credential = secrets.token_urlsafe(24)
        args = ["--actor-id", "LOCAL_OWNER", "--actor-role", "OWNER",
                "--enable-standalone-local-writes", "--credential-stdin", "--project-id"]
        initial = self.setup_command("init", *args, "project:demo", credential=credential)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        for _ in range(2):
            self.assert_gateway_cycle(port)
        repeat = self.setup_command("init", *args, "project:demo", credential=credential)
        self.assertFalse(repeat["changed"])
        self.assertEqual(repeat["canonical_revision"], initial["canonical_revision"])
        conflict = self.setup_command("init", *args, "project:other", credential=credential,
                                      expected_exit=2)
        self.assertEqual(conflict["reason_code"], "PROJECT_IDENTITY_CONFLICT")
        conflict = self.setup_command("init", *args, "project:demo",
                                      credential=secrets.token_urlsafe(24), expected_exit=2)
        self.assertEqual(conflict["reason_code"], "ACTOR_CREDENTIAL_CONFLICT")

        locator = self.run_root / "discovery.json"
        record = json.loads(locator.read_text(encoding="utf-8"))
        for change in ({"gateway": "http://example.invalid:8000/mcp"},
                       {"cli_entry": "emh.py"}, {"old_field": True}):
            with self.subTest(field=next(iter(change))):
                locator.write_text(json.dumps({**record, **change}), encoding="utf-8")
                status = self.setup_command("status", expected_exit=2)
                self.assertEqual(status["reason_codes"], ["UNKNOWN_STATE_CONTENT"])
                self.assertEqual(status["evidence"], [{"entries": ["discovery.json"]}])

    def test_large_lock_history_keeps_setup_identity_and_checks_every_subtree(self):
        credential = secrets.token_urlsafe(32)
        args = ("--actor-id", "LOCAL_OWNER", "--actor-role", "OWNER",
                "--enable-standalone-local-writes", "--credential-stdin",
                "--project-id", "project:demo")
        initial = self.setup_command("init", *args, credential=credential)
        # Stopped producers leave one directory + writer.lock per operation.
        # No receipt, candidate or journal record is fabricated by this fixture.
        locks = self.root / "state/data/candidates/producer-operation-locks"
        locks.mkdir(parents=True, exist_ok=True)
        for i in range(2050):
            operation = locks / f"{i:064x}"
            operation.mkdir()
            (operation / "writer.lock").touch()
        self.assertEqual(self.setup_command("status")["state_class"], "RECOGNIZED_COMPLETE_EMH")
        repeat = self.setup_command("init", *args, credential=credential)
        self.assertFalse(repeat["changed"])
        self.assertEqual(repeat["canonical_revision"], initial["canonical_revision"])
        (operation / "Python.ExE").touch()
        blocked = self.setup_command("status", expected_exit=2)
        self.assertEqual(blocked["reason_codes"], ["PRODUCT_RUNTIME_IN_STATE_ROOT"])
        refused = self.setup_command("init", *args, credential=credential, expected_exit=2)
        self.assertEqual(refused["reason_code"], "PRODUCT_RUNTIME_IN_STATE_ROOT")

    def test_separate_history_and_ordinary_entry_limits(self):
        roots = setup.ResolvedEmhRoots.resolve(
            state_root=self.root / "state", data_root=self.root / "state/custom",
            install_root=self.root / "install", resource_root=self.root / "resource")
        canonical = roots.canonical_root
        ingestion = canonical / "ingestion"
        token = "0" * 26
        names = [canonical / "checkpoints" / f"checkpoint-CHK-{token}.json",
                 ingestion / "ingestion" / "receipts" / f"ING-{token}.json",
                 ingestion / "ingestion" / "envelopes" / f"ING-{token}.json",
                 ingestion / "evidence" / ("b" * 64) / "meta.json",
                 ingestion / "evidence" / ("b" * 64) / "source.bin",
                 roots.candidate_store_path.parent / "producer-operation-locks" / ("a" * 64) / "writer.lock"]
        for path in names:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        # Only those six exact file paths and two identity directories qualify.
        ordinary = len(list(roots.state_root.rglob("*"))) - 8
        with patch.object(setup, "_MAX_SCAN_ENTRIES", ordinary), \
                patch.object(setup, "_MAX_HISTORY_SCAN_ENTRIES", 8):
            self.assertIsNone(setup._runtime_material_in_state(roots))
            for path in (names[1].with_name("ING-not-an-id.json"),
                         names[1].with_name(f"ING-{token}.json.extra"),
                         names[1].with_name("other.bin"), canonical / names[1].name):
                with self.subTest(path=path):
                    path.touch()
                    self.assertEqual(setup.classify_setup_state(roots)["reason_codes"],
                                     ["STATE_SCAN_BOUND_EXCEEDED"])
                    path.unlink()
            extra = names[1].with_name("ING-" + "1" * 26 + ".json")
            extra.mkdir()  # Valid receipt name, wrong file type.
            self.assertEqual(setup.classify_setup_state(roots)["reason_codes"],
                             ["STATE_SCAN_BOUND_EXCEEDED"])
            extra.rmdir()
            extra.touch()
            self.assertEqual(setup.classify_setup_state(roots)["reason_codes"],
                             ["STATE_HISTORY_SCAN_BOUND_EXCEEDED"])

    def test_unreadable_subtree_is_not_skipped(self):
        roots = setup.ResolvedEmhRoots.resolve(
            state_root=self.root / "state", install_root=self.root / "install",
            resource_root=self.root / "resource")
        nested = roots.data_root / "audit"
        nested.mkdir(parents=True)
        scan = os.scandir

        def guarded(folder):
            if Path(folder) == nested:
                raise PermissionError("injected unreadable folder")
            return scan(folder)

        with patch.object(os, "scandir", guarded):
            self.assertEqual(setup.classify_setup_state(roots)["reason_codes"],
                             ["STATE_ROOT_UNREADABLE"])

    def test_links_reparse_points_and_special_files_are_not_followed(self):
        from contextlib import nullcontext
        import stat
        from types import SimpleNamespace
        from unittest.mock import Mock

        roots = setup.ResolvedEmhRoots.resolve(
            state_root=self.root / "state", install_root=self.root / "install",
            resource_root=self.root / "resource")
        # Inject directory metadata to cover both platforms without requiring
        # Windows symlink privileges or actually opening a special file.
        for mode, attributes in ((stat.S_IFLNK, 0), (stat.S_IFIFO, 0),
                                 (stat.S_IFDIR, stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            with self.subTest(mode=mode):
                info = SimpleNamespace(st_mode=mode, st_file_attributes=attributes)
                entry = SimpleNamespace(name="data", stat=Mock(return_value=info))
                with patch.object(os, "scandir", return_value=nullcontext([entry])) as scan:
                    with self.assertRaises(setup._ClassificationIssue) as blocked:
                        setup._runtime_material_in_state(roots)
                self.assertEqual(blocked.exception.reason_code, "UNSAFE_STATE_ENTRY")
                entry.stat.assert_called_once_with(follow_symlinks=False)
                scan.assert_called_once_with(roots.state_root)

    def test_unknown_run_content_remains_blocked(self):
        self.run_root.mkdir()
        for name, content in (("discovery.json", "{}"), ("other.json", "{}")):
            with self.subTest(name=name):
                path = self.run_root / name
                path.write_text(content, encoding="utf-8")
                status = self.setup_command("status", expected_exit=2)
                self.assertEqual(status["state_class"], "UNKNOWN_CONTENT")
                self.assertEqual(status["reason_codes"], ["UNKNOWN_STATE_CONTENT"])
                path.unlink()


if __name__ == "__main__":
    unittest.main()
