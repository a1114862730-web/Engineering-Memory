"""Offline copy and recovery for a single-owner standalone workspace.

Only use owner-controlled backups. The inventory detects damage, not a forged
archive. Neither restoring nor verifying grants write authority or switches clients.
"""
from contextlib import ExitStack, closing
import errno
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat

from ingestion.evidence_store import EvidenceError, EvidenceStore
from ingestion.ids import ING_ID_RE
from ingestion.receipt import load_envelope, load_receipt
from ingestion.registry import IngestionRegistry
from runtime.atomic_files import sync_directory
from runtime.checkpoint import release_checkpoint_watchers
from runtime.ids import SHA256_RE
from runtime.segments import create_layout, journal_files
from runtime.state_commitment import COMMITMENT_EVENT
from runtime.writer_lock import WriterLock
from . import setup
from .projects import (ProjectRegistry, ProjectRegistryError, archived_directory,
                       plan_project_remap)
from .paths import ResolvedEmhRoots
from .submission_identity import VERSION


FORMAT = "EMH_STANDALONE_BACKUP_V1"
MULTI_FORMAT = "EMH_STANDALONE_BACKUP_V2"
REGISTRY = "config/" + setup.PROJECT_REGISTRY
CHUNK = 1024 * 1024
INDEXES = {"data/canonical-main/canonical_projection.sqlite3",
           "data/canonical-main/fts5_discovery.sqlite3"}
CANONICAL = "data/canonical-main/"
SNAPSHOT = CANONICAL + "replay-snapshot.json"
LOCAL = INDEXES | {SNAPSHOT, "run", "data/readmodel", "data/candidates/producer-operation-locks",
                   "config/" + setup.STANDALONE_WRITE_AUTHORITY_FILE}


class Blocked(Exception):
    pass


class _StageMoveBlocked(Blocked):
    def __init__(self, step, winerror, retained):
        super().__init__("BACKUP_IO_ERROR")
        self.step = step
        self.winerror = winerror
        self.retained = retained


def register(commands):
    cmd = commands.add_parser("backup", help="Offline standalone backup and recovery")
    actions = cmd.add_subparsers(dest="action", required=True)
    for action in ("plan", "create", "verify", "restore"):
        sub = actions.add_parser(action)
        sub.add_argument("--state-root" if action in ("plan", "create") else "--backup",
                         type=Path, required=True)
        if action != "verify":
            sub.add_argument("--to", type=Path, required=True, help="New absolute directory")
        if action in ("create", "restore"):
            sub.add_argument("--resume", action="store_true",
                             help="Reuse matching files from a previous interrupted copy")
        if action in ("create", "verify", "restore"):
            sub.add_argument("--require-manifest", metavar="SHA256",
                             help="Match an independently saved backup manifest digest")
        if action in ("verify", "restore"):
            sub.add_argument("--require-revision", action="append", metavar="journal:SHA256",
                             help="Require one independently saved receipt revision in the history")
        if action == "restore":
            sub.add_argument("--dry-run", action="store_true")
            sub.add_argument("--map", action="append", dest="mappings", metavar="PROJECT_ID=PATH",
                             help="Existing absolute destination for each previously mapped project")
            mode = sub.add_mutually_exclusive_group()
            mode.add_argument("--segment-bytes", type=int, metavar="N",
                              help="Convert a single journal in the new copy, soft limit 4096..1073741824")
            mode.add_argument("--refresh-snapshot", action="store_true",
                              help="Advance the proof in a new copy of a segmented workspace")


def _roots(state):
    return ResolvedEmhRoots.resolve(state_root=state,
        install_root=state.parent / "install", resource_root=state.parent / "resource")


def _inspect(path, *, directory=None):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)
            or (directory is not None and stat.S_ISDIR(info.st_mode) != directory)):
        raise Blocked("UNSAFE_WORKSPACE_PATH")
    return info


def _guard(stack, path, *, new=False):
    if (not path.is_absolute() or ".." in path.parts or path.as_posix().startswith("//")
            or path == path.parent or path.is_reserved()
            or any(part.endswith((" ", ".")) or ":" in part or "\\" in part
                   or any(ord(c) < 32 for c in part) for part in path.parts[1:])):
        raise Blocked("LOCAL_ABSOLUTE_PATH_REQUIRED")
    existing = path.parent if new else path
    for parent in (*reversed(existing.parents), existing):
        _inspect(parent, directory=True)
    if new and os.path.lexists(path):
        raise Blocked("TARGET_EXISTS")
    if os.name == "nt":
        from .windows_installation import path_guard
        stack.enter_context(path_guard(existing))
    elif os.name != "posix":
        raise Blocked("PLATFORM_UNSUPPORTED")
    # Use setup's private-ancestor test, including ordinary descendants of a
    # mode-0700 POSIX workspace, and reject overlaps with managed installations.
    setup._preflight_standalone_write_eligibility(_roots(path))


def _mkdir(path):
    if os.name == "nt":
        from .windows_installation import protect_new_directory
        protect_new_directory(path)
    else:
        path.mkdir(mode=0o700)
    sync_directory(path.parent)


def _walk(root):
    """Include empty directories. Reject links before descending."""
    def visit(folder):
        for path in sorted(folder.iterdir()):
            if (":" in path.name or "\\" in path.name or path.name.endswith((" ", "."))
                    or any(ord(c) < 32 for c in path.name)):
                raise Blocked("NONPORTABLE_MEMBER")
            info = _inspect(path)
            directory = stat.S_ISDIR(info.st_mode)
            yield path, directory
            if directory:
                yield from visit(path)
    _inspect(root, directory=True)
    yield from visit(root)


