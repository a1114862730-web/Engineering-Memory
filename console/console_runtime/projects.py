"""Project Resolution（第一版机械解析，禁止瞎猜项目）。

解析顺序：
1. 显式 project_id（调用方直接给定）——唯一权威路径；
2. working directory mapping：目录前缀匹配 PROJECT_DIR_MAP（如
   D:\\quant-research-workbench -> project:quant-research-workbench）；
3. project registry（run/project-registry.json，用户/CLI 维护的机械映射表）。

无法确定 -> PROJECT_CONTEXT_REQUIRED（显式错误，绝不猜测）。
"""
import json
import os
from dataclasses import dataclass
from pathlib import Path

from .contracts import PROJECT_CONTEXT_REQUIRED
from .paths import run_dir

# 机械目录映射（第一版显式白名单；新增项目必须显式扩展）
PROJECT_DIR_MAP = {
    "D:\\quant-research-workbench": "project:quant-research-workbench",
}

# query -> project 机械别名（Recall 输入中检测项目；子串匹配，禁止语义猜测）
PROJECT_QUERY_ALIASES = {
    "project:engineering-memory": (
        "emh", "engineering memory", "engineering-memory",
        "本地记忆",
    ),
    "project:quant-research-workbench": ("quant", "量化"),
    "project:sandbox-alpha": ("sandbox", "alpha"),
}

REGISTRY_FILENAME = "project-registry.json"
PROJECT_REGISTRY_VERSION = "EMH_PROJECT_REGISTRY_V1"

SUBMISSION_SCOPE_PROJECT = "PROJECT"
SUBMISSION_SCOPE_GLOBAL_GOVERNANCE = "GLOBAL_GOVERNANCE"
SUBMISSION_SCOPES = frozenset({
    SUBMISSION_SCOPE_PROJECT,
    SUBMISSION_SCOPE_GLOBAL_GOVERNANCE,
})
GLOBAL_GOVERNANCE_RESOLUTION_METHOD = "CANONICAL_GLOBAL_ROOM"


class ProjectResolutionError(ValueError):
    """项目无法机械解析 -> PROJECT_CONTEXT_REQUIRED。"""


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
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    if data.get("registry_version") == PROJECT_REGISTRY_VERSION:
        projects = data.get("projects")
        return projects if isinstance(projects, dict) else {}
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
        wd = str(Path(working_dir).resolve())
        for prefix, pid in PROJECT_DIR_MAP.items():
            if wd == prefix or wd.startswith(prefix + os.sep) or wd.startswith(prefix + "/"):
                return _verified(pid, "working_directory_map", canonical)
        registry = load_registry(run_dir_path)
        for pid, entry in registry.items():
            for d in entry.get("directories", []):
                abs_d = str(Path(d).resolve())
                if wd == abs_d or wd.startswith(abs_d + os.sep):
                    return _verified(pid, "project_registry", canonical)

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


def known_projects(canonical=None):
    """全部已知 project（registry + canonical ACTIVE PROJECT Room 并集）。"""
    projects = {}
    for pid, entry in load_registry().items():
        projects[pid] = {"project_id": pid, "title": entry.get("title", pid),
                         "directories": entry.get("directories", [])}
    if canonical is not None:
        for room in canonical.rooms():
            pid = room.get("project_id")
            if pid and room.get("room_type") == "PROJECT" and pid not in projects:
                projects[pid] = {"project_id": pid,
                                 "title": room.get("title") or pid,
                                 "directories": []}
    return sorted(projects.values(), key=lambda p: p["project_id"])
