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


CLI = Path(__file__).resolve().parents[1] / "console" / "emh.py"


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