def _hash(path):
    before = _inspect(path, directory=False)
    with path.open("rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise Blocked("FILE_CHANGED")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    after = path.lstat()
    if (not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != after.st_size):
        raise Blocked("FILE_CHANGED")
    return {"bytes": before.st_size, "sha256": digest}


def _inventory(root, *, portable=False, rebuilding=False):
    result = {}
    for path, directory in _walk(root):
        key = path.relative_to(root).as_posix()
        if rebuilding and (key == "run" and directory or key == "data/readmodel"
                           or key.startswith("data/readmodel/")
                           or any(key == db + suffix and not directory for db in INDEXES
                                  for suffix in ("", "-journal", "-shm", "-wal"))):
            continue
        if (key.split("/")[0] not in {"config", "data", "run"}
                or path.name == setup.TRANSPORT_BINDING_REGISTRY):
            raise Blocked("UNSUPPORTED_WORKSPACE_LAYOUT")
        if (any(key == p or key.startswith(p + "/") for p in LOCAL)
                or (key == CANONICAL + path.name and setup.snapshot_temporary(path))
                or path.name == "writer.lock"):
            if portable:
                raise Blocked("LOCAL_STATE_IN_ARCHIVE")
            continue
        if path.name.endswith((".tmp", "-wal", "-shm", "-journal", ".partial")):
            raise Blocked("OFFLINE_RECOVERY_REQUIRED")
        result[key] = None if directory else _hash(path)
    return result


def _offline(state, stack):
    for name in ("mcp-gateway.pid", "console.pid", "resident-state.json"):
        if os.path.lexists(state / "run" / name):
            raise Blocked("STOP_GATEWAY_AND_WRITERS")
    locks = set()
    for path, directory in _walk(state):
        if path.name != "writer.lock" or directory:
            continue
        locks.add(path)
        if stack is not None:
            # WriterLock.acquire publishes holder metadata. Probe the existing
            # lock byte directly to avoid changing any file in the source.
            try:
                stream = stack.enter_context(path.open("r+b", buffering=0))
                WriterLock._platform_lock(stream.fileno())
                stack.callback(WriterLock._platform_unlock, stream.fileno())
            except OSError as exc:
                if exc.errno in (errno.EMFILE, errno.ENFILE):
                    raise Blocked("WORKSPACE_LOCK_CAPACITY_EXCEEDED") from exc
                raise Blocked("WRITER_ACTIVE_OR_UNAVAILABLE") from exc
    return locks


def _operations(directory):
    db = directory / "producer-operations.sqlite3"
    marker = directory / "producer-operations.initialized"
    if not db.exists() and not marker.exists():
        return {}
    if not db.is_file() or not marker.is_file() or marker.read_bytes() != VERSION.encode("ascii"):
        raise Blocked("SUBMISSION_LEDGER_INCOMPLETE")
    operations = {}
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise Blocked("SUBMISSION_LEDGER_INVALID")
        for key, digest, receipt, working_dir, outcome in conn.execute(
                "SELECT identity,payload,receipt,selected_root,outcome FROM operations"):
            result = json.loads(outcome) if outcome else None
            if not isinstance(result, dict) or result.get("canonical_effect") not in (
                    "CANONICAL_COMMITTED", "EXISTING_CANONICAL"):
                raise Blocked("RECONCILE_SUBMISSIONS_FIRST")
            compiled = json.loads(receipt)
            # The completed operation is read back by identity. Its original
            # Git root is historical evidence, never a live locator to resolve.
            if working_dir is not None and (
                    not archived_directory(working_dir) or not (compiled.get("git") or {}).get("after")):
                raise Blocked("NONPORTABLE_SUBMISSION")
            if (key in operations or compiled.get("extensions", {}).get("producer_operation")
                    != {"identity": key, "payload": digest, "version": VERSION}):
                raise Blocked("SUBMISSION_LEDGER_INVALID")
            operations[key] = compiled, result
    return operations


def _registry(roots):
    return ProjectRegistry(roots.config_root, lock_root=roots.lock_path("project-registry"))


def _commit_index(history):
    """Use only the events validated by the current observation's full replay."""
    events = history["events"]
    if history["partial_tail"] or len(events) != history["checkpoint"]["event_count"]:
        raise Blocked("RECONCILE_INGESTION_FIRST")
    by_ingestion = {}
    for event in events:
        if event["event_type"] != "ENTITY_CREATED":
            continue
        actor = event["actor"]
        if actor.startswith("ingestion:"):
            by_ingestion.setdefault(actor.removeprefix("ingestion:"), []).append(event)
    return history["checkpoints"], by_ingestion


def _check_commit(row, receipt, checkpoints, events):
    from .submission_identity import _bound_commit_evidence

    evidence = _bound_commit_evidence(receipt, row["ingestion_id"])
    if not evidence or not events:
        raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
    checkpoint, expected = evidence
    revision = checkpoint["canonical_revision"]
    bound = checkpoints.get_by_digest(revision.removeprefix("journal:"))
    event_ids = [event["event_id"] for event in events]
    if (not bound or revision != "journal:" + bound["checkpoint_digest"]
            or bound["checkpoint_id"] != checkpoint["checkpoint_id"]
            or row["checkpoint_id"] != bound["checkpoint_id"]
            or events[-1]["sequence_number"] > bound["last_event_sequence"]
            or expected != {event["payload"]["entity_id"] for event in events}
            or expected != set(row["candidate_ids"])
            or row["committed_event_ids"] != event_ids
            or (receipt.get("journal") or {}).get("event_ids") != event_ids):
        raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
    return revision


def _check_operation(operations, envelope, candidate, report, revision):
    from ingestion.envelope import payload_to_bytes
    from .receipt_schema import normalize_receipt

    actual, digest = normalize_receipt(json.loads(payload_to_bytes(envelope["payload"])))
    fetch = candidate["intake_source"]["fetch"]
    if (actual["receipt_id"] != fetch.get("report_id")
            or actual["receipt_id"] != envelope["source_revision"]
            or actual["project_id"] != report["project_id"]
            or candidate["project_id"] != report["project_id"]
            or candidate["room_id"] != report["room_id"]
            or candidate.get("envelope", envelope) != envelope):
        raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
    op = actual.get("extensions", {}).get("producer_operation")
    if op is None:
        return
    saved = operations.pop(op["identity"], None)
    if saved is None:
        raise Blocked("SUBMISSION_LEDGER_INCOMPLETE")
    compiled, result = saved
    if (compiled != actual or result.get("receipt_id") != actual["receipt_id"]
            or result.get("receipt_digest") != digest
            or result.get("candidate_id") != candidate["candidate_id"]
            or result.get("canonical_revision") != revision):
        raise Blocked("SUBMISSION_LEDGER_INVALID")


def _check_receipt_evidence(ingestion, receipt, digest, sizes, envelopes):
    from ingestion.envelope import validate_envelope

    def check(item, expected):
        if (expected not in sizes or not isinstance(item, dict)
                or item.get("content_hash") != expected or item.get("verify") is not True
                or type(item.get("bytes")) is not int or item["bytes"] != sizes[expected]):
            raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")

    # Paths in a receipt reflect the original installation. Bind the actual
    # bytes on this machine by their content identity, never by those paths.
    evidence = receipt.get("evidence")
    check(evidence, digest)
    attached = receipt.get("additional_ingestion_ids", [])
    items = evidence.get("attachments", [])
    if not isinstance(attached, list) or not isinstance(items, list) or len(attached) != len(items):
        raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
    hashes = []
    for key in attached:
        if not isinstance(key, str) or not ING_ID_RE.fullmatch(key):
            raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
        payload = load_envelope(ingestion, key)
        if not payload or payload.get("ingestion_id") != key:
            raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
        validate_envelope(payload)
        hashes.append(payload["source_content_hash"])
        envelopes.add(key)
    for item, expected in zip(items, sorted(hashes)):
        check(item, expected)


def _check_attempts(ingestion, committed, envelopes):
    """Rejected attempts can have a receipt without an accepted registry row."""
    from ingestion.envelope import validate_envelope
    from ingestion.pipeline import REJECTION_STATUSES

    def ids(folder):
        directory = Path(ingestion) / "ingestion" / folder
        if directory.exists():
            for path in directory.iterdir():
                if (path.suffix != ".json" or not ING_ID_RE.fullmatch(path.stem)
                        or not path.is_file()):
                    raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
                yield path.stem

    rejected = set()
    for key in ids("receipts"):
        if key in committed:
            continue
        item = load_receipt(ingestion, key)
        audit = (item or {}).get("audit") or {}
        if (not item or item.get("ingestion_id") != key
                or item.get("status") not in REJECTION_STATUSES
                or audit.get("attempt_status") != item["status"]
                or audit.get("durable_rejection_receipt") is not True
                or audit.get("secret_sanitized") is not True):
            raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
        rejected.add(key)
    for key in ids("envelopes"):
        if key in envelopes:
            continue
        if key not in rejected:
            raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
        item = load_envelope(ingestion, key)
        if not item or item.get("ingestion_id") != key:
            raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
        validate_envelope(item)


def _observe(state, history):
    from ingestion.envelope import validate_envelope

    roots = _roots(state)
    projects = _registry(roots).load_for_registration(archived=True)
    if not projects:
        raise Blocked("PROJECT_IDENTITY_CONFLICT")
    try:
        report = setup._observe_setup_write_state(roots, project_id=min(projects), history=history)
    except setup.StateGenesisError as exc:
        if exc.code == "SETUP_WRITE_STATE_NOT_COMPLETE":
            codes = exc.evidence.get("reason_codes")
            raise Blocked(codes[0] if codes else exc.code) from exc
        raise
    actor, genesis, rooms = setup._portable_project_identity(roots, history)
    report.update(project_id=genesis, room_id=rooms[genesis])
    actors = setup.ActorRegistry(config_root=roots.config_root,
                                 lock_root=roots.lock_path("actor-registry"))._load()
    bindings = setup.ActorProjectBindings(config_root=roots.config_root,
        lock_root=roots.lock_path("actor-project-bindings"))._load()
    scopes = {pid: dict(project_id=pid, room_id=room,
                        directories=len(projects[pid]["directories"]),
                        members=sum(b["project_id"] == pid for b in bindings),
                        ingestions=0)
              for pid, room in sorted(rooms.items())}
    if any(s["directories"] > 1 for s in scopes.values()):
        raise Blocked("PROJECT_REMAP_MULTIPLE_DIRECTORIES")
    if len(scopes) > 1 or len(actors) > 1 or projects[genesis]["directories"]:
        report.update(projects=list(scopes.values()), actor_count=len(actors),
                      binding_count=len(bindings))
    operations = _operations(roots.candidate_store_path.parent)
    ingestion = str(roots.canonical_root / "ingestion")
    store = EvidenceStore(ingestion)
    # Include standalone evidence that has not been linked to a receipt yet.
    # A manifest over damaged source bytes would otherwise look self-consistent.
    evidence = {}
    directory = Path(store.dir)
    if directory.exists():
        for obj in directory.iterdir():
            try:
                evidence[obj.name] = store.verify_object(obj.name)["bytes"]
            except EvidenceError as exc:
                raise Blocked("EVIDENCE_OBJECT_INVALID") from exc
    rows = IngestionRegistry(ingestion).all()
    operation_count = len(operations)
    candidates = {}
    for candidate in history["candidates"].values():
        fetch = (candidate.get("intake_source") or {}).get("fetch") or {}
        key = fetch.get("ingestion_id")
        if not key or key in candidates or candidate.get("status") != "APPROVED":
            raise Blocked("RECONCILE_INGESTION_FIRST")
        candidates[key] = candidate
    checkpoints, events = _commit_index(history)
    committed = set()
    envelopes = set()
    for row in rows:
        key, digest = row["ingestion_id"], row["source_content_hash"]
        if not ING_ID_RE.fullmatch(key) or row["status"] != "COMMITTED_CHECKPOINTED":
            raise Blocked("RECONCILE_INGESTION_FIRST")
        envelope, receipt = load_envelope(ingestion, key), load_receipt(ingestion, key)
        if not envelope or key not in candidates:
            raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
        validate_envelope(envelope)
        committed_events = events.pop(key, None)
        revision = _check_commit(row, receipt, checkpoints, committed_events)
        candidate = candidates.pop(key)
        scope = scopes.get(candidate.get("project_id"))
        if (not scope or candidate.get("room_id") != scope["room_id"]
                or any(event["payload"]["entity"].get("room_id") != scope["room_id"]
                       for event in committed_events if event["payload"]["entity_type"] == "MEMORY")
                or any(envelope.get(field) != row.get(field) for field in (
                "ingestion_id", "source_content_hash", "source_ref", "source_revision", "requested_room_id"))
                or envelope["requested_room_id"] != scope["room_id"]
                or receipt.get("envelope", {}).get("source_content_hash") != digest):
            raise Blocked("INGESTION_EVIDENCE_INCOMPLETE")
        scope["ingestions"] += 1
        committed.add(key)
        envelopes.add(key)
        _check_receipt_evidence(ingestion, receipt, digest, evidence, envelopes)
        if str(row.get("source_revision", "")).startswith("EFR-"):
            _check_operation(operations, envelope, candidate, scope, revision)
    if operations or candidates or events:
        raise Blocked("UNMATCHED_SUBMISSION_HISTORY")
    _check_attempts(ingestion, committed, envelopes)
    return {**report, "actor_id": actor, "ingestion_count": len(rows), "operations": operation_count}


def _encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
            + "\n").encode("ascii")


