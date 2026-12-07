"""GitFileAdapter v1：committed Git file/blob evidence 摄入（GOAL-EMH-4 §6-§9）。

只处理 committed Git file/blob evidence：

  Git repository
  + explicit commit revision
  + explicit repository-relative file path
        ↓
  exact committed blob bytes

正式拒绝（§6/§7）：
- working-tree dirty diff / staged diff / PR API / Issues / Actions / crawling
- absolute path / .. traversal / path outside repo
- path 在指定 commit 中不存在
- submodule gitlink / unsupported object type / symlink（第一版无法无歧义
  证明语义，明确 reject 而非 follow 到 working tree）
- credential-bearing remote URL 不得进入长期 source identity（sanitize 或
  只保存 repo logical name + commit SHA + relative path）

安全：
- 全部 Git CLI 调用 subprocess argv + shell=False（§6 Git command safety）；
- source_revision 永远 resolve 为 full commit SHA（§6 禁止 HEAD/main 等
  mutable ref 直接落库）；
- source_content_hash = SHA-256(git blob bytes)（§5：hash committed blob，
  不是 Windows working-tree bytes——CRLF/checkout conversion 无关）；
- working tree 独立性：cat-file 直读对象库，working tree 修改不影响
  committed evidence（§9，G3 验证）。

source_ref 构造（§7）：git:file://<repository-identity>/<relative-path>，
repository-identity 为 sanitized remote URL（剥离 userinfo），无 remote 时
用 repo logical name——不持久化 Windows 本机绝对路径。
"""
import re
import subprocess
from pathlib import Path

from .contract import (DEFAULT_MAX_SOURCE_BYTES, AdapterError, AdapterResult,
                       ERR_CREDENTIAL_METADATA, ERR_INVALID_SOURCE_REF,
                       ERR_HISTORY_RANGE_EXCEEDED, ERR_REPOSITORY_MISMATCH,
                       ERR_OVERSIZE_SOURCE, ERR_SOURCE_NOT_FOUND,
                       ERR_UNSUPPORTED_OBJECT_TYPE)
from ..envelope import source_bytes_sha256
from runtime.jcs import canonical_json

# ls-tree 输出：<mode> <type> <object>\t<path>
_LS_TREE_LINE = re.compile(r"^(\d{6}) (blob|tree|commit)\s+([0-9a-f]{40})\t")

# mode 常量（git）：120000=symlink；160000=gitlink（submodule）
_MODE_SYMLINK = "120000"
_MODE_GITLINK = "160000"

# credential 剥离：scheme://<userinfo>@host -> scheme://host
# （https://token@github.com/...、https://user:password@...）
_CREDENTIAL_URL = re.compile(r"^(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@")

# 可作为长期 source identity 的 URL scheme（§7：Windows 本机绝对路径
# 不得持久化为长期 source identity，只留在 operation metadata）
_URL_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
# SCP-style SSH remote.  The required user@host prefix keeps Windows C:\repo
# and other local paths out of this branch.
_SCP_REMOTE = re.compile(
    r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^\s]+$")

MAX_HISTORY_COMMITS = 100
DEFAULT_MAX_PATCH_BYTES = 512 * 1024


class _SanitizedRemote:
    """sanitize 结果：URL（可作 identity）或本地路径（改用 repo logical name）。"""

    __slots__ = ("url", "had_credential", "is_url")

    def __init__(self, url, had_credential):
        self.url = url
        self.had_credential = had_credential
        self.is_url = bool(url) and bool(
            _URL_SCHEME.match(url) or _SCP_REMOTE.match(url))


def sanitize_remote_url(url):
    """sanitize credential-bearing remote URL。

    返回 _SanitizedRemote：剥离 userinfo；非 URL（本地路径 remote）返回
    url=None 标记（调用方改用 repo logical name，§7/§8 不得持久化本机
    绝对路径）。
    """
    if not isinstance(url, str) or not url.strip():
        return _SanitizedRemote(None, False)
    stripped = url.strip()
    if _SCP_REMOTE.match(stripped):
        return _SanitizedRemote(stripped, False)
    if not _URL_SCHEME.match(stripped):
        return _SanitizedRemote(None, False)  # 本地路径：不构成长期 identity
    match = _CREDENTIAL_URL.match(stripped)
    if match:
        cleaned = _CREDENTIAL_URL.sub(lambda m: m.group("scheme"), stripped,
                                      count=1)
        return _SanitizedRemote(cleaned, True)
    return _SanitizedRemote(stripped, False)


