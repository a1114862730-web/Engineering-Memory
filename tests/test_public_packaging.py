"""Build the source checkout with the standard-library PEP 517 backend."""
import base64
import csv
from email.parser import BytesParser
import hashlib
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import _emh_build_backend as backend


class PublicPackagingTests(unittest.TestCase):
    def test_rebuild_is_independent_of_wall_clock(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for timestamp in (1_700_000_000, 1_800_000_000):
                target = Path(directory) / str(timestamp)
                target.mkdir()
                with patch("time.time", return_value=timestamp):
                    paths.append(target / backend.build_wheel(target))
            first, second = paths
            self.assertEqual(first.name, second.name)
            self.assertEqual(hashlib.sha256(first.read_bytes()).hexdigest(),
                             hashlib.sha256(second.read_bytes()).hexdigest())
            with zipfile.ZipFile(first) as wheel:
                for info in wheel.infolist():
                    self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
                    self.assertEqual(info.create_system, 3)
                    self.assertEqual(info.external_attr >> 16, 0o100644)
                    self.assertEqual(info.compress_type, zipfile.ZIP_DEFLATED)

    def test_manifest_record_and_prepared_metadata_match_wheel(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = config["project"]
        manifest_path = ROOT / config["tool"]["emh"]["packaging"]["manifest"]
        manifest = json.loads(manifest_path.read_bytes())
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            dist_info = backend.prepare_metadata_for_build_wheel(work)
            prepared = work / dist_info
            path = work / backend.build_wheel(work, metadata_directory=prepared)
            with zipfile.ZipFile(path) as wheel:
                names = wheel.namelist()
                self.assertEqual(len(names), len(set(names)))
                expected = set()
                for entry in manifest["application_files"] + manifest["schemas"]:
                    rel = entry["path"]
                    member = rel.removeprefix("console/")
                    self.assertEqual(wheel.read(member), (ROOT / rel).read_bytes(), member)
                    expected.add(member)

                meta_files = {"METADATA", "WHEEL", "entry_points.txt"}
                for rel in project["license-files"]:
                    meta_files.add("licenses/" + rel)
                    self.assertEqual(wheel.read(f"{dist_info}/licenses/{rel}"),
                                     (ROOT / rel).read_bytes())
                self.assertEqual({p.relative_to(prepared).as_posix()
                                  for p in prepared.rglob("*") if p.is_file()}, meta_files)
                for name in meta_files:
                    member = f"{dist_info}/{name}"
                    expected.add(member)
                    self.assertEqual(wheel.read(member), (prepared / name).read_bytes())
                metadata = BytesParser().parsebytes(wheel.read(f"{dist_info}/METADATA"))
                self.assertEqual(metadata["Name"], project["name"])
                self.assertEqual(metadata["Version"], project["version"])
                self.assertEqual(metadata.get_all("License-File"), project["license-files"])

                record = f"{dist_info}/RECORD"
                self.assertEqual(set(names), expected | {record})
                rows = list(csv.reader(StringIO(wheel.read(record).decode("utf-8"))))
                self.assertCountEqual([row[0] for row in rows], names)
                for name, digest, size in rows:
                    if name == record:
                        self.assertEqual((digest, size), ("", ""))
                        continue
                    content = wheel.read(name)
                    encoded = base64.urlsafe_b64encode(hashlib.sha256(content).digest())
                    self.assertEqual(digest, "sha256=" + encoded.decode("ascii").rstrip("="), name)
                    self.assertEqual(size, str(len(content)), name)


if __name__ == "__main__":
    unittest.main()