def _require_revision(history, revision):
    """Check ancestry against the same fully replayed journal, including earlier checkpoints."""
    events = history["events"]
    limit = len(events)
    checkpoint = history["checkpoint"]
    seen = set()
    while True:
        digest = checkpoint["checkpoint_digest"]
        seq = checkpoint["last_event_sequence"]
        if digest in seen or not 0 < seq <= limit or seq != checkpoint["event_count"]:
            raise Blocked("CHECKPOINT_HISTORY_MISMATCH")
        event = events[seq - 1]
        if (event["sequence_number"] != seq or event["event_id"] != checkpoint["last_event_id"]
                or event["event_digest"] != checkpoint["last_event_digest"]
                or (event["event_type"] == COMMITMENT_EVENT
                    and event["payload"]["state_digest"] != checkpoint["state_digest"])):
            raise Blocked("CHECKPOINT_HISTORY_MISMATCH")
        seen.add(digest)
        parent = checkpoint["previous_checkpoint_digest"]
        if parent is None:
            break
        limit = seq
        checkpoint = history["checkpoints"].get_by_digest(parent)
        if not checkpoint or checkpoint["checkpoint_digest"] != parent:
            raise Blocked("CHECKPOINT_HISTORY_MISMATCH")
    if revision.removeprefix("journal:") not in seen:
        raise Blocked("REQUIRED_REVISION_NOT_FOUND")


