import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "console"))

import emh
from console_runtime.mcp_server import publish_discovery_locator


class DiscoveryTests(unittest.TestCase):
    def test_standalone_discovery_stays_in_requested_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            standard = base / "standard.json"
            state = base / "state"
            scoped = state / "run" / "discovery.json"
            publish_discovery_locator(port=8790, locator_path=standard, cli_entry=emh.__file__)
            with patch.dict(os.environ, {"EMH_DISCOVERY_LOCATOR": str(standard)}):
                self.assertEqual(self.discover()["gateway"], "http://127.0.0.1:8790/mcp")
                missing = self.discover("--state-root", str(state), expected_exit=2)
                self.assertFalse(missing["installed"])
                self.assertFalse(state.exists())
                record = publish_discovery_locator(host="::1", port=18790,
                                                   locator_path=scoped, cli_entry=emh.__file__)
                self.assertEqual(record["gateway"], "http://[::1]:18790/mcp")
                self.assertEqual(self.discover("--state-root", str(state)), record)
                self.assertEqual(self.discover("--locator-path", str(scoped)), record)
                self.assertEqual(self.discover()["gateway"], "http://127.0.0.1:8790/mcp")

    def discover(self, *arguments, expected_exit=0):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(emh.main(["discover", *arguments]), expected_exit)
        return json.loads(output.getvalue())


if __name__ == "__main__":
    unittest.main()
