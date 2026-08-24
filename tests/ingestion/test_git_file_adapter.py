"""GOAL-EMH-4 GitFileAdapter 矩阵（G1-G11）。

  G1  committed blob -> AdapterResult（exact blob bytes / full commit SHA /
      SHA-256 hash / source_type=GIT_FILE 四自洽）
  G2  working-tree 独立性：commit 后改写 working tree -> cat-file 仍返回
      committed blob bytes（§9）
  G3  mutable ref resolve：commit_revision="HEAD"/分支名 -> source_revision
      永远落 full commit SHA（§6 禁止 HEAD/main 直接落库）
  G4  path 安全：absolute path / .. traversal / empty -> INVALID_SOURCE_REF
  G5  path 不存在 -> SOURCE_NOT_FOUND；symlink / submodule gitlink ->
      UNSUPPORTED_OBJECT_TYPE（第一版拒绝而非 follow）
  G6  credential sanitize：token URL 剥离 userinfo；本地路径 remote ->
      repo logical name；无 remote -> repo logical name（§7/§8 不持久化
      本机绝对路径）
  G7  oversize -> OVERSIZE_SOURCE（零 envelope，不得静默 truncate）
  G8  source_ref 构造：git:file://<identity>/<relative-path>
  G9  source_filename 默认取 relative path basename
  G10 binary blob：exact bytes hash 自洽（不解析内容）
  G11 repo_root 不存在 -> SOURCE_NOT_FOUND

symlink / gitlink fixture 用 `git update-index --cacheinfo` 注入 index
（无需真实 symlink 权限；模式 120000 / 160000 由 git 对象库承载）。

运行：python -m unittest tests.ingestion.test_git_file_adapter
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from ingestion.adapters.contract import (AdapterError, ERR_CREDENTIAL_METADATA,
                                         ERR_INVALID_SOURCE_REF,
                                         ERR_OVERSIZE_SOURCE, ERR_SOURCE_NOT_FOUND,
                                         ERR_UNSUPPORTED_OBJECT_TYPE)
from ingestion.adapters.git_file import GitFileAdapter, sanitize_remote_url
from ingestion.envelope import source_bytes_sha256

ROOM = "ROOM-01KZPRXG6SBSN1VPW88AQGFMBB"

FILE_A = b"GOAL-EMH-4 git adapter fixture\nline two\n"
FILE_BIN = bytes(range(256))  # 全部 0x00-0xFF：非 UTF-8 文本


def _git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=120, shell=False)
    if proc.returncode != 0:
        raise AssertionError("git %s 失败: %s"
                             % (args, proc.stderr.decode("utf-8", errors="replace")))
    return proc.stdout.decode("utf-8", errors="replace")


def make_repo(root, files=None, *, remote_url=None, ref="main", name="repo"):
    """创建独立 git fixture repo（repo-local config，不受用户全局配置干扰）。"""
    repo = Path(root) / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", ref)
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Adapter Tester")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "commit.gpgsign", "false")
    for rel, data in (files or {}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture commit")
    if remote_url:
        _git(repo, "remote", "add", "origin", remote_url)
    return repo


def inject_index_entry(repo, mode, obj_sha, path):
    """向 index 注入特定 mode 条目并 commit（symlink/gitlink 无需真实权限）。"""
    _git(repo, "update-index", "--add", "--cacheinfo",
         "%s,%s,%s" % (mode, obj_sha, path))
    _git(repo, "commit", "-q", "-m", "inject %s mode=%s" % (path, mode))


def blob_sha(repo, content_bytes):
    proc = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=content_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
        shell=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "git hash-object 失败: %s"
            % proc.stderr.decode("utf-8", errors="replace")
        )
    return proc.stdout.decode("utf-8", errors="replace").strip()


class TestGitFileAdapter(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = make_repo(self.root, {"docs/notes.txt": FILE_A})
        self.adapter = GitFileAdapter()

    def tearDown(self):
        self._tmp.cleanup()

    # ---- G1: committed blob 四自洽 ----
    def test_g1_committed_blob_contract(self):
        result = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        self.assertEqual(result.exact_source_bytes, FILE_A)
        self.assertEqual(result.source_content_hash,
                         source_bytes_sha256(FILE_A))
        self.assertEqual(result.source_type, "GIT_FILE")
        self.assertEqual(result.source_revision, _git(self.repo, "rev-parse", "main").strip())
        self.assertEqual(result.source_metadata["object_type"], "blob")
        self.assertEqual(result.source_metadata["object_mode"], "100644")

    # ---- G2: working-tree 独立性（§9） ----
    def test_g2_working_tree_independent(self):
        before = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        # 改写 working tree（不 commit）——committed evidence 不得受影响
        (self.repo / "docs" / "notes.txt").write_bytes(b"WORKING TREE MUTATION\n")
        after = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        self.assertEqual(after.exact_source_bytes, FILE_A)
        self.assertEqual(after.source_content_hash, before.source_content_hash)

    # ---- G3: mutable ref resolve 为 full SHA ----
    def test_g3_mutable_ref_resolves_to_full_sha(self):
        for revision in ("HEAD", "main"):
            result = self.adapter.read_source(
                self.repo, revision, "docs/notes.txt", requested_room_id=ROOM)
            self.assertRegex(result.source_revision, r"^[0-9a-f]{40}$")
            self.assertEqual(result.source_revision,
                             _git(self.repo, "rev-parse", revision).strip())

    def test_g3_invalid_revision_rejected(self):
        with self.assertRaises(AdapterError) as ctx:
            self.adapter.read_source(
                self.repo, "no-such-revision", "docs/notes.txt",
                requested_room_id=ROOM)
        self.assertEqual(ctx.exception.code, ERR_SOURCE_NOT_FOUND)

    # ---- G4: path 安全 ----
    def test_g4_absolute_and_traversal_rejected(self):
        for bad in ("C:/Windows/system32/drivers/etc/hosts", "/etc/passwd",
                    "../outside.txt", "docs/../../secret.txt", "   "):
            with self.assertRaises(AdapterError) as ctx:
                self.adapter.read_source(
                    self.repo, "main", bad, requested_room_id=ROOM)
            self.assertEqual(ctx.exception.code, ERR_INVALID_SOURCE_REF,
                             "path %r 应拒绝" % bad)

    def test_g4_windows_style_separator_normalized(self):
        # 反斜杠分隔（Windows 用户习惯）统一规范化为 posix 后正常解析
        result = self.adapter.read_source(
            self.repo, "main", "docs\\notes.txt", requested_room_id=ROOM)
        self.assertEqual(result.exact_source_bytes, FILE_A)

    # ---- G5: 不存在 path / symlink / gitlink ----
    def test_g5_missing_path_rejected(self):
        with self.assertRaises(AdapterError) as ctx:
            self.adapter.read_source(
                self.repo, "main", "docs/missing.txt", requested_room_id=ROOM)
        self.assertEqual(ctx.exception.code, ERR_SOURCE_NOT_FOUND)

    def test_g5_symlink_rejected(self):
        link_target = blob_sha(self.repo, b"docs/notes.txt")
        inject_index_entry(self.repo, "120000", link_target, "link.txt")
        with self.assertRaises(AdapterError) as ctx:
            self.adapter.read_source(
                self.repo, "main", "link.txt", requested_room_id=ROOM)
        self.assertEqual(ctx.exception.code, ERR_UNSUPPORTED_OBJECT_TYPE)
        self.assertIn("symlink", str(ctx.exception))

    def test_g5_submodule_gitlink_rejected(self):
        # gitlink 指向的 commit 对象不需要存在（submodule 未 clone 语义）；
        # 但 sha 不得全零（git index 拒绝 null sha1）
        inject_index_entry(self.repo, "160000",
                           "1" * 40, "vendor/dep")
        with self.assertRaises(AdapterError) as ctx:
            self.adapter.read_source(
                self.repo, "main", "vendor/dep", requested_room_id=ROOM)
        self.assertEqual(ctx.exception.code, ERR_UNSUPPORTED_OBJECT_TYPE)
        self.assertIn("submodule", str(ctx.exception))

    # ---- G6: credential sanitize 与 repo identity（§7/§8） ----
    def test_g6_credential_bearing_url_sanitized(self):
        _git(self.repo, "remote", "add", "origin",
             "https://ghp_FAKE_TOKEN@github.com/acme/project.git")
        result = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        self.assertNotIn("ghp_FAKE_TOKEN", result.source_ref)
        self.assertNotIn("ghp_FAKE_TOKEN", repr(result.source_metadata))
        self.assertIn("github.com/acme/project", result.source_ref)
        self.assertTrue(result.source_metadata["remote_sanitized"])
        self.assertEqual(result.source_metadata["remote"],
                         "https://github.com/acme/project.git")

    def test_g6_local_path_remote_uses_logical_name(self):
        _git(self.repo, "remote", "add", "origin", r"C:\other\repo.git")
        result = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        self.assertNotIn("C:", result.source_ref)
        self.assertNotIn(r"other\repo", result.source_ref)
        self.assertEqual(result.source_ref,
                         "git:file://repo/docs/notes.txt")
        self.assertEqual(result.source_metadata["remote"], "LOCAL_PATH_REMOTE")
        self.assertFalse(sanitize_remote_url(r"C:\other\repo.git").is_url)
        replay = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        self.assertEqual(replay.source_ref, result.source_ref)

    def test_g6_no_remote_uses_logical_name(self):
        result = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        self.assertEqual(result.source_ref,
                         "git:file://repo/docs/notes.txt")
        self.assertIsNone(result.source_metadata["remote"])
        replay = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        self.assertEqual(replay.source_ref, result.source_ref)

    def test_g6_sanitize_helper(self):
        san = sanitize_remote_url("https://user:pass@example.com/org/repo.git")
        self.assertTrue(san.is_url)
        self.assertTrue(san.had_credential)
        self.assertEqual(san.url, "https://example.com/org/repo.git")
        # 本地路径 remote 不构成长期 identity
        self.assertFalse(sanitize_remote_url(r"D:\local\repo").is_url)
        self.assertFalse(sanitize_remote_url("").is_url)

    def test_g6_scp_remote_is_stable_and_distinguishes_same_basename(self):
        first = make_repo(
            self.root / "origin-a", {"notes.txt": FILE_A}, name="repo",
            remote_url="git@host-a:org/repo.git")
        second = make_repo(
            self.root / "origin-b", {"notes.txt": FILE_A}, name="repo",
            remote_url="git@host-b:org/repo.git")
        result_a = self.adapter.read_source(
            first, "main", "notes.txt", requested_room_id=ROOM)
        result_b = self.adapter.read_source(
            second, "main", "notes.txt", requested_room_id=ROOM)
        self.assertEqual(result_a.source_metadata["remote"],
                         "git@host-a:org/repo.git")
        self.assertEqual(result_b.source_metadata["remote"],
                         "git@host-b:org/repo.git")
        self.assertNotEqual(result_a.source_ref, result_b.source_ref)
        replay_a = self.adapter.read_source(
            first, "main", "notes.txt", requested_room_id=ROOM)
        self.assertEqual(replay_a.source_ref, result_a.source_ref)
        self.assertFalse(sanitize_remote_url(r"C:\repo").is_url)

    def test_g6_https_and_ssh_scheme_remote_identity_stable(self):
        cases = (
            ("https", "https://example.com/org/repo.git",
             "https://example.com/org/repo.git"),
            ("ssh", "ssh://git@example.com/org/repo.git",
             "ssh://example.com/org/repo.git"),
        )
        for label, remote, expected_identity in cases:
            with self.subTest(remote=label):
                repo = make_repo(
                    self.root / label, {"notes.txt": FILE_A}, name="repo",
                    remote_url=remote)
                first = self.adapter.read_source(
                    repo, "main", "notes.txt", requested_room_id=ROOM)
                second = self.adapter.read_source(
                    repo, "main", "notes.txt", requested_room_id=ROOM)
                self.assertEqual(first.source_metadata["remote"],
                                 expected_identity)
                self.assertEqual(first.source_ref, second.source_ref)
                self.assertIn(expected_identity, first.source_ref)
                self.assertNotIn("git@", first.source_ref)

    # ---- G7: oversize ----
    def test_g7_oversize_rejected(self):
        with self.assertRaises(AdapterError) as ctx:
            self.adapter.read_source(
                self.repo, "main", "docs/notes.txt", requested_room_id=ROOM,
                max_source_bytes=8)
        self.assertEqual(ctx.exception.code, ERR_OVERSIZE_SOURCE)
        self.assertIn("truncate", str(ctx.exception))

    # ---- G8: source_ref 构造 ----
    def test_g8_source_ref_format(self):
        result = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        self.assertEqual(result.source_ref, "git:file://repo/docs/notes.txt")

    # ---- G9: source_filename 默认 basename ----
    def test_g9_source_filename_default(self):
        result = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        self.assertEqual(result.source_filename, "notes.txt")

    def test_g9_source_filename_explicit(self):
        result = self.adapter.read_source(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM,
            source_filename="explicit-name.txt")
        self.assertEqual(result.source_filename, "explicit-name.txt")

    # ---- G10: binary blob hash 自洽 ----
    def test_g10_binary_blob_exact_bytes(self):
        repo_bin = make_repo(self.root, {"bin/data.bin": FILE_BIN},
                             ref="feature", name="repo-bin")
        result = self.adapter.read_source(
            repo_bin, "feature", "bin/data.bin", requested_room_id=ROOM)
        self.assertEqual(result.exact_source_bytes, FILE_BIN)
        self.assertEqual(result.source_content_hash,
                         source_bytes_sha256(FILE_BIN))

    # ---- G11: repo_root 不存在 ----
    def test_g11_missing_repo_root(self):
        with self.assertRaises(AdapterError) as ctx:
            self.adapter.read_source(
                self.root / "no-such-repo", "main", "docs/notes.txt",
                requested_room_id=ROOM)
        self.assertEqual(ctx.exception.code, ERR_SOURCE_NOT_FOUND)

    # ---- 统一契约入口 ingest() ----
    def test_ingest_entry_point(self):
        result = self.adapter.ingest(
            self.repo, "main", "docs/notes.txt", requested_room_id=ROOM)
        self.assertEqual(result.adapter_id, "git-file-adapter-v1")
        self.assertEqual(result.exact_source_bytes, FILE_A)


if __name__ == "__main__":
    unittest.main()