def _snapshot(state, *, portable=False, manifest_path=None, required_revision=None):
    entries = _inventory(state, portable=portable)
    history = {}
    report = _observe(state, history)
    snapshot = {"format": MULTI_FORMAT if "projects" in report else FORMAT,
                "history": report, "entries": entries}
    # A damaged archive must never be reported as a valid but older copy.
    if (manifest_path is not None
            and _hash(manifest_path)["sha256"] != hashlib.sha256(_encode(snapshot)).hexdigest()):
        raise Blocked("BACKUP_INTEGRITY_MISMATCH")
    if required_revision is not None:
        _require_revision(history, required_revision)
    return snapshot


def _verify(folder, *, required_revision=None):
    if {p.name for p in folder.iterdir()} != {"state", "manifest.json"}:
        raise Blocked("ARCHIVE_MEMBERSHIP_MISMATCH")
    manifest = folder / "manifest.json"
    _inspect(manifest, directory=False)
    # Walk real paths, never join a member name from an untrusted manifest.
    return _snapshot(folder / "state", portable=True, manifest_path=manifest,
                     required_revision=required_revision)


def _copy(source, dest, entries):
    """Reuse only verified bytes. A changed source needs a different destination."""
    if not dest.exists():
        _mkdir(dest)
    existing = _inventory(dest, portable=True)
    if existing.keys() - entries.keys():
        raise Blocked("UNEXPECTED_PARTIAL_CONTENT")
    reused = 0
    for key, spec in entries.items():
        path = dest / key
        if key in existing and spec == existing[key]:
            reused += int(spec is not None)
            continue
        if spec is None:
            if key in existing:
                raise Blocked("PARTIAL_COPY_MISMATCH")
            _mkdir(path)
            continue
        if key in existing and (existing[key] is None or existing[key]["bytes"] >= spec["bytes"]):
            raise Blocked("PARTIAL_COPY_MISMATCH")
        # New files use exclusive creation. Interrupted files must still be
        # exact prefixes before we append even a single byte.
        with (source / key).open("rb") as src, path.open("r+b" if key in existing else "xb") as out:
            if key in existing:
                while chunk := out.read(CHUNK):
                    if chunk != src.read(len(chunk)):
                        raise Blocked("PARTIAL_COPY_MISMATCH")
            shutil.copyfileobj(src, out, CHUNK)
            out.flush()
            os.fsync(out.fileno())
        sync_directory(path.parent)
        if _hash(path) != spec:
            raise Blocked("COPY_VERIFY_FAILED")
    return reused


