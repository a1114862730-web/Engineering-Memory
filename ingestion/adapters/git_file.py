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
                       ERR_OVERSIZE_SOURCE, ERR_SOURCE_NOT_FOUND,
                       ERR_UNSUPPORTED_OBJECT_TYPE)
from ..envelope import source_bytes_sha256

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


class _SanitizedRemote:
    """sanitize 结果：URL（可作 identity）或本地路径（改用 repo logical name）。"""

    __slots__ = ("url", "had_credential", "is_url")

    def __init__(self, url, had_credential):
        self.url = url
        self.had_credential = had_credential
        self.is_url = bool(url) and bool(_URL_SCHEME.match(url))


def sanitize_remote_url(url):
    """sanitize credential-bearing remote URL。

    返回 _SanitizedRemote：剥离 userinfo；非 URL（本地路径 remote）返回
    url=None 标记（调用方改用 repo logical name，§7/§8 不得持久化本机
    绝对路径）。
    """
    if not isinstance(url, str) or not url.strip():
        return _SanitizedRemote(None, False)
    stripped = url.strip()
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
                timeout=self._timeout, shell=False)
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

    def ingest(self, repo_root, commit_revision, relative_path, *,
               requested_room_id, **kw):
        """Git committed file blob -> AdapterResult（统一契约入口）。"""
        return self.read_source(repo_root, commit_revision, relative_path,
                                requested_room_id=requested_room_id, **kw)
