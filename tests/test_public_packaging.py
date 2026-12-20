"""Build the source checkout with the standard-library PEP 517 backend."""
import ast
import base64
import csv
from email.parser import BytesParser
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import _emh_build_backend as backend


class PublicPackagingTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows redirected CLI output")
    def test_windows_help_pipe_is_utf8_on_western_code_pages(self):
        def help_bytes(encoding):
            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "console/emh.py"), "--help"],
                env=dict(os.environ, PYTHONUTF8="0", PYTHONIOENCODING=encoding,
                         EMH_UPDATE_CHECK="0", NO_COLOR="1"),
                stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stderr[-512:])
            return result.stdout

        reference = help_bytes("utf-8")
        self.assertIn("--help", reference.decode("utf-8"))
        self.assertFalse(reference.isascii())
        self.assertEqual(help_bytes("cp1252"), reference)

    def test_index_description_contains_preview_limits_and_versioned_guides(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        version = project["version"]
        with tempfile.TemporaryDirectory() as directory:
            with zipfile.ZipFile(Path(directory) / backend.build_wheel(directory)) as wheel:
                meta = BytesParser().parsebytes(wheel.read(
                    f"engineering_memory_hub-{version}.dist-info/METADATA"))
        self.assertIn("Development preview", meta["Summary"])
        description = meta.get_payload(decode=True).decode("utf-8")
        intro, heading, instructions = description.partition("## Install")
        self.assertTrue(heading)
        for item in ("开发预览版", "Development preview", "venv", "unencrypted",
                     "exclude project files", "Owner", "GitHub", "EMH_UPDATE_CHECK=0"):
            with self.subTest(item=item):
                self.assertIn(item, intro)
        self.assertIn(f"engineering-memory-hub=={version}", instructions)
        self.assertIn("emh --help", instructions)
        guide = f'{project["urls"]["Repository"]}/blob/v{version}/README.md'
        self.assertEqual(project["urls"]["Documentation"], guide + "#quickstart")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for anchor, target in (("quickstart", '<a name="quickstart">'),
                               ("first-recall", "## First recall")):
            self.assertIn(f"({guide}#{anchor})", description)
            self.assertIn(target, readme)

    def test_cli_imports_available_in_public_wheel(self):
        # Check source dependencies independently of the manifest. A missing
        # entry would otherwise be absent from both sides of the comparison.
        tree = ast.parse((ROOT / "console/emh.py").read_bytes())
        modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                   and node.module and node.module.startswith("console_runtime.")}
        self.assertIn("console_runtime.standalone_connection", modules)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / backend.build_wheel(directory)
            with zipfile.ZipFile(path) as wheel:
                self.assertNotIn("legacy_tunnel_launcher.py", wheel.namelist())
                for module in modules:
                    self.assertIn(module.replace(".", "/") + ".py", wheel.namelist())

    def test_sdist_is_reproducible_and_rebuilds_same_wheel_without_git(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = config["project"]
        prefix = project["name"].replace("-", "_") + "-" + project["version"]
        manifest_name = config["tool"]["emh"]["packaging"]["manifest"]
        manifest = json.loads((ROOT / manifest_name).read_bytes())
        sources = {"pyproject.toml", "_emh_build_backend.py", manifest_name,
                   *project["license-files"]}
        sources.update(entry["path"] for entry in manifest["application_files"] + manifest["schemas"])
        sources.discard("console/legacy_tunnel_launcher.py")
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            sdist = work / backend.build_sdist(work)
            self.assertEqual(sdist.name, prefix + ".tar.gz")
            direct = work / backend.build_wheel(work)
            with tarfile.open(sdist, "r:gz") as archive, zipfile.ZipFile(direct) as wheel:
                expected = {f"{prefix}/{name}" for name in sources | {"PKG-INFO"}}
                self.assertCountEqual(archive.getnames(), expected)
                for member in archive:
                    self.assertTrue(member.isfile())
                    self.assertEqual(member.mtime, 0)
                    rel = member.name.removeprefix(prefix + "/")
                    data = archive.extractfile(member).read()
                    if rel == "PKG-INFO":
                        self.assertEqual(data, wheel.read(f"{prefix}.dist-info/METADATA"))
                    else:
                        self.assertEqual(data, (ROOT / rel).read_bytes())
                    target = work / member.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)

            checkout = work / prefix
            # Leave unlisted local material next to the build inputs.
            (checkout / "actor-registry.json").write_text("private", encoding="utf-8")
            subprocess.run(
                [sys.executable, "-E", "-B", "-c",
                 "import _emh_build_backend as b\nb.build_sdist('.')\nb.build_wheel('.')"],
                cwd=checkout, check=True, timeout=60)
            for first in (sdist, direct):
                rebuilt = checkout / first.name
                self.assertEqual(hashlib.sha256(first.read_bytes()).hexdigest(),
                                 hashlib.sha256(rebuilt.read_bytes()).hexdigest(), first.name)

    def test_distribution_rejects_paths_outside_the_source_tree(self):
        for path in ("../other.py", "/other.py", "D:/other.py", "console\\..\\other.py"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                backend._collect_declared_files({"application_files": [{"path": path}]})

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
                    if rel == "console/legacy_tunnel_launcher.py":
                        continue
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
                self.assertEqual(metadata["License-Expression"], "Apache-2.0")
                self.assertEqual(metadata["Author"], project["authors"][0]["name"])
                self.assertEqual(metadata["Keywords"].split(","), project["keywords"])
                self.assertEqual(metadata.get_all("Classifier"), project["classifiers"])
                self.assertEqual(metadata.get_all("Project-URL"),
                                 [f"{name}, {url}" for name, url in project["urls"].items()])
                self.assertEqual(metadata["Description-Content-Type"], "text/markdown")
                description = metadata.get_payload(decode=True).decode("utf-8")
                self.assertEqual(description.strip(), project["readme"]["text"].strip())
                self.assertIn(project["urls"]["Documentation"], description)
                self.assertNotIn("/releases/download/", description)
                self.assertNotIn("/releases/tag/", description)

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