def _metadata(path, data, *, lock_stack=None, require_complete=False):
    """Complete only an exact prefix of this operation's deterministic metadata."""
    exists = os.path.lexists(path)
    if exists:
        _inspect(path, directory=False)
    elif require_complete:
        raise Blocked("RESUME_PLAN_MISMATCH")
    with ExitStack() as local:
        owner = lock_stack if lock_stack is not None else local
        # The Windows byte-range unlock seeks the descriptor directly. A
        # buffered reader with an unread suffix could then seek before byte
        # zero on close, masking RESUME_PLAN_MISMATCH with EINVAL.
        out = owner.enter_context(path.open("r+b" if exists else "x+b",
                                            buffering=0 if lock_stack is not None else -1))
        if lock_stack is not None:
            try:
                WriterLock._platform_lock(out.fileno())
            except OSError as exc:
                raise Blocked("PARTIAL_COPY_BUSY") from exc
            owner.callback(WriterLock._platform_unlock, out.fileno())
        offset = 0
        if exists:
            prefix = out.read(len(data) + 1)
            if not data.startswith(prefix) or (require_complete and prefix != data):
                raise Blocked("RESUME_PLAN_MISMATCH")
            offset = len(prefix)
        if offset < len(data):
            if out.write(data[offset:]) != len(data) - offset:
                raise Blocked("INCOMPLETE_METADATA_WRITE")
            out.flush()
        os.fsync(out.fileno())
    sync_directory(path.parent)


def _retention_path(payload, kind):
    stage = payload.parent
    saved = stage.with_name(stage.name + "." + kind + "-" + secrets.token_hex(6))
    if os.name != "nt":
        return saved

    # A rename may succeed even when some children then exceed MAX_PATH.
    # Count UTF-16 units, including the separator and room for directory \*.
    def units(path):
        return len(str(path).encode("utf-16-le", "surrogatepass")) // 2

    limit = 247  # allow CreateDirectory on hosts without long path support
    for child, folder in _walk(payload):
        limit = min(limit, (257 if folder else 259) - 1 - units(child.relative_to(payload)))
    if units(saved) > limit:
        # At most the length of the shortest possible x.emh-partial\state.
        saved = stage.with_name(kind[0] + secrets.token_urlsafe(4) + ".emh-partial")
        if units(saved) > limit:
            raise Blocked("RETENTION_PATH_TOO_LONG")
    if os.path.lexists(saved):
        raise Blocked("TARGET_EXISTS")
    return saved


def _restart_indexes(payload, entries, *, target):
    # run is created only after the complete portable copy has been verified.
    # Never trust an interrupted SQLite build, even if a health check would
    # accept it. Keep those files separate and regenerate from the journal.
    if _inventory(payload, portable=True, rebuilding=True) != entries:
        raise Blocked("RESTORE_PREPARATION_INCOMPLETE")
    old = [payload / "data/readmodel"]
    old.extend(payload / (db + suffix) for db in INDEXES
               for suffix in ("", "-journal", "-shm", "-wal"))
    saved = None
    for path in old:
        if not os.path.lexists(path):
            continue
        if saved is None:
            saved = _retention_path(payload, "indexes")
            _mkdir(saved)
        _move_staged_entry(path, saved / path.name, step="retain_indexes", final_target=target)
    (payload / "run").rmdir()  # only the empty staging directory
    return saved is not None


def _rename_new(source, target):
    if os.path.lexists(target):
        raise Blocked("TARGET_EXISTS")
    if os.name == "nt":
        source.rename(target)  # Windows rejects an existing destination
        return
    # A POSIX rename could replace an empty directory created after preflight.
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    names = os.fsencode(source), os.fsencode(target)
    if hasattr(libc, "renameat2"):  # Linux, RENAME_NOREPLACE
        result = libc.renameat2(-100, names[0], -100, names[1], 1)
    elif hasattr(libc, "renamex_np"):  # macOS, RENAME_EXCL
        result = libc.renamex_np(*names, 4)
    else:
        raise Blocked("EXCLUSIVE_RENAME_UNAVAILABLE")
    if result:
        raise OSError(ctypes.get_errno(), "exclusive rename failed")


def _missing(path):
    # lexists() also returns False when the directory cannot be inspected.
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _move_staged_entry(source, target, *, step="publish", final_target=None):
    before = _inspect(source)
    try:
        _rename_new(source, target)
    except OSError as exc:
        code = getattr(exc, "winerror", None)
        if type(code) is not int:
            raise
        # No blind retry. An error can arrive after the move took effect.
        try:
            retained = (os.path.samestat(before, _inspect(source)) and _missing(target)
                        and (final_target is None or _missing(final_target)))
        except (Blocked, OSError):
            retained = False
        raise _StageMoveBlocked(step, code, retained) from exc


def _prove_copy(roots, history, segment_bytes):
    """Advance only the isolated, already verified copy. Never open the source for writing."""
    root = roots.canonical_root
    if segment_bytes is not None:
        raw = roots.run_root / "original.jsonl"
        _rename_new(root / "events.jsonl", raw)
        create_layout(root, raw, segment_bytes)
        raw.unlink()
    with closing(setup.JournalEngine(str(root))) as writer:
        writer.open()
        if (writer.canonical_revision() != history["canonical_revision"]
                or len(writer.journal.events) != history["event_count"]):
            raise Blocked("RESTORED_STATE_INVALID")
        if writer.last_event["event_type"] == "STATE_COMMITMENT":
            return None
        writer.publish_state_commitment()
        checkpoint = writer.create_checkpoint()
        if ("journal:" + checkpoint["previous_checkpoint_digest"] != history["canonical_revision"]
                or checkpoint["event_count"] != history["event_count"] + 1):
            raise Blocked("RESTORED_STATE_INVALID")
        return checkpoint


