"""Minimal runtime-local Actor-to-Project membership bindings.

The store answers one question only: is this stable Actor bound to this
existing Project? It carries no roles, permissions, Room membership, task
context, or session state.
"""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from runtime.writer_lock import WriterLock

from .actor_registry import normalize_actor_id
from .candidate_store import now_iso
from .paths import run_dir


BINDING_REGISTRY_VERSION = "EMH_ACTOR_PROJECT_BINDINGS_V1"
BINDING_FILENAME = "actor-project-bindings.json"


class ActorProjectBindingError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _normalize_project_id(project_id):
    if (not isinstance(project_id, str) or not project_id.startswith("project:")
            or project_id != project_id.strip() or len(project_id) > 128):
        raise ActorProjectBindingError(
            "INVALID_PROJECT_ID", "project_id must be a bounded project:<name> value")
    return project_id


class ActorProjectBindings:
    def __init__(self, run_dir_path=None, *, config_root=None, lock_root=None):
        self.root = Path(config_root if config_root is not None else
                         (run_dir_path or run_dir()))
        self.path = self.root / BINDING_FILENAME
        self._lock = WriterLock(str(
            Path(lock_root) if lock_root is not None else
            self.root / "actor-project-bindings-lock"))

    def _load(self):
        if not self.path.exists():
            return []
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ActorProjectBindingError(
                "ACTOR_PROJECT_BINDINGS_UNAVAILABLE",
                "actor-project bindings cannot be read") from exc
        bindings = value.get("bindings") if isinstance(value, dict) else None
        if (not isinstance(value, dict)
                or value.get("registry_version") != BINDING_REGISTRY_VERSION
                or not isinstance(bindings, list)):
            raise ActorProjectBindingError(
                "ACTOR_PROJECT_BINDINGS_INVALID",
                "actor-project bindings have an unsupported structure")
        return bindings

    def _write(self, bindings):
        self.root.mkdir(parents=True, exist_ok=True)
        ordered = sorted(bindings, key=lambda item: (
            item["actor_id"], item["project_id"]))
        body = {"registry_version": BINDING_REGISTRY_VERSION,
                "bindings": ordered}
        self._lock.acquire(writer_id="actor-project-bindings-%d" % os.getpid())
        temporary = None
        try:
            with NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="", delete=False,
                    dir=str(self.root), prefix=".actor-project-bindings-",
                    suffix=".tmp") as handle:
                temporary = Path(handle.name)
                json.dump(body, handle, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
            self._lock.release()

    def bind(self, actor_id, project_id):
        actor_id = normalize_actor_id(actor_id)
        project_id = _normalize_project_id(project_id)
        bindings = self._load()
        for item in bindings:
            if (item.get("actor_id") == actor_id
                    and item.get("project_id") == project_id):
                return {"created": False, "binding": dict(item)}
        binding = {"actor_id": actor_id, "project_id": project_id,
                   "bound_at": now_iso()}
        bindings.append(binding)
        self._write(bindings)
        return {"created": True, "binding": dict(binding)}

    def unbind(self, actor_id, project_id):
        actor_id = normalize_actor_id(actor_id)
        project_id = _normalize_project_id(project_id)
        bindings = self._load()
        kept = [item for item in bindings if not (
            item.get("actor_id") == actor_id
            and item.get("project_id") == project_id)]
        removed = len(kept) != len(bindings)
        if removed:
            self._write(kept)
        return {"removed": removed, "actor_id": actor_id,
                "project_id": project_id}

    def check(self, actor_id, project_id):
        actor_id = normalize_actor_id(actor_id)
        project_id = _normalize_project_id(project_id)
        return any(item.get("actor_id") == actor_id
                   and item.get("project_id") == project_id
                   for item in self._load())

    def list_for_actor(self, actor_id):
        actor_id = normalize_actor_id(actor_id)
        return [dict(item) for item in self._load()
                if item.get("actor_id") == actor_id]

    def list_for_project(self, project_id):
        project_id = _normalize_project_id(project_id)
        return [dict(item) for item in self._load()
                if item.get("project_id") == project_id]
