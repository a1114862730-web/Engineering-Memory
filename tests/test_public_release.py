"""Offline checks for the release process. No package index or credential needed."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch


SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/release.py"
spec = importlib.util.spec_from_file_location("release", SCRIPT)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class PublicReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        self.upload = self.root / "pending"
        for name in (release.WHEEL, release.SOURCE):
            (self.dist / name).write_bytes(name.encode())
        self.files, self.manifest = release.verify(self.dist)
        self.entries = {name: {"digests": {"sha256": sha}, "yanked": False}
                        for name, sha in self.files.items()}
        self.partial = {release.WHEEL: self.entries[release.WHEEL]}

    def stage(self, *responses, resume=False):
        with patch.object(release, "index_files", side_effect=responses), \
                patch.object(release.time, "sleep"), patch.object(release, "output") as out:
            release.stage("testpypi", self.files, self.dist, self.upload, resume)
            return out.call_args_list

    def test_manifest_binds_both_files_and_rejects_extras(self):
        self.assertEqual(release.verify(self.dist, self.manifest), (self.files, self.manifest))
        for name in (release.WHEEL, release.SOURCE, release.SUMS):
            with self.subTest(file=name):
                path = self.dist / name
                original = path.read_bytes()
                path.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    release.verify(self.dist, self.manifest)
                path.write_bytes(original)
        (self.dist / "unapproved.whl").touch()
        with self.assertRaises(ValueError):
            release.verify(self.dist, self.manifest)

    def test_only_successful_push_for_this_commit(self):
        run = dict(event="push", head_branch="master", head_sha="a",
                   path=".github/workflows/public-regression.yml",
                   head_repository={"full_name": release.REPO}, status="completed",
                   conclusion="success")
        release.validate_run(run, "a")
        for key, value in dict(event="pull_request", head_branch="other", head_sha="b",
                               head_repository={"full_name": "someone/fork"}, path="other.yml",
                               status="queued", conclusion="failure").items():
            with self.subTest(field=key), self.assertRaises(ValueError):
                release.validate_run({**run, key: value}, "a")

    def test_new_upload_excludes_checksums(self):
        result = self.stage({})
        self.assertEqual({p.name for p in self.upload.iterdir()}, self.files.keys())
        self.assertEqual(result[-1], call("upload", "yes"))
        self.assertEqual(result[0], call("payload", self.manifest))

    def test_no_implicit_environment_or_extra_deployment_refs(self):
        reviewers = [{"type": "required_reviewers",
                      "reviewers": [{"reviewer": {"login": release.REPO.split("/")[0]}}]}]
        info = {"protection_rules": reviewers, "can_admins_bypass": False,
                "deployment_branch_policy": {"custom_branch_policies": True}}
        rules = {"total_count": 1, "branch_policies": [{"type": "branch", "name": "master"}]}
        with patch.object(release, "github", side_effect=[info, rules]):
            release.validate_environment("pypi")
        for bad, refs in (({**info, "protection_rules": []}, rules),
                          ({**info, "can_admins_bypass": True}, rules),
                          ({**info, "deployment_branch_policy": None}, rules),
                          (info, {**rules, "total_count": 2}),
                          (info, {**rules, "branch_policies": [{"type": "tag", "name": "master"}]})):
            with patch.object(release, "github", side_effect=[bad, refs]), self.assertRaises(ValueError):
                release.validate_environment("pypi")

    def test_already_published_never_uploads_again(self):
        self.assertEqual(self.stage(self.entries), [call("upload", "no")])
        self.assertFalse(self.upload.exists())

    def test_partial_requires_explicit_reconciliation(self):
        with self.assertRaises(ValueError):
            self.stage(self.partial)
        self.assertFalse(self.upload.exists())
        self.stage(self.partial, self.partial, resume=True)
        self.assertEqual([p.name for p in self.upload.iterdir()], [release.SOURCE])
        self.assertEqual((self.upload / release.SOURCE).read_bytes(),
                         (self.dist / release.SOURCE).read_bytes())

    def test_unstable_or_unknown_status_does_not_resume(self):
        for first, second in (({}, {}), (self.partial, {}), (self.partial, self.entries)):
            with self.assertRaises(ValueError):
                self.stage(first, second, resume=True)
            self.assertFalse(self.upload.exists())
        with self.assertRaises(TimeoutError):
            self.stage(TimeoutError())
        self.assertFalse(self.upload.exists())

    def test_digest_conflict_or_yank_is_a_hard_stop(self):
        for changes in ({"digests": {"sha256": "wrong"}}, {"yanked": True}):
            conflict = {release.WHEEL: {**self.entries[release.WHEEL], **changes}}
            with self.assertRaises(ValueError):
                self.stage(conflict, resume=True)
            self.assertFalse(self.upload.exists())

    def test_production_requires_github_and_test_index(self):
        sha = "c" * 40
        run = dict(event="push", head_branch="master", head_sha=sha,
                   path=".github/workflows/public-regression.yml",
                   head_repository={"full_name": release.REPO}, status="completed",
                   conclusion="success")
        record = dict(tag_name=release.TAG, draft=False, prerelease=True, assets=[
            dict(name=name, state="uploaded") for name in (*self.files, release.SUMS)])
        readme = f"{release.RELEASE}/{release.WHEEL}#sha256={self.files[release.WHEEL]}"
        with patch.dict(release.os.environ, CI_RUN="42", GITHUB_SHA=sha), \
                patch.object(Path, "read_text", return_value=readme), \
                patch.object(release, "github", side_effect=[run, {"sha": sha}, {"sha": sha}, record]), \
                patch.object(release, "check_download") as download, \
                patch.object(release, "confirm", side_effect=ValueError("test index not ready")) as check:
            with self.assertRaisesRegex(ValueError, "test index not ready"):
                release.preflight(self.files, self.manifest, "pypi")
            self.assertEqual(download.call_count, 3)
            check.assert_called_once_with("testpypi", self.files)
        record["prerelease"] = False
        with patch.dict(release.os.environ, CI_RUN="42", GITHUB_SHA=sha), \
                patch.object(Path, "read_text", return_value=readme), \
                patch.object(release, "github", side_effect=[run, {"sha": sha}, {"sha": sha}, record]):
            with self.assertRaisesRegex(ValueError, "public preview"):
                release.preflight(self.files, self.manifest, "pypi")


if __name__ == "__main__":
    unittest.main()