def _check_proof_copy(source, root, manifest, actual, checkpoint):
    """Check the exact historic prefix again *after* publishing the new proof."""
    expected = dict(manifest["history"])
    if checkpoint:
        expected.update(event_count=checkpoint["event_count"],
                        canonical_revision="journal:" + checkpoint["checkpoint_digest"],
                        head_sha256=_hash(root / "journal_head.json")["sha256"])
    if expected != actual["history"]:
        raise Blocked("RESTORED_HISTORY_MISMATCH")
    mutable = {CANONICAL + name for name in (
        "journal_head.json", "checkpoint_head.json", "journal-layout.json", "events.jsonl")}
    if checkpoint:
        mutable.add(CANONICAL + "checkpoints/checkpoint-" + checkpoint["checkpoint_id"] + ".json")

    def preserved(entries):
        return {k: v for k, v in entries.items()
                if k not in mutable and not k.startswith(CANONICAL + "events.jsonl/")}

    if preserved(actual["entries"]) != preserved(manifest["entries"]):
        raise Blocked("RESTORED_HISTORY_MISMATCH")
    def lines(directory):
        for path in journal_files(directory):
            with path.open("rb") as stream:
                yield from stream

    with closing(lines(root)) as after, closing(lines(_roots(source).canonical_root)) as before:
        for old in before:
            # Appending to a final JSON object without a newline supplies
            # exactly one separator. Never normalize existing record bytes.
            if checkpoint and not old.endswith(b"\n"):
                old += b"\n"
            if next(after, None) != old:
                raise Blocked("JOURNAL_COPY_MISMATCH")
        if checkpoint:
            proof = json.loads(next(after))
            if (proof["event_type"] != "STATE_COMMITMENT"
                    or proof["event_digest"] != checkpoint["last_event_digest"]):
                raise Blocked("JOURNAL_COPY_MISMATCH")
        if next(after, None) is not None:
            raise Blocked("JOURNAL_COPY_MISMATCH")


def _mapping(stack, archive, target, mappings):
    """Plan against the sealed registry, never against the machine that wrote it."""
    before = _registry(_roots(archive / "state")).load_for_registration(archived=True)
    if not mappings and not any(row["directories"] for row in before.values()):
        return None
    roots = _roots(target)
    reserved = (archive, target, target.with_name(target.name + ".emh-partial"),
                roots.install_root, roots.resource_root)
    try:
        after, identities = plan_project_remap(before, mappings, protected=reserved, stack=stack)
    except ProjectRegistryError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise Blocked("INVALID_PROJECT_DIRECTORY") from exc
    for pid in identities:
        setup._assert_disjoint_from_managed_installation(_roots(Path(after[pid]["directories"][0])))
    return before, after, identities


def _apply_mapping(roots, mapping, expected):
    """Only the registry in the private, unpublished copy is mutable here."""
    before, after, identities = mapping
    registry = _registry(roots)
    if registry.load_for_registration(archived=True) != before or _hash(registry.path) != expected[REGISTRY]:
        raise Blocked("RESTORED_STATE_INVALID")
    if before != after:
        # The exclusive plan lock covers the entire staging tree. No gateway
        # or authority exists there. Publish exactly one atomic registry image.
        registry._write_locked(after)
        sync_directory(registry.path.parent)
    if registry.load_for_registration() != after:
        raise Blocked("PROJECT_REMAP_READBACK_FAILED")
    current = _inventory(roots.state_root)
    if current != {**expected, REGISTRY: _hash(registry.path)}:
        raise Blocked("RESTORED_STATE_INVALID")
    return {"mapped_projects": sorted(identities), "registry_sha256": current[REGISTRY]["sha256"]}


