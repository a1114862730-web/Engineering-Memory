"""Offline registration must preserve existing authority and directory ownership."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent if HERE.name == "console" else HERE.parent
if (ROOT / "console" / "console_runtime" / "projects.py").is_file():
    for directory in (ROOT, ROOT / "console"):
        if str(directory) not in sys.path:
            sys.path.insert(0, str(directory))

from console_runtime.projects import (
    PROJECT_REGISTRY_VERSION, ProjectRegistry, ProjectRegistryError,
    resolve_project, validate_project_registration,
)


def room(pid, title):
    return dict(project_id=pid, title=title, room_type="PROJECT",
                status="ACTIVE", default_detail_search=True)


class ProjectRegistrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.owner = ProjectRegistry(self.root / "config", lock_root=self.root / "lock")
        self.other = self.root / "existing"
        self.other.mkdir()
        self.new = self.root / "新目录"
        self.new.mkdir()
        self.old = {"project:old": dict(title="Garden Tools", directories=[str(self.other)],
                                        aliases=["花园"])}
        self.room = room("project:old", "Garden Tools")
        self.save(self.old)

    def save(self, projects):
        self.owner.root.mkdir(exist_ok=True)
        self.owner.path.write_text(json.dumps(
            dict(registry_version=PROJECT_REGISTRY_VERSION, projects=projects)),
            encoding="utf-8")

    def preview(self, **overrides):
        options = dict(project_id="project:station", title="工作站", directory=self.new,
                       rooms=[self.room])
        options.update(overrides)
        return validate_project_registration(self.owner.load_for_registration(), **options)

    def test_add_and_replay_with_legacy_shape(self):
        before = self.owner.path.read_bytes()
        entry = self.preview()
        self.assertEqual(before, self.owner.path.read_bytes())
        self.assertEqual(entry, dict(project_id="project:station", title="工作站",
                                     directories=[str(self.new)]))
        with self.assertRaises(ProjectRegistryError):
            self.owner.register_locked(self.old, entry)
        self.owner._acquire_lock()
        try:
            self.assertTrue(self.owner.register_locked(self.old, entry))
            rows = self.owner.load_for_registration()
            before = self.owner.path.read_bytes()
            self.assertEqual(rows["project:old"], self.old["project:old"])
            rooms = [self.room, room("project:station", "工作站")]
            self.assertFalse(self.owner.register_locked(rows, self.preview(rooms=rooms)))
            existing = self.preview(project_id="project:old", title="Garden Tools",
                                    directory=self.other, rooms=[room("project:old", "project:old"),
                                                                 rooms[1]])
            self.assertFalse(self.owner.register_locked(rows, existing))
            self.assertEqual(before, self.owner.path.read_bytes())
        finally:
            self.owner._lock.release()
        self.assertEqual(resolve_project(working_dir=str(self.new / "child"),
                                         run_dir_path=self.owner.root)["project_id"],
                         "project:station")
        with self.assertRaises(ProjectRegistryError):
            self.owner.register("project:third")

    def test_missing_file_is_distinct_from_invalid_and_dangling(self):
        self.owner.path.unlink()
        self.assertEqual({}, self.owner.load_for_registration())
        self.preview(rooms=[room("project:station", "工作站")])
        self.assertFalse(self.owner.path.exists())
        for text in ("{", "{}", json.dumps(self.old),
                     '{"registry_version":"' + PROJECT_REGISTRY_VERSION
                     + '","projects":{},"projects":{}}'):
            self.owner.path.write_text(text, encoding="utf-8")
            with self.subTest(text=text), self.assertRaises(ProjectRegistryError):
                self.preview()
            self.assertEqual(text, self.owner.path.read_text(encoding="utf-8"))
        self.save(self.old)
        with self.assertRaises(ProjectRegistryError):
            self.preview(rooms=[])
        for patch in (dict(project_id="project:wrong"), dict(directories="broken"),
                      dict(aliases=[""]), dict(directories=["relative"])):
            self.save({"project:old": {**self.old["project:old"], **patch}})
            with self.subTest(patch=patch), self.assertRaises(ProjectRegistryError):
                self.preview()

    def test_reject_name_id_path_and_room_conflicts(self):
        nested = self.other / "nested"
        nested.mkdir()
        changes = (
            dict(title="Garden Tools"), dict(title="Garden-Tools"), dict(title="花园"),
            dict(title="花园规划"), dict(title="GT"), dict(title="Global Tours"),
            dict(title="line\nbreak"), dict(title=""), dict(title=str(self.new)),
            dict(title="---"), dict(title="alpha"), dict(title="api_key=sample"),
            dict(project_id="project:"), dict(project_id="project:../alpha"),
            dict(project_id="project:" + "a" * 121), dict(project_id="project:old"),
            dict(directory=self.other), dict(directory=nested), dict(directory=self.root),
            dict(directory=self.root / "missing"), dict(directory="relative"),
            dict(directory=self.owner.path),
            dict(rooms=[self.room, room("project:other", "工作站")]),
            dict(rooms=[self.room, room("project:station", "Other")]),
            dict(rooms=[self.room, room("project:station", "工作站"),
                        room("project:station", "工作站")]),
        )
        before = self.owner.path.read_bytes()
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ProjectRegistryError):
                self.preview(**change)
        self.assertEqual(before, self.owner.path.read_bytes())

    def test_changed_registry_does_not_overwrite_newer_mapping(self):
        preview = self.preview()
        self.save({"project:other": dict(title="Other", directories=[])})
        before = self.owner.path.read_bytes()
        self.owner._acquire_lock()
        try:
            with self.assertRaises(ProjectRegistryError):
                self.owner.register_locked(self.old, preview)
        finally:
            self.owner._lock.release()
        self.assertEqual(before, self.owner.path.read_bytes())

    def test_alias_file_refused(self):
        alias = self.root / "alias"
        try:
            os.link(self.owner.path, alias)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaises(ProjectRegistryError):
            self.preview()

    def test_missing_directory_between_preview_and_publication(self):
        preview = self.preview()
        before = self.owner.path.read_bytes()
        self.new.rmdir()
        self.owner._acquire_lock()
        try:
            with self.assertRaises(ProjectRegistryError):
                self.owner.register_locked(self.old, preview)
        finally:
            self.owner._lock.release()
        self.assertEqual(before, self.owner.path.read_bytes())

    def test_linked_parent_is_refused(self):
        link = self.root / "link"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaises(ProjectRegistryError):
            self.preview(directory=link / self.new.name)

    @unittest.skipUnless(shutil.which("git"), "needs Git worktree support")
    def test_same_repository_cannot_acquire_second_project(self):
        worktree = self.root / "secondary"
        # The temporary directory's owner may differ from a sandboxed test user.
        # Keep Git overrides in child processes. Clearing and restoring os.environ
        # on Windows can discard inherited native variables with empty values.
        env = {**os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": self.other.as_posix(), "GIT_CONFIG_KEY_1": "safe.directory",
            "GIT_CONFIG_VALUE_1": worktree.as_posix()}
        run = subprocess.run

        def isolated_git(command, **kwargs):
            self.assertEqual(command[0], "git")
            return run(command, env=env, **kwargs)

        self.enterContext(patch.object(subprocess, "run", isolated_git))

        def git(*args):
            subprocess.run(["git", "-C", str(self.other), *args], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        git("init", "-q")
        git("worktree", "add", "--orphan", "-b", "secondary", str(worktree))
        with self.assertRaises(ProjectRegistryError):
            self.preview(directory=worktree)
        self.preview(project_id="project:old", title="Garden Tools", directory=self.other)


if __name__ == "__main__":
    unittest.main()
