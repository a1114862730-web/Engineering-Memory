"""Local operator provisioning within an already admitted workspace.

The caller owns the installation/standalone fence and the candidate lock.
A project is visible before access is granted. An incomplete registration
never grants membership on a retry after a binding could have been revoked.
"""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import stat

from runtime.engine import JournalEngine
from runtime.ids import ulid
from runtime.segments import journal_files

from . import setup
from .actor_project_bindings import ActorProjectBindings, now_iso
from .actor_registry import ActorRegistry, normalize_actor_id
from .projects import ProjectRegistry, validate_project_registration


class CreationError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _checked_file(path):
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1
            or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise CreationError("PROJECT_UNSAFE_FILE")
    return meta.st_size


def _current(roots, engine):
    # Never let a maintenance operation heal or truncate an unrelated tail.
    head = roots.canonical_root / "journal_head.json"
    _checked_file(head)
    checkpoint = engine.checkpoints.latest
    size = sum(_checked_file(path) for path in journal_files(roots.canonical_root))
    if (not checkpoint or checkpoint["event_count"] != engine.head["last_event_sequence"]
            or size != engine.head["byte_offset"]
            or json.loads(head.read_bytes()) != engine.head):
        raise CreationError("PROJECT_JOURNAL_NOT_CURRENT")


def _open(roots, stack, *, writable):
    engine = JournalEngine(str(roots.canonical_root))
    stack.callback(engine.close)
    engine.open(read_only=not writable)
    _current(roots, engine)
    return engine


def _intent(entry, actor_id):
    identity = [entry["project_id"], entry["title"],
                os.path.normcase(entry["directories"][0]), actor_id]
    raw = json.dumps(identity, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _plan(roots, engine, projects, actors, members, project_id, title, directory, actor_id):
    for path in (actors.path, members.path, projects.path):
        _checked_file(path)
    if not setup._validate_registries(roots.config_root):
        raise CreationError("PROJECT_REGISTRIES_INCOMPLETE")
    actor = actors._load().get(actor_id)
    if not actor or actor.get("onboarding_status") != "ENABLED":
        raise CreationError("PROJECT_ENABLED_ACTOR_REQUIRED")
    catalog = projects.load_for_registration()
    rooms = list(engine.state.room_entities().values())
    entry = validate_project_registration(
        catalog, project_id=project_id, title=title, directory=directory, rooms=rooms)
    path = Path(entry["directories"][0])
    for root in (roots.config_root, roots.run_root, roots.data_root, roots.install_root,
                 roots.resource_root):
        root = root.resolve()
        if path.is_relative_to(root) or root.is_relative_to(path):
            raise CreationError("PROJECT_STATE_PATH_CONFLICT")
    assigned = [b["actor_id"] for b in members._load() if b["project_id"] == project_id]
    matching = [r for r in rooms if r.get("project_id") == project_id
                and r["room_type"] == "PROJECT"]
    if not matching:
        if project_id in catalog or assigned:
            raise CreationError("PROJECT_ORPHANED_REGISTRATION")
        return catalog, entry, None, "READY"
    if (len(matching) != 1 or matching[0]["status"] != "ACTIVE"
            or matching[0].get("default_detail_search") is not True):
        raise CreationError("PROJECT_ROOM_CONFLICT")
    room = matching[0]
    if project_id in catalog:
        if actor_id not in assigned:
            # A completed registration with no membership is indistinguishable
            # from a later revocation. Only explicit bind-actor may grant it.
            raise CreationError("PROJECT_EXPLICIT_BIND_REQUIRED")
        return catalog, entry, room, "EXISTS"
    if (assigned or room["title"] != title or
            (room.get("extensions") or {}).get("local_creation_v1") != _intent(entry, actor_id)):
        raise CreationError("PROJECT_ROOM_CONFLICT")
    return catalog, entry, room, "RESUME_REGISTRATION"


def _result(status, project_id, actor_id, room, engine):
    return {"status": status, "project_id": project_id, "actor_id": actor_id,
            "room_id": room["room_id"] if room else None,
            "canonical_revision": engine.canonical_revision(),
            "backup_format": "EMH_STANDALONE_BACKUP_V2",
            "restore_requires_directory_map": True,
            "bound": status in ("CREATED", "EXISTS")}


def create_project(roots, *, project_id, title, directory, actor_id, apply):
    """Preview by default. Only the explicitly admitted local CLI may apply."""
    actor_id = normalize_actor_id(actor_id)
    projects = ProjectRegistry(roots.config_root, lock_root=roots.lock_path("project-registry"))
    actors = ActorRegistry(roots.run_root, config_root=roots.config_root,
                           lock_root=roots.lock_path("actor-registry"))
    members = ActorProjectBindings(roots.run_root, config_root=roots.config_root,
                                   lock_root=roots.lock_path("actor-project-bindings"))
    args = projects, actors, members, project_id, title, directory, actor_id
    with ExitStack() as reading:
        reader = _open(roots, reading, writable=False)
        _, _, room, status = _plan(roots, reader, *args)
        if apply is not True or status == "EXISTS":
            return _result(status, project_id, actor_id, room, reader)
        revision = reader.canonical_revision()

    with ExitStack() as stack:
        engine = _open(roots, stack, writable=True)
        for owner in (projects, actors, members):
            owner._acquire_lock()
            stack.callback(owner._lock.release)
        catalog, entry, room, locked_status = _plan(roots, engine, *args)
        if revision != engine.canonical_revision() or locked_status != status:
            raise CreationError("PROJECT_PREVIEW_CHANGED")
        try:
            if room is None:
                room = setup._project_room(project_id, "ROOM-" + ulid())
                room.update(title=title, description="Local project registration",
                            extensions={"local_creation_v1": _intent(entry, actor_id)})
                setup.append_project_room(engine, room, actor_id)
            _current(roots, engine)
            setup._ensure_derived(roots)
            if not setup._derived_current(roots):
                raise CreationError("PROJECT_PROJECTION_NOT_CURRENT")
            projects.register_locked(catalog, entry)
            # Grant last, under the same binding lock used by bind/unbind.
            bindings = members._load()
            if any(b["project_id"] == project_id for b in bindings):
                raise CreationError("PROJECT_MEMBERSHIP_CHANGED")
            bindings.append({"actor_id": actor_id, "project_id": project_id,
                             "bound_at": now_iso()})
            members._write_locked(bindings)
            with ExitStack() as verification:
                persisted = _open(roots, verification, writable=False)
                _, _, actual, result = _plan(roots, persisted, *args)
                # State materialization includes the engine-computed entity digest.
                expected = engine.state.room_entities()[room["room_id"]]
                if (result != "EXISTS" or actual != expected
                        or persisted.canonical_revision() != engine.canonical_revision()):
                    raise CreationError("PROJECT_READBACK_FAILED")
                return _result("CREATED", project_id, actor_id, actual, persisted)
        except Exception as exc:
            raise CreationError("PROJECT_CREATION_RECONCILE_REQUIRED") from exc