def _publish(source, target, manifest, *, restore, resume, locks=None, mapping=None,
             segment_bytes=None, refresh=False, required_revision=None):
    stage = target.with_name(target.name + ".emh-partial")
    marker = stage / "plan.json"
    # Keep the plan outside the tree being renamed, including for an export.
    output = stage / ("state" if restore else "archive")
    payload = output if restore else output / "state"
    options = ({"segment_bytes": segment_bytes} if segment_bytes is not None else
               {"refresh_snapshot": True} if refresh else {})
    plan = {**options, "action": "restore" if restore else "create",
            "target": str(target), "source": str(source),
            "manifest_sha256": hashlib.sha256(_encode(manifest)).hexdigest()}
    if required_revision is not None:
        # Bind resumption without activating conversion or changing the V1 archive.
        plan["required_revision"] = required_revision
    if mapping:
        plan["mapping_sha256"] = hashlib.sha256(_encode(mapping[1:])).hexdigest()
    expected = _encode(plan)
    saved_indexes = False
    details = {}
    segmented = bool(options) or CANONICAL + "journal-layout.json" in manifest["entries"]
    if not resume:
        _mkdir(stage)
    with ExitStack() as guards:
        _guard(guards, stage)
        members = {p.name for p in stage.iterdir()}
        if members - {output.name, marker.name}:
            raise Blocked("UNEXPECTED_PARTIAL_CONTENT")
        _metadata(marker, expected, lock_stack=guards, require_complete=output.name in members)
        if os.path.lexists(target):
            raise Blocked("TARGET_EXISTS")
        if output.name in members:
            _inspect(output, directory=True)
        if not restore:
            if output.name not in members:
                _mkdir(output)
            if {p.name for p in output.iterdir()} - {"manifest.json", "state"}:
                raise Blocked("UNEXPECTED_PARTIAL_CONTENT")
        if os.path.lexists(payload):
            _inspect(payload, directory=True)
            if restore and os.path.lexists(payload / "run"):
                if segmented or mapping:
                    # An interrupted conversion can contain an incomplete marker,
                    # a new proof, or a partially rebuilt cache. Keep it intact.
                    _inspect(payload / "run", directory=True)
                    if (os.path.lexists(payload / "config" / setup.STANDALONE_WRITE_AUTHORITY_FILE)
                            or any(p.name != "original.jsonl" for p in (payload / "run").iterdir())):
                        raise Blocked("UNEXPECTED_PARTIAL_CONTENT")
                    _offline(payload, None)
                    saved = _retention_path(payload, "conversion")
                    _guard(guards, saved, new=True)
                    # A same-process inspection may have reopened the interrupted tree.
                    release_checkpoint_watchers(_roots(payload).canonical_root)
                    _move_staged_entry(payload, saved, step="retain_conversion", final_target=target)
                    details["interrupted_conversion_retained"] = saved.name
                else:
                    saved_indexes = _restart_indexes(payload, manifest["entries"], target=target)
        reused = _copy(source, payload, manifest["entries"])
        # Verification can leave an NTFS change notification open even on
        # failure. Release only this copy, while we still own the plan lock.
        watchers = guards.enter_context(ExitStack())
        watchers.callback(release_checkpoint_watchers, _roots(payload).canonical_root)
        if restore:
            if _snapshot(payload, portable=True) != manifest:
                raise Blocked("WORKSPACE_CHANGED")
        else:
            # The final archive verification includes a complete independent
            # snapshot of the copy. Do not replay it again before writing metadata.
            _metadata(output / "manifest.json", _encode(manifest))
            if _verify(output) != manifest:
                raise Blocked("BACKUP_INTEGRITY_MISMATCH")
        if _inventory(source, portable=restore) != manifest["entries"]:
            raise Blocked("WORKSPACE_CHANGED")
        if not restore and (_offline(source, None) != locks
                            or setup.verify_standalone_write_authority(_roots(source))[
                                "provisioned_by_actor"] != manifest["history"]["actor_id"]):
            raise Blocked("WORKSPACE_CHANGED")
        if restore:
            _mkdir(payload / "run")
            roots = _roots(payload)
            if options:
                checkpoint = _prove_copy(roots, manifest["history"], segment_bytes)
            if segmented:
                from runtime.replay_snapshot import rebuild_snapshot
                with closing(setup.JournalEngine(str(roots.canonical_root))) as reader:
                    reader.open(read_only=True)
                    if not rebuild_snapshot(reader):
                        raise Blocked("SNAPSHOT_PROOF_REQUIRED")
                details["segment_count"] = len(journal_files(roots.canonical_root))
                details["snapshot_rebuilt"] = True
            setup._ensure_derived(roots)
            actual = _snapshot(payload, required_revision=required_revision)
            if not setup._derived_current(roots):
                raise Blocked("RESTORED_STATE_INVALID")
            if options:
                _check_proof_copy(source, roots.canonical_root, manifest, actual, checkpoint)
                details["restored_history"] = actual["history"]
                details["proof_appended"] = checkpoint is not None
            elif actual != manifest:
                raise Blocked("RESTORED_STATE_INVALID")
            if mapping:
                # Recheck after potentially long copying and projection rebuilds.
                pairs = [pid + "=" + mapping[1][pid]["directories"][0] for pid in mapping[2]]
                if _mapping(guards, source.parent, target, pairs) != mapping:
                    raise Blocked("PROJECT_REMAP_CHANGED")
                details.update(_apply_mapping(roots, mapping, actual["entries"]))
            if (_inventory(source, portable=True) != manifest["entries"]
                    or _hash(source.parent / "manifest.json")["sha256"] != plan["manifest_sha256"]):
                raise Blocked("BACKUP_INTEGRITY_MISMATCH")
        watchers.close()
        _move_staged_entry(output, target)
    try:
        sync_directory(target.parent)
        marker.unlink()
        stage.rmdir()
        sync_directory(target.parent)
    except Exception as exc:
        # Publication has taken effect. Check its contents before any retry.
        raise Blocked("TARGET_PUBLISHED_CHECK_REQUIRED") from exc
    return {**details, "reused_files": reused, "interrupted_indexes_retained": saved_indexes}


def _destination(stack, source, target, *, restore, resume):
    _guard(stack, target, new=True)
    stage = target.with_name(target.name + ".emh-partial")
    if target.name.endswith(".emh-partial"):
        raise Blocked("RESERVED_TARGET_NAME")
    for other in (target, stage):
        if (other == source or source in other.parents or other in source.parents
                or setup._paths_overlap_or_alias(source, other)):
            raise Blocked("SOURCE_TARGET_OVERLAP")
    for parent in target.parents:
        if (any(os.path.lexists(parent / name) for name in (
                "config/project-registry.json", "config/" + setup.STANDALONE_WRITE_AUTHORITY_FILE,
                "data/canonical-main/events.jsonl"))
                or parent.name.endswith(".emh-partial")
                or (os.path.lexists(parent / "state") and os.path.lexists(parent / "manifest.json"))):
            raise Blocked("NESTED_WORKSPACE_OR_ARCHIVE")
    if restore and setup.classify_setup_state(_roots(target))["state_class"] != "ABSENT":
        raise Blocked("INVALID_RESTORE_LAYOUT")
    if os.path.lexists(stage):
        if not resume:
            raise Blocked("PARTIAL_EXISTS_USE_RESUME")
        _inspect(stage, directory=True)
    elif resume:
        raise Blocked("NO_PARTIAL_COPY")
    else:
        _guard(stack, stage, new=True)


