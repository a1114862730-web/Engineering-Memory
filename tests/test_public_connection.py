"""Exercise the standalone connection commands with a disposable MCP gateway."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_public_journey as journey


class PublicConnection(unittest.TestCase):
    cli_run = journey.PublicJourney.cli_run
    gateway = journey.PublicJourney.gateway

    def setUp(self):
        journey.PublicJourney.setUp(self)
        self.state = self.root / "state"
        self.locator = self.state / "run" / "discovery.json"
        self.live = ("doctor", "--state-root", str(self.state), "--live", "--credential-stdin")
        self.config = ("discover", "--state-root", str(self.state), "--format", "vscode")

    def initialize(self, writable=True):
        flags = ["--enable-standalone-local-writes"] if writable else []
        self.cli_run("setup", "init", *self.roots, "--project-id", journey.PROJECT,
                     "--actor-id", journey.ACTOR, "--actor-role", "OWNER",
                     *flags, "--credential-stdin", stdin=self.token + "\n")

    def blocked(self, *args, reason, token=None):
        credential = self.token if token is None else token
        result = subprocess.run([*self.cli, *args], input=credential + "\n",
                                capture_output=True, cwd=self.root, env=self.env,
                                text=True, encoding="utf-8", timeout=35)
        if credential in result.stdout + result.stderr:
            self.fail("CLI exposed the disposable credential")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["reason_code"], reason)
        return report

    def test_live_and_template(self):
        self.initialize()
        self.blocked(*self.live, reason="EMH_LOCATOR_NOT_AVAILABLE")
        with self.gateway() as url:
            def data():
                return {p: p.read_bytes() for p in (self.state / "data").rglob("*") if p.is_file()}

            before = data()
            template = json.loads(self.cli_run(*self.config).stdout)
            server = template["servers"]["engineering-memory"]
            self.assertEqual(server, {"type": "http", "url": url,
                                      "headers": {"Authorization": "Bearer ${input:emhToken}"}})
            self.assertTrue(template["inputs"][0]["password"])
            self.assertEqual(template["inputs"][0]["id"], "emhToken")
            # The direct local check must also work on a host configured to proxy HTTP.
            self.env.update(HTTP_PROXY="http://127.0.0.1:1", ALL_PROXY="http://127.0.0.1:1")
            report = json.loads(self.cli_run(*self.live, "--project-id", journey.PROJECT,
                                             stdin=self.token + "\n").stdout)
            self.assertEqual(report, {"status": "OK", "actor_id": journey.ACTOR,
                                      "project_id": journey.PROJECT, "writable": True,
                                      "advisory_only": True})
            self.blocked(*self.live, reason="ACTOR_CREDENTIAL_INVALID", token=self.token + "wrong")
            self.blocked(*self.live, "--project-id", "project:wrong", reason="PROJECT_ACCESS_DENIED")
            self.assertEqual(data(), before)
            original = self.locator.read_bytes()
        # A stopped server can leave the same locator behind.
        self.locator.write_bytes(original)
        self.blocked(*self.live, reason="GATEWAY_UNAVAILABLE")

    def test_workspace_shortcut_and_old_program(self):
        missing = self.root / "previous-drive"
        self.blocked("mcp-serve", "--workspace", str(missing), reason="WORKSPACE_NOT_INITIALIZED")
        self.assertFalse(missing.exists())
        self.initialize()
        self.blocked("mcp-serve", "--workspace", str(self.root), "--data-root", str(missing),
                     reason="WORKSPACE_ROOT_CONFLICT")
        self.roots = ["--workspace", str(self.root)]
        with self.gateway():
            self.assertTrue(json.loads(self.cli_run(*self.live, stdin=self.token + "\n").stdout)["writable"])
        record = json.loads(self.locator.read_bytes())
        record["cli_entry"] = str(missing / "emh.py")
        self.locator.write_text(json.dumps(record), encoding="utf-8")
        self.assertIn("next_step", self.blocked(*self.live, reason="CLI_ENTRY_MISSING"))
        self.assertFalse(missing.exists())

    def test_no_fallback_to_managed_settings(self):
        self.blocked("doctor", "--state-root", str(self.state),
                     reason="STANDALONE_DOCTOR_ARGUMENTS_INVALID")
        self.blocked(*self.live, "--skip-canonical", reason="STANDALONE_DOCTOR_ARGUMENTS_INVALID")
        self.blocked("discover", "--format", "vscode", reason="STATE_ROOT_REQUIRED")
        self.assertFalse(self.state.exists())

    def test_read_only(self):
        self.initialize(writable=False)
        with self.gateway():
            report = self.blocked(*self.live, reason="READ_ONLY")
            self.assertEqual(report["project_id"], journey.PROJECT)
            self.assertIs(report["writable"], False)
            self.assertTrue(report["denial_reason_code"])

    @unittest.skipUnless(sys.platform == "win32", "Windows file identity")
    def test_windows_handle_identity_and_legacy_record(self):
        import win32file
        paths = [] if journey.USE_INSTALLED else [
            str(journey.SOURCE_CLI.parent), str(journey.SOURCE_CLI.parents[1])]
        with patch.object(sys, "path", paths + sys.path):
            from console_runtime import setup
            from console_runtime.installation import InstallationError

        path = self.root / "locator.json"
        path.write_bytes(b"{}")
        handle = win32file.CreateFile(str(path), 0x80, 7, None, 3, 0x00200000, None)
        try:
            info = win32file.GetFileInformationByHandle(handle)
        finally:
            handle.Close()
        legacy = [info[4] & 0xFFFFFFFF, ((info[8] & 0xFFFFFFFF) << 32) | (info[9] & 0xFFFFFFFF)]
        read = setup._read_verified_single_object
        self.assertEqual(read(path, max_bytes=32, code="INVALID"), (b"{}", legacy))
        stat = path.lstat()
        for volume, index in ((stat.st_dev ^ (1 << 32), stat.st_ino),
                              (stat.st_dev, stat.st_ino ^ 1)):
            named = SimpleNamespace(st_dev=volume, st_ino=index)
            with patch.object(setup, "_assert_regular_non_alias", return_value=named), \
                    self.assertRaises(InstallationError):
                read(path, max_bytes=32, code="INVALID")

    def test_untrusted_locator_and_redirect(self):
        self.initialize()
        with self.gateway():
            record = json.loads(self.locator.read_bytes())
        self.locator.write_text(json.dumps({**record, "gateway": "http://192.0.2.1:42/mcp"}),
                                encoding="utf-8")
        self.blocked(*self.live, reason="EMH_LOCATOR_INVALID")
        self.blocked(*self.config, reason="EMH_LOCATOR_INVALID")
        self.locator.write_bytes(b" " * 32769)
        self.blocked(*self.live, reason="EMH_LOCATOR_INVALID")
        duplicate = '{"gateway":"http://192.0.2.1:42/mcp",' + json.dumps(record)[1:]
        self.locator.write_text(duplicate, encoding="utf-8")
        self.blocked(*self.live, reason="EMH_LOCATOR_INVALID")
        self.locator.write_text(json.dumps(record), encoding="utf-8")
        alias = self.locator.with_name("alias.json")
        alias.hardlink_to(self.locator)
        self.blocked(*self.live, reason="EMH_LOCATOR_INVALID")
        alias.unlink()

        requests = []

        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, message["method"], "Authorization" in self.headers))
                if message["method"] == "initialize":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "jsonrpc": "2.0", "id": message["id"],
                        "result": {
                            "protocolVersion": message["params"]["protocolVersion"],
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": server.name, "version": "1.0"},
                        },
                    }).encode())
                    return
                if message["method"] == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                    return
                self.send_response(307)
                self.send_header("Location", "/wrong")
                self.end_headers()

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
            server.name = "Unrelated application"
            record["gateway"] = f"http://localhost:{server.server_port}/mcp"
            self.locator.write_text(json.dumps(record), encoding="utf-8")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.blocked(*self.live, reason="GATEWAY_MISMATCH")
                self.assertTrue(requests)
                self.assertFalse(any(auth for _, _, auth in requests))
                requests.clear()
                server.name = "EMH Engineering Orchestrator Gateway"
                self.blocked(*self.live, reason="GATEWAY_REDIRECT_BLOCKED")
            finally:
                server.shutdown()
                thread.join(timeout=5)
        self.assertEqual(requests[0], ("/mcp", "initialize", False))
        self.assertTrue(any(auth for _, _, auth in requests))
        self.assertEqual({path for path, _, _ in requests}, {"/mcp"})


if __name__ == "__main__":
    if "--installed" in sys.argv:
        journey.USE_INSTALLED = True
        sys.argv.remove("--installed")
    unittest.main()