class GitFileAdapter:
    """注册 adapter：git-file-adapter-v1（envelope.ADAPTER_IDS 白名单成员）。"""

    adapter_id = "git-file-adapter-v1"
    adapter_version = "0.1.0"
    default_source_type = "GIT_FILE"  # frozen provenanceSourceType 枚举成员

    def __init__(self, timeout=30):
        self._timeout = timeout

    # ======================================================================
    # 内部：git CLI（subprocess argv + shell=False，§6）
    # ======================================================================
    def _git(self, repo_root, *args):
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), *args],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=self._timeout, shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AdapterError(ERR_SOURCE_NOT_FOUND,
                               "git 调用失败（repo_root=%s）: %r"
                               % (repo_root, exc)) from exc
        return proc

    def _resolve_commit(self, repo_root, revision):
        """revision -> full commit SHA（不可变 identity；§6）。"""
        if not isinstance(revision, str) or not revision.strip():
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "commit_revision 必须为非空字符串")
        proc = self._git(repo_root, "rev-parse", "--verify", "--quiet",
                         revision + "^{commit}")
        sha = proc.stdout.decode("ascii", errors="replace").strip()
        if proc.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise AdapterError(
                ERR_SOURCE_NOT_FOUND,
                "commit revision 无法 resolve 为 full commit SHA: %r"
                % (revision,),
                {"commit_revision": revision})
        return sha

    @staticmethod
    def _validate_relative_path(relative_path):
        """repository-relative path 校验（§6 Git path）。

        拒绝 absolute path / .. traversal / empty；git 内部统一 posix 分隔。
        """
        if not isinstance(relative_path, str) or not relative_path.strip():
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "relative_path 必须为非空字符串")
        norm = relative_path.replace("\\", "/")
        if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "absolute path 拒绝（仅允许 repository-relative "
                               "path）: %r" % (relative_path,))
        parts = [c for c in norm.split("/") if c not in ("", ".")]
        if any(c == ".." for c in parts):
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "path traversal（..）拒绝: %r" % (relative_path,))
        if not parts:
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "empty path 拒绝: %r" % (relative_path,))
        return "/".join(parts)

    def _locate_blob(self, repo_root, commit_sha, rel_path):
        """ls-tree 定位 blob：返回 (object_sha, mode)；拒绝非 file blob。"""
        proc = self._git(repo_root, "ls-tree", commit_sha, "--", rel_path)
        if proc.returncode != 0:
            raise AdapterError(ERR_SOURCE_NOT_FOUND,
                               "git ls-tree 失败: %s"
                               % proc.stderr.decode("utf-8", errors="replace").strip())
        lines = [ln for ln in proc.stdout.decode("utf-8", errors="replace")
                 .splitlines() if ln]
        if not lines:
            raise AdapterError(
                ERR_SOURCE_NOT_FOUND,
                "path 在 commit %s 中不存在: %s" % (commit_sha[:12], rel_path),
                {"commit_sha": commit_sha, "relative_path": rel_path})
        match = _LS_TREE_LINE.match(lines[0])
        if not match:
            raise AdapterError(ERR_SOURCE_NOT_FOUND,
                               "ls-tree 输出无法解析: %r" % (lines[0],))
        mode, obj_type, obj_sha = match.groups()
        if mode == _MODE_GITLINK or obj_type == "commit":
            raise AdapterError(
                ERR_UNSUPPORTED_OBJECT_TYPE,
                "submodule gitlink 拒绝（第一版只允许正常 file blob）: %s"
                % rel_path,
                {"mode": mode, "object_type": obj_type,
                 "relative_path": rel_path})
        if mode == _MODE_SYMLINK:
            raise AdapterError(
                ERR_UNSUPPORTED_OBJECT_TYPE,
                "symlink 拒绝（第一版无法无歧义证明语义，不 follow 到 "
                "working tree）: %s" % rel_path,
                {"mode": mode, "object_type": obj_type,
                 "relative_path": rel_path})
        if obj_type != "blob":
            raise AdapterError(
                ERR_UNSUPPORTED_OBJECT_TYPE,
                "unsupported object type: %s（仅允许 file blob）: %s"
                % (obj_type, rel_path),
                {"mode": mode, "object_type": obj_type,
                 "relative_path": rel_path})
        return obj_sha, mode

    def _read_blob(self, repo_root, obj_sha):
        """git cat-file blob -> exact committed blob bytes（working tree 无关）。"""
        proc = self._git(repo_root, "cat-file", "blob", obj_sha)
        if proc.returncode != 0:
            raise AdapterError(ERR_SOURCE_NOT_FOUND,
                               "git cat-file blob 失败: %s"
                               % proc.stderr.decode("utf-8", errors="replace").strip())
        return proc.stdout  # exact blob bytes（不经 checkout conversion）

    def _repo_identity(self, repo_root):
        """repository identity：sanitized remote URL 优先，否则 repo logical name。

        §7/§8：Windows 本机绝对路径不得作为长期 source identity；credential-
        bearing URL 必须 sanitize；本地路径 remote 一律改用 repo logical name；
        含 credential 的 URL 处理后仍无法干净剥离 -> 显式拒绝。
        """
        proc = self._git(repo_root, "config", "--get", "remote.origin.url")
        if proc.returncode == 0:
            url = proc.stdout.decode("utf-8", errors="replace").strip()
            san = sanitize_remote_url(url)
            if san.is_url:
                if san.had_credential and ("@" in san.url):
                    raise AdapterError(
                        ERR_CREDENTIAL_METADATA,
                        "remote URL credential 无法安全 sanitize: %r" % (url,))
                return san.url, {
                    "repo_logical_name": Path(repo_root).name,
                    "remote": san.url, "remote_sanitized": san.had_credential}
            # 本地路径 remote：不得把本机绝对路径当长期 identity
            return Path(repo_root).name, {
                "repo_logical_name": Path(repo_root).name,
                "remote": "LOCAL_PATH_REMOTE", "remote_sanitized": False}
        # 无 remote：只保存 repo logical name + commit SHA + relative path
        return Path(repo_root).name, {
            "repo_logical_name": Path(repo_root).name,
            "remote": None, "remote_sanitized": False}

    # ======================================================================
    # 公开：source acquisition（§4 统一契约）
    # ======================================================================
    def read_source(self, repo_root, commit_revision, relative_path, *,
                    max_source_bytes=DEFAULT_MAX_SOURCE_BYTES,
                    source_type=None, requested_room_id=None,
                    authority_hint=None, claim_domain_hint=None,
                    sensitivity_hint=None, source_filename=None):
        """Git committed file blob -> AdapterResult（exact blob bytes）。

        commit_revision 必须 resolve 为 full commit SHA；relative_path 仅允许
        repository-relative；size 超限 -> OVERSIZE_SOURCE（零 durable payload）。
        """
        root = Path(repo_root).resolve()
        if not root.is_dir():
            raise AdapterError(ERR_SOURCE_NOT_FOUND,
                               "repo_root 不存在: %s" % root)
        commit_sha = self._resolve_commit(root, commit_revision)
        rel_path = self._validate_relative_path(relative_path)
        obj_sha, mode = self._locate_blob(root, commit_sha, rel_path)
        blob = self._read_blob(root, obj_sha)
        if len(blob) > max_source_bytes:
            raise AdapterError(
                ERR_OVERSIZE_SOURCE,
                "committed blob 超过 max_source_bytes=%d（实际 %d bytes）；"
                "不得静默 truncate" % (max_source_bytes, len(blob)),
                {"source_size": len(blob), "max_source_bytes": max_source_bytes,
                 "commit_sha": commit_sha, "relative_path": rel_path})
        identity, meta = self._repo_identity(root)
        meta.update({
            "repo_root": str(root),  # 本地执行信息：仅 operation metadata
            "commit_sha": commit_sha,
            "relative_path": rel_path,
            "object_sha": obj_sha,
            "object_mode": mode,
            "object_type": "blob",
        })
        result = AdapterResult(
            adapter_id=self.adapter_id,
            adapter_version=self.adapter_version,
            source_type=source_type or self.default_source_type,
            source_ref="git:file://%s/%s" % (identity, rel_path),
            source_revision=commit_sha,
            exact_source_bytes=blob,
            source_content_hash=source_bytes_sha256(blob),
            source_metadata=meta,
            requested_room_id=requested_room_id,
            authority_hint=authority_hint,
            claim_domain_hint=claim_domain_hint,
            sensitivity_hint=sensitivity_hint,
            source_filename=source_filename or rel_path.split("/")[-1],
        )
        result.check_size(max_source_bytes)
        return result

    def _git_bytes(self, repo_root, label, *args):
        proc = self._git(repo_root, *args)
        if proc.returncode != 0:
            raise AdapterError(
                ERR_SOURCE_NOT_FOUND,
                "%s 失败" % label,
                {"operation": label, "returncode": proc.returncode})
        return proc.stdout

    @staticmethod
    def _utf8(raw, label):
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AdapterError(
                ERR_INVALID_SOURCE_REF,
                "%s 不是 UTF-8 可表达的 Git material" % label) from exc

    @staticmethod
    def _assert_repository_identity(actual, expected):
        if expected is not None and actual != expected:
            raise AdapterError(
                ERR_REPOSITORY_MISMATCH,
                "repository identity 与期望不匹配",
                {"expected_repository_identity": expected,
                 "actual_repository_identity": actual})

    def _changed_files(self, repo_root, commit_sha):
        raw = self._git_bytes(
            repo_root, "git changed-files", "diff-tree", "--root",
            "--no-commit-id", "--name-status", "-r", "-M", "-z",
            commit_sha)
        fields = raw.split(b"\0")
        if fields and fields[-1] == b"":
            fields.pop()
        changed = []
        index = 0
        while index < len(fields):
            status = self._utf8(fields[index], "git change status")
            index += 1
            path_count = 2 if status[:1] in ("R", "C") else 1
            if index + path_count > len(fields):
                raise AdapterError(ERR_INVALID_SOURCE_REF,
                                   "git changed-files 输出不完整")
            paths = [self._utf8(item, "git changed path")
                     for item in fields[index:index + path_count]]
            index += path_count
            item = {"status": status, "path": paths[-1]}
            if path_count == 2:
                item["previous_path"] = paths[0]
            changed.append(item)
        return changed

    def _commit_record(self, repo_root, commit_sha, *, include_patch,
                       max_patch_bytes):
        raw = self._git_bytes(
            repo_root, "git commit metadata", "show", "-s",
            "--format=%H%x00%P%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B",
            commit_sha)
        parts = self._utf8(raw, "git commit metadata").split("\x00", 8)
        if len(parts) != 9:
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "git commit metadata 输出无法解析")
        record = {
            "commit_sha": parts[0],
            "parent_shas": [item for item in parts[1].split(" ") if item],
            "author": {"name": parts[2], "email": parts[3],
                       "date": parts[4]},
            "committer": {"name": parts[5], "email": parts[6],
                          "date": parts[7]},
            "message": parts[8].rstrip("\n"),
            "changed_files": self._changed_files(repo_root, commit_sha),
        }
        diffstat = self._git_bytes(
            repo_root, "git diffstat", "show", "--format=", "--stat",
            "--no-renames", "--no-color", commit_sha)
        record["diffstat"] = self._utf8(diffstat, "git diffstat").rstrip("\n")
        if include_patch:
            patch = self._git_bytes(
                repo_root, "git patch", "show", "--format=", "--patch",
                "--no-ext-diff", "--no-color", "--find-renames", commit_sha)
            if len(patch) > max_patch_bytes:
                raise AdapterError(
                    ERR_OVERSIZE_SOURCE,
                    "commit patch 超过 max_patch_bytes=%d" % max_patch_bytes,
                    {"patch_size": len(patch),
                     "max_patch_bytes": max_patch_bytes,
                     "commit_sha": commit_sha})
            record["patch"] = self._utf8(patch, "git patch")
        return record

    def _head_facts(self, repo_root):
        head = self._resolve_commit(repo_root, "HEAD")
        branch_proc = self._git(repo_root, "symbolic-ref", "--quiet", "--short",
                                "HEAD")
        branch = None
        if branch_proc.returncode == 0:
            branch = self._utf8(branch_proc.stdout,
                                "git symbolic-ref").strip() or None
        return {"head_sha": head, "branch": branch,
                "detached_head": branch is None}

    def read_commit(self, repo_root, commit_revision, *,
                    requested_room_id=None, include_patch=True,
                    expected_repository_identity=None,
                    max_patch_bytes=DEFAULT_MAX_PATCH_BYTES,
                    max_source_bytes=DEFAULT_MAX_SOURCE_BYTES,
                    source_filename=None, sensitivity_hint=None,
                    authority_hint=None, claim_domain_hint=None):
        """只读取得单个 commit 的 identity/metadata/files/diff material。"""
        root = Path(repo_root).resolve()
        if not root.is_dir():
            raise AdapterError(ERR_SOURCE_NOT_FOUND,
                               "repo_root 不存在: %s" % root)
        commit_sha = self._resolve_commit(root, commit_revision)
        identity, meta = self._repo_identity(root)
        self._assert_repository_identity(identity, expected_repository_identity)
        document = {
            "material_contract_version": "EMH_GIT_MATERIAL_V1",
            "material_kind": "GIT_COMMIT",
            "repository_identity": identity,
            "commit": self._commit_record(
                root, commit_sha, include_patch=include_patch,
                max_patch_bytes=max_patch_bytes),
        }
        raw = (canonical_json(document) + "\n").encode("utf-8")
        result = AdapterResult(
            adapter_id=self.adapter_id,
            adapter_version=self.adapter_version,
            source_type="GIT_COMMIT",
            source_ref="git:commit://%s/%s" % (identity, commit_sha),
            source_revision=commit_sha,
            exact_source_bytes=raw,
            source_content_hash=source_bytes_sha256(raw),
            source_metadata={**meta, "material_kind": "GIT_COMMIT",
                             "commit_sha": commit_sha},
            requested_room_id=requested_room_id,
            authority_hint=authority_hint,
            claim_domain_hint=claim_domain_hint,
            sensitivity_hint=sensitivity_hint,
            source_filename=source_filename or (
                "commit-%s.json" % commit_sha[:12]),
        )
        return result.check_size(max_source_bytes).check_supported_encoding()

    def read_history(self, repo_root, *, end_revision, start_revision=None,
                     max_commits=50, include_patches=False,
                     requested_room_id=None,
                     expected_repository_identity=None,
                     max_patch_bytes=DEFAULT_MAX_PATCH_BYTES,
                     max_source_bytes=DEFAULT_MAX_SOURCE_BYTES,
                     source_filename=None, sensitivity_hint=None,
                     authority_hint=None, claim_domain_hint=None):
        """只读取得 bounded commit history；显式 range 超限时拒绝不截断。"""
        if not (isinstance(max_commits, int) and not isinstance(max_commits, bool)
                and 0 < max_commits <= MAX_HISTORY_COMMITS):
            raise AdapterError(
                ERR_INVALID_SOURCE_REF,
                "max_commits 必须为 1..%d" % MAX_HISTORY_COMMITS)
        root = Path(repo_root).resolve()
        if not root.is_dir():
            raise AdapterError(ERR_SOURCE_NOT_FOUND,
                               "repo_root 不存在: %s" % root)
        end_sha = self._resolve_commit(root, end_revision)
        start_sha = (self._resolve_commit(root, start_revision)
                     if start_revision is not None else None)
        revision_range = ("%s..%s" % (start_sha, end_sha)
                          if start_sha else end_sha)
        limit = max_commits + 1 if start_sha else max_commits
        raw_shas = self._git_bytes(
            root, "git bounded history", "rev-list", "--reverse",
            "--topo-order", "--max-count=%d" % limit, revision_range)
        shas = [line for line in self._utf8(
            raw_shas, "git bounded history").splitlines() if line]
        if start_sha and len(shas) > max_commits:
            raise AdapterError(
                ERR_HISTORY_RANGE_EXCEEDED,
                "显式 history range 超过 max_commits=%d" % max_commits,
                {"max_commits": max_commits, "start_sha": start_sha,
                 "end_sha": end_sha})
        identity, meta = self._repo_identity(root)
        self._assert_repository_identity(identity, expected_repository_identity)
        records = [self._commit_record(
            root, sha, include_patch=include_patches,
            max_patch_bytes=max_patch_bytes) for sha in shas]
        document = {
            "material_contract_version": "EMH_GIT_MATERIAL_V1",
            "material_kind": "GIT_HISTORY",
            "repository_identity": identity,
            "range": {"start_exclusive": start_sha, "end_inclusive": end_sha,
                      "max_commits": max_commits},
            "head_facts": self._head_facts(root),
            "commits": records,
        }
        raw = (canonical_json(document) + "\n").encode("utf-8")
        result = AdapterResult(
            adapter_id=self.adapter_id,
            adapter_version=self.adapter_version,
            source_type="GIT_COMMIT",
            source_ref="git:history://%s/%s..%s" % (
                identity, start_sha or "ROOT", end_sha),
            source_revision=end_sha,
            exact_source_bytes=raw,
            source_content_hash=source_bytes_sha256(raw),
            source_metadata={**meta, "material_kind": "GIT_HISTORY",
                             "start_sha": start_sha, "end_sha": end_sha,
                             "commit_count": len(records)},
            requested_room_id=requested_room_id,
            authority_hint=authority_hint,
            claim_domain_hint=claim_domain_hint,
            sensitivity_hint=sensitivity_hint,
            source_filename=source_filename or (
                "history-%s.json" % end_sha[:12]),
        )
        return result.check_size(max_source_bytes).check_supported_encoding()

    def ingest(self, repo_root, commit_revision, relative_path, *,
               requested_room_id, **kw):
        """Git committed file blob -> AdapterResult（统一契约入口）。"""
        return self.read_source(repo_root, commit_revision, relative_path,
                                requested_room_id=requested_room_id, **kw)