def _run(args, stack):
    revisions = getattr(args, "require_revision", None)
    if revisions is not None and (len(revisions) != 1 or not revisions[0].startswith("journal:")
                                  or not SHA256_RE.fullmatch(revisions[0][8:])):
        raise Blocked("INVALID_REQUIRED_REVISION")
    required = revisions[0] if revisions else None
    if getattr(args, "dry_run", False) and getattr(args, "resume", False):
        raise Blocked("DRY_RUN_REQUIRES_NEW_TARGET")
    exporting = args.action in ("plan", "create")
    source = args.state_root if exporting else args.backup
    _guard(stack, source)
    target = getattr(args, "to", None)
    if target is not None:
        _destination(stack, source, target, restore=not exporting,
                     resume=getattr(args, "resume", False))
    if exporting:
        locks = _offline(source, stack)
        authority = setup.verify_standalone_write_authority(_roots(source))
        manifest = _snapshot(source)
        if authority["provisioned_by_actor"] != manifest["history"]["actor_id"]:
            raise Blocked("OWNER_MISMATCH")
        if locks != _offline(source, None):
            raise Blocked("WORKSPACE_CHANGED")
    else:
        manifest = _verify(source, required_revision=required)
    files = [v for v in manifest["entries"].values() if v is not None]
    total = sum(v["bytes"] for v in files)
    report = {"status": "OK", "action": args.action, "files": len(files), "format": manifest["format"],
              "payload_bytes": total, "history": manifest["history"],
              "manifest_sha256": hashlib.sha256(_encode(manifest)).hexdigest()}
    pinned = getattr(args, "require_manifest", None)
    if pinned is not None and report["manifest_sha256"] != pinned:
        raise Blocked("BACKUP_MANIFEST_PIN_MISMATCH")
    report["required_mappings"] = [s["project_id"] for s in manifest["history"].get("projects", [])
                                   if s["directories"]]
    if not exporting:
        report["revision_check"] = "INCLUDED" if required else "NO_REFERENCE"
    if target is None:
        return report
    if exporting:
        # Compare lexically. A disconnected project volume must stay offline.
        projects = _registry(_roots(source)).load_for_registration(archived=True)
        for row in projects.values():
            for value in row["directories"]:
                old = Path(value)
                for path in (target, target.with_name(target.name + ".emh-partial")):
                    if path.is_relative_to(old) or old.is_relative_to(path):
                        raise Blocked("PROJECT_STATE_PATH_CONFLICT")
    mapping = None
    if not exporting:
        mapping = _mapping(stack, source, target, getattr(args, "mappings", None) or ())
        if mapping:
            report["mapped_projects"] = sorted(mapping[2])
    free = shutil.disk_usage(target.parent).free
    report.update(free_bytes=free, destination_writes_enabled=False)
    limit = getattr(args, "segment_bytes", None)
    refresh = getattr(args, "refresh_snapshot", False)
    extra = 0
    if limit is not None:
        if not 4096 <= limit <= 1 << 30:
            raise Blocked("INVALID_SEGMENT_BYTES")
        if CANONICAL + "journal-layout.json" in manifest["entries"]:
            raise Blocked("ALREADY_SEGMENTED")
        if not manifest["history"]["ingestion_count"]:
            raise Blocked("SEGMENTED_HISTORY_REQUIRED")
        extra = manifest["entries"][CANONICAL + "events.jsonl"]["bytes"]
        report["segment_bytes"] = limit
    if refresh:
        if CANONICAL + "journal-layout.json" not in manifest["entries"]:
            raise Blocked("SEGMENTED_JOURNAL_REQUIRED")
        report["refresh_snapshot"] = True
    if not getattr(args, "resume", False) and free < total + extra + len(_encode(manifest)):
        raise Blocked("INSUFFICIENT_FREE_SPACE")
    if args.action == "plan" or getattr(args, "dry_run", False):
        report["dry_run"] = True
        return report
    report.update(_publish(source if exporting else source / "state", target, manifest,
                           restore=not exporting, resume=args.resume, mapping=mapping,
                           locks=locks if exporting else None, segment_bytes=limit, refresh=refresh,
                           required_revision=required))
    if not exporting:
        report["next_step"] = "Verify the restored state, then rebind with the original owner credential."
    return report


def main(args):
    try:
        with ExitStack() as stack:
            result = _run(args, stack)
    except Exception as exc:
        # Avoid serializing file names, registry data, exception messages or secrets.
        reason = (str(exc) if isinstance(exc, Blocked) else
                  exc.code if isinstance(exc, (setup.StateGenesisError, ProjectRegistryError)) else
                  "BACKUP_IO_ERROR" if isinstance(exc, OSError) else "INVALID_WORKSPACE_OR_BACKUP")
        result = {"status": "BLOCKED", "reason_code": reason}
        if isinstance(exc, _StageMoveBlocked):
            result.update(step=exc.step, winerror=exc.winerror)
            result["next_step"] = (
                "Keep the partial copy. Only use --resume if the target is still absent "
                "and the original source, plan and mappings still match."
                if exc.retained else
                "The move outcome is uncertain. Check the target and keep the partial copy. "
                "Do not retry or overwrite it.")
        if reason == "REQUIRED_REVISION_NOT_FOUND":
            result["revision_check"] = "NOT_INCLUDED"
        if reason == "TARGET_PUBLISHED_CHECK_REQUIRED":
            result["next_step"] = "Target already published. Verify it before any further action."
        if reason == "RETENTION_PATH_TOO_LONG":
            result["next_step"] = ("Keep the interrupted copy. Restore from the verified backup "
                                   "to a shorter, unused local path without --resume.")
        if reason == "PROJECT_REMAP_INCOMPLETE":
            result["next_step"] = "Check backup verify required_mappings, then supply --map PROJECT_ID=PATH for each."
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["status"] == "OK" else 2
