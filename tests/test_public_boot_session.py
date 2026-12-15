"""Portable checks of the versioned Windows boot evidence format."""
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


class BootSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if USE_INSTALLED:
            from console_runtime import windows_installation
            cls.windows = windows_installation
        else:
            module = Path(__file__).resolve().parents[1] / "console/console_runtime/windows_installation.py"
            spec = importlib.util.spec_from_file_location("windows_installation", module)
            cls.windows = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.windows)

    def identity(self, version):
        observed = dict(version=version, boot_counter=7, volume_serial=17,
                        volume_guid="11111111-2222-3333-4444-555555555555",
                        directory_file_id=b"L" * 16)
        with patch.object(self.windows, "_boot_session_observation", return_value=observed):
            return self.windows.boot_session_identity()

    def test_qualified_builds_have_distinct_domains(self):
        for build in (26200, 26300):
            with self.subTest(build=build):
                self.assertEqual(self.identity((10, 0, build)), (
                    f"EMH_BOOT_SESSION_V1:KUSD:AMD64:10.0.{build}:"
                    "11111111222233334444555555555555:0000000000000011:"
                    "4c4c4c4c4c4c4c4c4c4c4c4c4c4c4c4c:00000007"))

    def test_unqualified_or_malformed_observations_are_rejected(self):
        for version in ((10, 0, 26201), (10, 0, 26301), (10, 1, 26300),
                        (10, False, 26200), (10, 0, 26300.0), None):
            with self.subTest(version=version), self.assertRaisesRegex(
                    self.windows.WindowsInstallationError, "BOOT_SESSION_IDENTITY_UNAVAILABLE"):
                self.identity(version)


USE_INSTALLED = False
if __name__ == "__main__":
    if "--installed" in sys.argv:
        USE_INSTALLED = True
        sys.argv.remove("--installed")
    unittest.main()
