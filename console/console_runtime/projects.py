"""Project Resolution（第一版机械解析，禁止瞎猜项目）。

解析顺序：
1. 显式 project_id（调用方直接给定）——唯一权威路径；
2. project registry（run/project-registry.json，用户/CLI 维护的机械映射表）。

无法确定 -> PROJECT_CONTEXT_REQUIRED（显式错误，绝不猜测）。
"""
import json
import os
import re
import stat
import subprocess
import time
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from runtime.writer_lock import WriterAlreadyActiveError, WriterLock

from .contracts import PROJECT_CONTEXT_REQUIRED
from .gateway_contracts import sanitize_remote
from .paths import run_dir

# 兼容名称供现有调用方读取。产品源码不携带开发机路径；
# working-directory 解析的唯一外部来源是 Project Registry。
PROJECT_DIR_MAP = {}

# Built-in aliases are limited to the schema's synthetic compatibility project.
# Real product identities and their aliases come from the external Project
# Registry or Canonical project titles; source code never owns those identities.
_BUILTIN_PROJECT_QUERY_ALIASES = {
    "project:sandbox-alpha": ("sandbox", "alpha"),
}
_EXTERNAL_PROJECT_QUERY_ALIASES = ContextVar(
    "emh_external_project_query_aliases", default={})


def _title_aliases(entry):
    aliases = set()
    if isinstance(entry, dict):
        title = entry.get("title")
        if isinstance(title, str) and title.strip():
            normalized = " ".join(title.casefold().replace("-", " ").split())
            aliases.update({normalized, normalized.replace(" ", "-")})
            words = [word for word in normalized.split() if word]
            if len(words) > 1:
                aliases.add("".join(word[0] for word in words))
            # Product-name vocabulary is compatibility metadata; the Registry
            # still supplies the authoritative project identity.
            if "engineering memory" in normalized:
                aliases.update({"emh", "engineering memory hub", "本地记忆"})
            if "quant" in words:
                aliases.add("量化")
        configured = entry.get("aliases")
        if isinstance(configured, list):
            aliases.update(
                value.casefold() for value in configured
                if isinstance(value, str) and value.strip())
    return tuple(sorted(aliases))


def _set_external_query_aliases(projects):
    aliases = {}
    if isinstance(projects, dict):
        for project_id, entry in projects.items():
            if isinstance(project_id, str) and project_id.startswith("project:"):
                values = _title_aliases(entry)
                if values:
                    aliases[project_id] = values
    _EXTERNAL_PROJECT_QUERY_ALIASES.set(aliases)


class _ProjectQueryAliasView(Mapping):
    def _snapshot(self):
        return {
            **_BUILTIN_PROJECT_QUERY_ALIASES,
            **_EXTERNAL_PROJECT_QUERY_ALIASES.get(),
        }

    def __iter__(self):
        return iter(self._snapshot())

    def __getitem__(self, project_id):
        return self._snapshot()[project_id]

    def __len__(self):
        return len(self._snapshot())

    def get(self, project_id, default=None):
        return self._snapshot().get(project_id, default)


PROJECT_QUERY_ALIASES = _ProjectQueryAliasView()

REGISTRY_FILENAME = "project-registry.json"
PROJECT_REGISTRY_VERSION = "EMH_PROJECT_REGISTRY_V1"
_LOCK_TIMEOUT_SECONDS = 10.0

SUBMISSION_SCOPE_PROJECT = "PROJECT"
SUBMISSION_SCOPE_GLOBAL_GOVERNANCE = "GLOBAL_GOVERNANCE"
SUBMISSION_SCOPES = frozenset({
    SUBMISSION_SCOPE_PROJECT,
    SUBMISSION_SCOPE_GLOBAL_GOVERNANCE,
})
GLOBAL_GOVERNANCE_RESOLUTION_METHOD = "CANONICAL_GLOBAL_ROOM"


class ProjectResolutionError(ValueError):
    """项目无法机械解析 -> PROJECT_CONTEXT_REQUIRED。"""


class ProjectRegistryError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ProjectRegistry:
    """Owner for the explicit Project Registry with atomic idempotent create."""

    def __init__(self, config_root, *, lock_root):
        self.root = Path(config_root)
        self.path = self.root / REGISTRY_FILENAME
        self._lock = WriterLock(str(Path(lock_root)))

    def _load(self):
        if not self.path.exists():
            return {}
        try:
            body = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ProjectRegistryError(
                "PROJECT_REGISTRY_UNAVAILABLE",
                "project registry cannot be read") from exc
        if (not isinstance(body, dict)
                or body.get("registry_version") != PROJECT_REGISTRY_VERSION
                or not isinstance(body.get("projects"), dict)):
            raise ProjectRegistryError(
                "PROJECT_REGISTRY_INVALID",
                "project registry has an unsupported structure")
        return body["projects"]

    def _acquire_lock(self):
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                self._lock.acquire(
                    writer_id="project-registry-%d" % os.getpid())
                return
            except WriterAlreadyActiveError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    def _write_locked(self, projects):
        self.root.mkdir(parents=True, exist_ok=True)
        body = {
            "registry_version": PROJECT_REGISTRY_VERSION,
            "projects": {key: projects[key] for key in sorted(projects)},
        }
        temporary = None
        try:
            with NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="", delete=False,
                    dir=str(self.root), prefix=".project-registry-",
                    suffix=".tmp") as handle:
                temporary = Path(handle.name)
                json.dump(body, handle, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            if self._load() != projects:
                raise ProjectRegistryError(
                    "PROJECT_REGISTRY_POSTCONDITION_FAILED",
                    "project registry persistence postcondition failed")
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def _write_transaction(self, operation):
        self._acquire_lock()
        try:
            projects = self._load()
            result, changed = operation(projects)
            if changed:
                self._write_locked(projects)
            return result
        finally:
            self._lock.release()

    def load_for_registration(self, *, archived=False):
        """Read a writable V1 snapshot. The forgiving discovery reader is read-only."""
        def unique(pairs):
            result = dict(pairs)
            if len(pairs) != len(result):
                raise ValueError("duplicate registry key")
            return result

        try:
            try:
                _plain_registration_path(self.path, file=True)
            except FileNotFoundError:
                # Only a missing file can be created. Broken links fail lstat checks.
                return {}
            body = json.loads(self.path.read_text(encoding="utf-8"), object_pairs_hook=unique)
        except (OSError, ValueError, RecursionError) as exc:
            raise ProjectRegistryError("PROJECT_REGISTRY_INVALID",
                                       "project registry cannot be safely read") from exc
        if (not isinstance(body, dict) or set(body) != {"registry_version", "projects"}
                or body.get("registry_version") != PROJECT_REGISTRY_VERSION
                or not isinstance(body["projects"], dict)):
            raise ProjectRegistryError("PROJECT_REGISTRY_INVALID",
                                       "registration requires a V1 project registry")
        for pid, entry in body["projects"].items():
            _check_registration_entry(pid, entry, archived=archived)
        return body["projects"]

    def register_locked(self, projects, entry):
        """Publish one validated mapping under the caller's onboarding locks."""
        if not self._lock.held:
            raise ProjectRegistryError("PROJECT_REGISTRY_LOCK_REQUIRED",
                                       "registration requires the project registry lock")
        if self.load_for_registration() != projects:
            raise ProjectRegistryError("PROJECT_REGISTRY_CHANGED",
                                       "project registry changed since preview")
        pid = entry["project_id"]
        _check_registration_entry(pid, entry)
        if len(entry["directories"]) != 1:
            raise ProjectRegistryError("INVALID_PROJECT_DIRECTORY",
                                       "registration requires exactly one directory")
        _check_registration_directory(projects, pid, entry["directories"][0])
        if pid in projects:
            _require_same_registration(projects[pid], entry)
            return False
        self._write_locked({**projects, pid: entry})
        return True

    def register(self, project_id, *, title=None, directories=()):
        if not isinstance(project_id, str) or not project_id.startswith("project:"):
            raise ProjectRegistryError(
                "INVALID_PROJECT_ID", "project_id must start with project:")
        title = project_id if title is None else str(title).strip()
        if not title:
            raise ProjectRegistryError(
                "INVALID_PROJECT_TITLE", "project title is required")
        directories = list(directories)
        if any(not isinstance(item, str) or not item for item in directories):
            raise ProjectRegistryError(
                "INVALID_PROJECT_DIRECTORY", "project directories are invalid")
        expected = {
            "project_id": project_id,
            "title": title,
            "directories": directories,
        }
        def operation(projects):
            existing = projects.get(project_id)
            if existing is not None:
                if existing != expected:
                    raise ProjectRegistryError(
                        "PROJECT_IDENTITY_CONFLICT",
                        "project registry identity conflicts with setup input")
                return {"created": False, "project": dict(existing)}, False
            if projects:
                raise ProjectRegistryError(
                    "PROJECT_IDENTITY_CONFLICT",
                    "state genesis registry already owns another project")
            projects[project_id] = expected
            return {"created": True, "project": dict(expected)}, True

        return self._write_transaction(operation)

    def show(self, project_id):
        value = self._load().get(project_id)
        return None if value is None else dict(value)


@dataclass(frozen=True)
class ResolvedRoomBinding:
    """System-resolved target Room capability; never accepts caller Room IDs."""

    project_id: str
    room_id: str
    authority_scope: str
    resolution_method: str


def resolve_global_governance_binding(project_id, *, canonical,
                                      run_dir_path=None):
    """Bind a verified project Receipt to the one Canonical GLOBAL Room."""
    project = resolve_project(
        project_id, canonical=canonical, run_dir_path=run_dir_path)
    if not project["verified"]:
        raise ProjectResolutionError("PROJECT_CONTEXT_REQUIRED")
    room = canonical.global_room()
    if (room is None
            or room.get("room_type") != "GLOBAL"
            or room.get("status") != "ALWAYS"
            or room.get("project_id") is not None
            or room.get("authority_scope") != "GLOBAL"):
        raise ProjectResolutionError("GLOBAL_ROOM_BINDING_FAILED")
    binding = ResolvedRoomBinding(
        project_id=project["project_id"],
        room_id=room["room_id"],
        authority_scope="GLOBAL",
        resolution_method=GLOBAL_GOVERNANCE_RESOLUTION_METHOD,
    )
    return project, room, binding


def load_registry(run_dir_path=None):
    """Load PROJECT_REGISTRY_V1, accepting the pre-versioned map read-only."""
    path = Path(run_dir_path or run_dir()) / REGISTRY_FILENAME
    if not path.exists():
        _set_external_query_aliases({})
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _set_external_query_aliases({})
        return {}
    if not isinstance(data, dict):
        _set_external_query_aliases({})
        return {}
    if data.get("registry_version") == PROJECT_REGISTRY_VERSION:
        projects = data.get("projects")
        projects = projects if isinstance(projects, dict) else {}
        _set_external_query_aliases(projects)
        return projects
    _set_external_query_aliases(data)
    return data


def resolve_project(project_id=None, working_dir=None, canonical=None,
                    run_dir_path=None):
    """机械解析 project_id。

    canonical: CanonicalSession（可选）——校验 project 存在且为 ACTIVE PROJECT
    Room；不存在时仍返回解析结果但带 verified=False。
    返回 {"project_id", "method", "verified"}；无法解析抛 ProjectResolutionError。
    """
    if project_id is not None:
        if not isinstance(project_id, str) or not project_id.startswith("project:"):
            raise ProjectResolutionError("project_id 必须形如 project:<name>: %r"
                                         % (project_id,))
        return _verified(project_id, "explicit_project_id", canonical)

    if working_dir is not None:
        if not isinstance(working_dir, str) or not working_dir.strip():
            raise ProjectResolutionError("WORKING_DIRECTORY_INVALID")
        matches = []
        project_ids = {
            *PROJECT_DIR_MAP.values(), *load_registry(run_dir_path).keys()}
        for pid in sorted(project_ids):
            try:
                binding = validate_project_worktree(
                    pid, working_dir=working_dir,
                    run_dir_path=run_dir_path)
            except ProjectResolutionError:
                continue
            matches.append((pid, binding["resolution_method"]))
        if len(matches) == 1:
            return _verified(matches[0][0], matches[0][1], canonical)
        if len(matches) > 1:
            raise ProjectResolutionError(
                "%s: working directory matches multiple registered "
                "repositories" % PROJECT_CONTEXT_REQUIRED)
        # Preserve registered non-Git workspace discovery.  A registered Git
        # root never falls back to path-prefix authority, so a nested foreign
        # repository or invalid linked worktree still fails closed.
        wd = _normalized_path(working_dir)
        prefix_matches = []
        registry = load_registry(run_dir_path)
        for pid in sorted(project_ids):
            for directory in project_directories(pid, run_dir_path):
                root = Path(directory).resolve()
                if (root / ".git").exists():
                    continue
                normalized_root = _normalized_path(root)
                boundary = normalized_root.rstrip("\\/") + os.sep
                if wd == normalized_root or wd.startswith(boundary):
                    registry_dirs = registry.get(pid, {}).get("directories") or []
                    method = ("project_registry" if directory in registry_dirs
                              else "working_directory_map")
                    prefix_matches.append(
                        (len(normalized_root), pid, method))
        if prefix_matches:
            longest = max(item[0] for item in prefix_matches)
            winners = {(pid, method) for length, pid, method in prefix_matches
                       if length == longest}
            if len({pid for pid, _method in winners}) == 1:
                pid, method = sorted(winners)[0]
                return _verified(pid, method, canonical)
            raise ProjectResolutionError(
                "%s: working directory matches multiple registered "
                "directories" % PROJECT_CONTEXT_REQUIRED)

    raise ProjectResolutionError(
        "%s: 无法机械解析项目（显式 project_id 或已知目录映射均不可用）"
        % PROJECT_CONTEXT_REQUIRED)


def _verified(project_id, method, canonical):
    verified = False
    room_count = 0
    if canonical is not None:
        active = canonical.active_project_room(project_id)
        room_count = 1 if active is not None else 0
        verified = active is not None
    return {"project_id": project_id, "method": method, "verified": verified,
            "canonical_room_count": room_count}


def project_directories(project_id, run_dir_path=None):
    """Return explicit filesystem roots for one project; never infer new roots."""
    roots = {prefix for prefix, pid in PROJECT_DIR_MAP.items()
             if pid == project_id}
    entry = load_registry(run_dir_path).get(project_id) or {}
    for directory in entry.get("directories") or []:
        if isinstance(directory, str) and directory:
            roots.add(directory)
    return sorted(roots, key=str.casefold)


def _normalized_path(path):
    return os.path.normcase(str(Path(path).resolve()))


def _git(path, *args):
    try:
        result = subprocess.run(
            ["git", "-C", str(path), *args], check=False,
            capture_output=True, text=True, shell=False, timeout=10,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProjectResolutionError("GIT_WORKTREE_PROBE_UNAVAILABLE") from exc
    if result.returncode != 0:
        raise ProjectResolutionError("GIT_WORKTREE_PROBE_FAILED")
    return result.stdout.strip()


def _registered_repository(project_id, run_dir_path=None):
    roots_by_path = {}
    for directory in project_directories(project_id, run_dir_path):
        path = Path(directory).resolve()
        if not path.is_dir() or not (path / ".git").exists():
            continue
        try:
            top = Path(_git(path, "rev-parse", "--show-toplevel")).resolve()
            common = Path(_git(
                path, "rev-parse", "--path-format=absolute",
                "--git-common-dir")).resolve()
        except ProjectResolutionError:
            continue
        if _normalized_path(top) != _normalized_path(path):
            continue
        roots_by_path[_normalized_path(top)] = {
            "root": top, "common_dir": common}
    roots = list(roots_by_path.values())
    if not roots:
        raise ProjectResolutionError("PROJECT_GIT_ROOT_UNAVAILABLE")
    common_dirs = {_normalized_path(item["common_dir"]) for item in roots}
    if len(common_dirs) != 1:
        raise ProjectResolutionError("PROJECT_REPOSITORY_IDENTITY_AMBIGUOUS")
    return roots, roots[0]["common_dir"]


def _worktree_entries(repository_root):
    output = _git(repository_root, "-c", "core.quotePath=false",
                  "worktree", "list", "--porcelain")
    entries = []
    entry = None
    for line in output.splitlines() + [""]:
        if not line:
            if entry is not None:
                entries.append(entry)
                entry = None
            continue
        if line.startswith("worktree "):
            if entry is not None:
                entries.append(entry)
            entry = {"path": line[len("worktree "):], "prunable": False}
        elif entry is not None and (
                line == "prunable" or line.startswith("prunable ")):
            entry["prunable"] = True
    return entries


def validate_project_worktree(project_id, *, working_dir=None,
                              run_dir_path=None):
    """Resolve one concrete worktree through registered repository identity.

    The caller path is only a locator.  Membership comes from the registered
    Project root, equal Git common-dir identity, and the repository's live
    ``git worktree list`` entry.  No worktree lifecycle state is persisted.
    """
    registered, registered_common = _registered_repository(
        project_id, run_dir_path)
    if working_dir is None:
        if len(registered) != 1:
            raise ProjectResolutionError("PROJECT_GIT_ROOT_NOT_UNIQUE")
        candidate = registered[0]["root"]
    else:
        if not isinstance(working_dir, str) or not working_dir.strip():
            raise ProjectResolutionError("WORKING_DIRECTORY_INVALID")
        locator = Path(working_dir).resolve()
        if not locator.is_dir():
            raise ProjectResolutionError("WORKING_DIRECTORY_NOT_FOUND")
        candidate = Path(_git(
            locator, "rev-parse", "--show-toplevel")).resolve()
        try:
            locator.relative_to(candidate)
        except ValueError as exc:
            raise ProjectResolutionError(
                "WORKING_DIRECTORY_OUTSIDE_WORKTREE") from exc

    selected_common = Path(_git(
        candidate, "rev-parse", "--path-format=absolute",
        "--git-common-dir")).resolve()
    if _normalized_path(selected_common) != _normalized_path(registered_common):
        raise ProjectResolutionError("PROJECT_REPOSITORY_IDENTITY_MISMATCH")

    entries = _worktree_entries(registered[0]["root"])
    selected_key = _normalized_path(candidate)
    matches = [entry for entry in entries
               if _normalized_path(entry["path"]) == selected_key]
    if len(matches) != 1:
        raise ProjectResolutionError("GIT_WORKTREE_MEMBERSHIP_NOT_PROVEN")
    if matches[0]["prunable"]:
        raise ProjectResolutionError("GIT_WORKTREE_PRUNABLE")
    if _git(candidate, "rev-parse", "--is-inside-work-tree").lower() != "true":
        raise ProjectResolutionError("GIT_WORKTREE_INVALID")

    registered_keys = {
        _normalized_path(item["root"]) for item in registered}
    if selected_key in registered_keys:
        registry_entry = load_registry(run_dir_path).get(project_id) or {}
        registry_keys = {
            _normalized_path(path)
            for path in registry_entry.get("directories") or []
            if isinstance(path, str) and path
        }
        method = ("project_registry" if selected_key in registry_keys
                  else "working_directory_map")
    else:
        method = "project_repository_identity"
    return {
        "project_id": project_id,
        "root": candidate,
        "common_dir": selected_common,
        "registered_root": registered[0]["root"],
        "resolution_method": method,
    }


def _plain_registration_path(path, *, file=False):
    """Check each existing component before resolving it, including Windows junctions."""
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("linked path")
        if file and part == path:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("aliased registry file")
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("directory required")


def _valid_id(pid):
    return (isinstance(pid, str)
            and re.fullmatch(r"project:[a-z0-9][a-z0-9._-]{0,119}", pid) is not None
            and sanitize_remote(pid) == pid)


def _valid_title(title):
    return (isinstance(title, str) and 0 < len(title) <= 128
            and title == title.strip() and title.isprintable() and title.strip(" -")
            and not any(char in title for char in "/\\")
            and sanitize_remote(title) == title)


def _valid_directory(value):
    if not isinstance(value, str) or not value.isprintable() or not value.strip():
        return False
    path = Path(value)
    return (path.is_absolute() and path != path.parent and ".." not in path.parts
            and not path.as_posix().startswith("//") and not path.is_reserved()
            and not any(part.endswith((" ", ".")) or ":" in part or "\\" in part
                        for part in path.parts[1:]))


def archived_directory(value):
    """Validate a historical absolute path lexically, even on a different OS."""
    from pathlib import PurePosixPath, PureWindowsPath
    if not isinstance(value, str) or not value.isprintable() or not value.strip():
        return False
    path = PurePosixPath(value) if value.startswith("/") else PureWindowsPath(value)
    return (path.is_absolute() and path != path.parent and not path.as_posix().startswith("//")
            and ".." not in path.parts and not any(part.endswith((" ", ".")) or ":" in part
            or "\\" in part for part in path.parts[1:]))


def _check_registration_entry(pid, entry, *, archived=False):
    valid_path = archived_directory if archived else _valid_directory
    # setup init predates the lower-case registration grammar. Only accept
    # its exact unmapped record here, never relax live project creation.
    legacy = (archived and isinstance(pid, str) and pid.startswith("project:")
              and entry == {"project_id": pid, "title": pid, "directories": []})
    if (not (legacy or _valid_id(pid)) or not isinstance(entry, dict)
            or set(entry) - {"project_id", "title", "directories", "aliases"}
            or entry.get("project_id", pid) != pid or not _valid_title(entry.get("title"))
            or not isinstance(entry.get("directories"), list)
            or not all(valid_path(value) for value in entry["directories"])
            or not isinstance(entry.get("aliases", []), list)
            or not all(_valid_title(alias) for alias in entry.get("aliases", []))):
        raise ProjectRegistryError("PROJECT_REGISTRY_INVALID",
                                   "project registry contains an invalid entry")


def _require_same_registration(existing, expected):
    if (existing["title"] != expected["title"]
            or not any(_normalized_path(root) == _normalized_path(expected["directories"][0])
                       for root in existing["directories"])):
        raise ProjectRegistryError("PROJECT_IDENTITY_CONFLICT",
                                   "registration cannot rename or relocate a project")


def _registration_repository(root):
    """Only Git roots that discovery can subsequently verify are registrable."""
    marker = root / ".git"
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
        raise ValueError("invalid Git marker")
    key = _normalized_path(root)
    if (_normalized_path(_git(root, "rev-parse", "--show-toplevel")) != key
            or _git(root, "rev-parse", "--is-inside-work-tree") != "true"
            or sum(not row["prunable"] and _normalized_path(row["path"]) == key
                   for row in _worktree_entries(root)) != 1):
        raise ValueError("unverified Git working directory")
    return _normalized_path(_git(root, "rev-parse", "--path-format=absolute",
                                 "--git-common-dir"))


def _check_registration_directory(projects, project_id, directory):
    if not _valid_directory(directory):
        raise ProjectRegistryError("INVALID_PROJECT_DIRECTORY",
                                   "an absolute local project directory is required")
    try:
        target = Path(directory)
        _plain_registration_path(target)
        target = target.resolve(strict=True)
        repository = _registration_repository(target)
        if not repository and any(os.path.lexists(p / ".git") for p in target.parents):
            raise ValueError("project directory must be a repository root")
        for pid, row in projects.items():
            if pid == project_id:
                continue
            for value in row["directories"]:
                root = Path(value).resolve()
                if (root.is_relative_to(target) or target.is_relative_to(root)
                        or (repository and repository == _registration_repository(root))):
                    raise ProjectRegistryError("PROJECT_DIRECTORY_IDENTITY_CONFLICT",
                                               "directory or repository already registered")
        return str(target)
    except ProjectRegistryError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise ProjectRegistryError("INVALID_PROJECT_DIRECTORY",
                                   "project directory could not be verified") from exc


def plan_project_remap(projects, mappings, *, protected, stack):
    """Replace all supplied paths together. Old paths are data, never filesystem inputs."""
    targets = {}
    for pair in mappings:
        pid, sep, path = pair.partition("=")
        if not sep or pid not in projects or pid in targets or not _valid_directory(path):
            raise ProjectRegistryError("PROJECT_REMAP_INVALID",
                                       "supply each known project and absolute directory once")
        targets[pid] = path
    if not targets or any(row["directories"] and pid not in targets
                          for pid, row in projects.items()):
        raise ProjectRegistryError("PROJECT_REMAP_INCOMPLETE",
                                   "include every project with an existing mapping")
    if any(len(row["directories"]) > 1 for row in projects.values()):
        raise ProjectRegistryError("PROJECT_REMAP_MULTIPLE_DIRECTORIES",
                                   "cannot silently discard additional project directories")

    reserved = [Path(path).resolve() for path in protected]
    checked, identities = {}, {}
    for pid, value in targets.items():
        target = Path(value)
        _plain_registration_path(target)
        if os.name == "nt":
            # Hold ordinary project locations against rename, without requiring
            # the restrictive ACL used by the separate EMH control root.
            import win32file
            for part in (*reversed(target.parents), target):
                handle = win32file.CreateFile(str(part), 0x81, 3, None, 3,
                                              0x02000000 | 0x00200000, None)
                stack.callback(handle.Close)
                _plain_registration_path(part)
        target = target.resolve(strict=True)
        if (any(target.is_relative_to(p) or p.is_relative_to(target) for p in reserved)
                or any(".emh-partial" in p.name.casefold()
                       or os.path.lexists(p / "config/project-registry.json")
                       or os.path.lexists(p / "data/canonical-main/events.jsonl")
                       or (os.path.lexists(p / "manifest.json") and os.path.lexists(p / "state"))
                       for p in (target, *target.parents))):
            raise ProjectRegistryError("PROJECT_STATE_PATH_CONFLICT",
                                       "workspace or backup is not a project directory")
        # Check only the new paths. Never resolve a detached old path, even
        # when two projects exchange directories in one operation.
        directory = _check_registration_directory(checked, pid, str(target))
        info = target.stat()
        identity = info.st_dev, info.st_ino
        if identity in identities.values():
            raise ProjectRegistryError("PROJECT_DIRECTORY_IDENTITY_CONFLICT",
                                       "directory already mapped")
        identities[pid] = identity
        checked[pid] = dict(projects[pid], directories=[directory])
    return {**projects, **checked}, identities


def validate_project_registration(projects, *, project_id, title, directory, rooms):
    """Plan a single local mapping without changing discovery, rooms or permissions."""
    if not _valid_id(project_id):
        raise ProjectRegistryError("INVALID_PROJECT_ID", "invalid project identifier")
    if not _valid_title(title):
        raise ProjectRegistryError("INVALID_PROJECT_TITLE", "invalid project title")
    by_id = {}
    for room in rooms:
        if room.get("room_type") == "PROJECT":
            by_id.setdefault(room.get("project_id"), []).append(room)
    for pid, row in projects.items():
        _check_registration_entry(pid, row)
        if pid not in by_id:
            raise ProjectRegistryError("PROJECT_REGISTRY_DANGLING",
                                       "registered project has no canonical project room")
    matches = by_id.get(project_id, [])
    if matches and (len(matches) != 1
                    or (project_id not in projects and matches[0].get("title") != title)
                    or matches[0].get("status") != "ACTIVE"
                    or matches[0].get("default_detail_search") is not True):
        raise ProjectRegistryError("PROJECT_IDENTITY_CONFLICT",
                                   "canonical project identity does not match")

    # Discovery matches aliases as substrings. Preserve both the new title's
    # resolution and every existing title's resolution after registration.
    aliases = set(_title_aliases({"title": title}))
    if not any(a in title.lower() for a in aliases):
        raise ProjectRegistryError("INVALID_PROJECT_TITLE", "title is not discoverable")
    names = [(pid, room) for pid, group in by_id.items() for room in group]
    names.extend((pid, {"aliases": list(values)})
                 for pid, values in _BUILTIN_PROJECT_QUERY_ALIASES.items() if pid not in projects)
    for pid, other in [*projects.items(), *names]:
        if pid == project_id:
            continue
        existing = set(_title_aliases(other))
        if (aliases & existing or any(a in title.casefold() for a in existing)
                or any(a in other.get("title", "").casefold() for a in aliases)):
            raise ProjectRegistryError("PROJECT_TITLE_CONFLICT",
                                       "title conflicts with a project name or alias")
    directory = _check_registration_directory(
        projects, project_id, str(directory) if isinstance(directory, Path) else directory)
    entry = {"project_id": project_id, "title": title, "directories": [directory]}
    if project_id in projects:
        _require_same_registration(projects[project_id], entry)
    return entry


def detect_project_from_query(query):
    """query -> project_id 机械检测（别名子串匹配，全排序 deterministic）。

    命中多个项目 -> ProjectResolutionError（多义，禁止猜测）；无命中 -> None
    （调用方回退显式 project_id 或 PROJECT_CONTEXT_REQUIRED）。
    """
    if not isinstance(query, str) or not query.strip():
        return None
    q = query.strip().lower()
    hits = []
    for pid in sorted(PROJECT_QUERY_ALIASES):
        if any(a.lower() in q for a in PROJECT_QUERY_ALIASES[pid]):
            hits.append(pid)
    if len(hits) > 1:
        raise ProjectResolutionError(
            "%s: query 命中多个项目（%s），请显式指定 project_id"
            % (PROJECT_CONTEXT_REQUIRED, ", ".join(hits)))
    return hits[0] if hits else None


def known_projects(canonical=None, *, run_dir_path=None):
    """全部已知 project（registry + canonical ACTIVE PROJECT Room 并集）。"""
    projects = {}
    for pid, entry in load_registry(run_dir_path).items():
        projects[pid] = {"project_id": pid, "title": entry.get("title", pid),
                         "directories": entry.get("directories", [])}
    if canonical is not None:
        for room in canonical.rooms():
            pid = room.get("project_id")
            if pid and room.get("room_type") == "PROJECT" and pid not in projects:
                projects[pid] = {"project_id": pid,
                                 "title": room.get("title") or pid,
                                 "directories": []}
    _set_external_query_aliases(projects)
    return sorted(projects.values(), key=lambda p: p["project_id"])
