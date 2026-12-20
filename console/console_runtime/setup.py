"""Pure read-only Setup root routing and state classification."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone

from ingestion.ids import ING_ID_RE
from runtime.checkpoint import CheckpointStore
from runtime.engine import JournalEngine
from runtime.ids import CHK_ID_RE, new_event_id, ulid
from runtime.journal import JournalStore
from runtime.replay_snapshot import snapshot_temporary
from runtime.segments import journal_files
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.readmodel_v2_sharded import ReadModelBuilderV2
from runtime.sqlite_projection import SQLiteProjection
from runtime.writer_lock import WriterAlreadyActiveError, WriterLock

from .actor_project_bindings import BINDING_FILENAME, BINDING_REGISTRY_VERSION
from .actor_project_bindings import ActorProjectBindingError, ActorProjectBindings
from .actor_registry import (
    AGENT_REGISTRY_VERSION, REGISTRY_FILENAME as ACTOR_REGISTRY,
    ActorRegistry, ActorRegistryError, normalize_actor_id,
)
from .paths import ResolvedEmhRoots
from .projects import (
    PROJECT_REGISTRY_VERSION, REGISTRY_FILENAME as PROJECT_REGISTRY,
    ProjectRegistry, ProjectRegistryError, ProjectResolutionError,
    resolve_project,
)
SCHEMA_VERSION = "EMH_SETUP_STATE_CLASSIFICATION_V1"
GENESIS_SCHEMA_VERSION = "EMH_STATE_GENESIS_V1"
PRODUCT_SCHEMA_VERSION = "EMH_SETUP_PRODUCT_RESULT_V1"
TRANSPORT_BINDING_REGISTRY = "transport-principal-bindings.json"
TRANSPORT_BINDING_STORE_VERSION = "EMH_TRANSPORT_PRINCIPAL_BINDINGS_V1"
STANDALONE_WRITE_AUTHORITY_FILE = "standalone-write-authority.json"
STANDALONE_WRITE_AUTHORITY_SCHEMA = "EMH_STANDALONE_WRITE_AUTHORITY_V1"
STANDALONE_ADMITTED_WRITE_TOOLS = ("emh_submit_engineering_receipt",)
STATE_CLASSES = (
    "ABSENT", "EMPTY", "RECOGNIZED_COMPLETE_EMH",
    "RECOGNIZED_PARTIAL_EMH", "UNKNOWN_CONTENT",
    "MIXED_RUNTIME_AND_STATE", "INVALID_REGISTRY",
    "CONFLICTING_CANONICAL_IDENTITY",
)
_MAX_SCAN_ENTRIES = 4096
_MAX_HISTORY_SCAN_ENTRIES = 1_000_000
_HISTORY_HASH = re.compile(r"[0-9a-f]{64}")
_DATA_ENTRIES = frozenset({
    "canonical-main", "readmodel", "candidates", "goal-ledger", "audit",
    "relation-work", "handoff",
})
_CONFIG_ENTRIES = frozenset({
    PROJECT_REGISTRY, ACTOR_REGISTRY, BINDING_FILENAME,
    TRANSPORT_BINDING_REGISTRY, STANDALONE_WRITE_AUTHORITY_FILE,
})
_RUN_ENTRIES = frozenset({
    "locks", "console.pid", "console.log", "mcp-gateway.pid",
    "mcp-gateway.log", "resident-state.json", "resident.log",
    "gateway-lifecycle.json", "gateway-lifecycle", "gateway-stop.request",
    "tunnel-generation.json", "tunnel-resident.log",
})
_CONSOLE_LIFECYCLE_CONTEXT_KEYS = frozenset({
    "lifecycle", "role", "expected_run_root", "expected_run_root_identity",
    "owner_sid", "allow_startup_failure",
})
_CONSOLE_ALLOWED_LIFECYCLES = frozenset({"NORMAL_FULL_UPGRADE"})
_CONSOLE_WRITE_TOKEN_FILE = "write_token"
_CONSOLE_STARTUP_FAILURE_FILE = "console-startup-failure.json"
_CONSOLE_WRITE_TOKEN_MAX_BYTES = 128
_CONSOLE_STARTUP_FAILURE_MAX_BYTES = 2048
_CONSOLE_STARTUP_STAGES = frozenset((
    "CONTROL_READ", "ROLE_ADMISSION", "CREDENTIAL_CHECK",
    "LOGGER", "APP_GRAPH", "PID", "SOCKET", "SERVE",
))
_CONSOLE_STARTUP_CLASSES = frozenset((
    "InstallationError", "WindowsInstallationError",
    "WriterAlreadyActiveError", "SecurityError", "OSError", "PermissionError",
    "FileNotFoundError", "RuntimeError", "ValueError",
))
_CONSOLE_STARTUP_CODES = frozenset((
    "UPGRADE_ENTRY_TIMEOUT", "UPGRADE_ENTRY_REVOKED",
    "UPGRADE_ENTRY_INSTANCE_CHANGED", "UPGRADE_ENTRY_CONTROL_CHANGED",
    "UPGRADE_RUNTIME_NOT_READY", "CONTROL_LOCK_NOT_REENTRANT",
    "RESTART_ENTRY_TASK_IDENTITY_INVALID", "RESTART_EXISTING_CREDENTIAL_REQUIRED",
    "CONTROL_RECORD_INVALID", "RESTART_POLICY_ABSENT",
    "ROOT_RELOCATION_ENTRY_CONTROLLER_NOT_RETAINED",
))
_CONSOLE_STARTUP_FILES = frozenset((
    "console/console_runtime/server.py",
    "console/console_runtime/installation.py",
    "console/console_runtime/security.py",
    "console/console_runtime/committed_upgrade.py",
    "console/console_runtime/same_selection_recovery.py",
    "console/console_runtime/root_relocation.py",
    "console/console_runtime/windows_installation.py",
))
# Any read, write, execute, delete, ACL, or generic permission for an untrusted
# SID on a private local credential file must fail closed.
_PRIVATE_CREDENTIAL_DISALLOWED_RIGHTS = (
    0x80000000 | 0x40000000 | 0x20000000 | 0x10000000
    | 0x02000000 | 0x01000000 | 0x000F0000 | 0x000001FF
)
_CANONICAL_ENTRIES = frozenset({
    "events.jsonl", "journal_head.json", "checkpoints",
    "journal-layout.json", "replay-snapshot.json",
    "checkpoint_head.json", "canonical_projection.sqlite3",
    "fts5_discovery.sqlite3", "ingestion", "evidence", "writer.lock",
})
_RUNTIME_FINGERPRINTS = frozenset({
    "runtime-manifest.json", "python311._pth", "python311.zip", "python.exe",
})
_PERSISTENT_ROOT_MARKERS = frozenset({
    "canonical-main", "candidates", "goal-ledger", "audit",
    "relation-work", "handoff", PROJECT_REGISTRY, ACTOR_REGISTRY,
    BINDING_FILENAME, TRANSPORT_BINDING_REGISTRY,
    "candidates.jsonl", "goal-ledger.jsonl",
})


class _ClassificationIssue(Exception):
    def __init__(self, state_class, reason_code, evidence=None):
        super().__init__(reason_code)
        self.state_class = state_class
        self.reason_code = reason_code
        self.evidence = evidence or {}


class StateGenesisError(ValueError):
    def __init__(self, code, message, *, evidence=None):
        super().__init__(message)
        self.code = code
        self.evidence = evidence or {}


class SetupProductError(ValueError):
    """Bounded product failure without raw exception or secret payloads."""

    def __init__(self, code, failure_class, *, evidence=None, exit_code=2):
        super().__init__(code)
        self.code = code
        self.failure_class = failure_class
        self.evidence = evidence or {}
        self.exit_code = exit_code


def _key(path):
    return os.path.normcase(str(Path(path).resolve(strict=False)))


def _within(path, root):
    try:
        Path(path).resolve(strict=False).relative_to(Path(root).resolve(strict=False))
        return True
    except ValueError:
        return False


def _same_existing(left, right):
    if not Path(left).exists() or not Path(right).exists():
        return False
    try:
        return os.path.samefile(left, right)
    except OSError as exc:
        raise _ClassificationIssue(
            "MIXED_RUNTIME_AND_STATE", "ROOT_ALIAS_AMBIGUOUS",
            {"error_type": type(exc).__name__}) from exc


def _validate_roots(roots):
    state = roots.state_root
    for name, path in (
            ("data_root", roots.data_root), ("config_root", roots.config_root),
            ("run_root", roots.run_root)):
        if not _within(path, state) or _key(path) == _key(state):
            raise _ClassificationIssue(
                "MIXED_RUNTIME_AND_STATE", "ROOT_OVERLAP",
                {"root": name, "relation": "OUTSIDE_OR_EQUAL_STATE_ROOT"})

    derived = (
        ("data_root", roots.data_root), ("config_root", roots.config_root),
        ("run_root", roots.run_root),
    )
    for index, (left_name, left) in enumerate(derived):
        for right_name, right in derived[index + 1:]:
            if (_key(left) == _key(right) or _within(left, right)
                    or _within(right, left) or _same_existing(left, right)):
                raise _ClassificationIssue(
                    "MIXED_RUNTIME_AND_STATE", "ROOT_ALIAS_AMBIGUOUS",
                    {"roots": sorted((left_name, right_name))})

    for product_name, product in (
            ("install_root", roots.install_root),
            ("resource_root", roots.resource_root)):
        if (_key(product) == _key(state) or _within(product, state)
                or _within(state, product) or _same_existing(product, state)):
            raise _ClassificationIssue(
                "MIXED_RUNTIME_AND_STATE", "ROOT_OVERLAP",
                {"root": product_name, "relation": "PRODUCT_STATE_OVERLAP"})


def _history_scan_entry(parts, directory):
    """Recognize only the high-cardinality storage paths relative to data_root.

    The budget is about names and types, not content integrity. Checkpoint,
    journal and receipt verification remain with their respective readers.
    """
    if parts[:2] == ("canonical-main", "events.jsonl"):
        return (not directory and len(parts) == 3
                and re.fullmatch(r"[0-9]{16}\.jsonl", parts[2]) is not None)
    if parts[:2] == ("candidates", "producer-operation-locks"):
        return (len(parts) == (3 if directory else 4)
                and (directory or parts[3] == "writer.lock")
                and _HISTORY_HASH.fullmatch(parts[2]) is not None)
    if parts[:3] == ("canonical-main", "ingestion", "evidence"):
        return (len(parts) == (4 if directory else 5)
                and (directory or parts[4] in ("source.bin", "meta.json"))
                and _HISTORY_HASH.fullmatch(parts[3]) is not None)
    if directory or not parts[-1].endswith(".json"):
        return False
    stem = parts[-1][:-5]
    if parts[:-1] == ("canonical-main", "checkpoints"):
        return (stem.startswith("checkpoint-")
                and CHK_ID_RE.fullmatch(stem.removeprefix("checkpoint-")) is not None)
    return (len(parts) == 5 and parts[:3] == ("canonical-main", "ingestion", "ingestion")
            and parts[3] in ("receipts", "envelopes")
            and ING_ID_RE.fullmatch(stem) is not None)


def _bounded_tree(roots):
    """Inspect every entry, including history. Never follow links or skip unreadable trees."""
    ordinary = history = 0
    pending = [roots.state_root]
    try:
        while pending:
            folder = pending.pop()
            try:
                parts = folder.relative_to(roots.data_root).parts
            except ValueError:
                parts = None
            with os.scandir(folder) as entries:
                for item in entries:
                    info = item.stat(follow_symlinks=False)
                    directory = stat.S_ISDIR(info.st_mode)
                    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                            or not (directory or stat.S_ISREG(info.st_mode))):
                        raise _ClassificationIssue("UNKNOWN_CONTENT", "UNSAFE_STATE_ENTRY")
                    # Check runtime fingerprints before assigning a scan budget.
                    yield folder, item.name
                    if parts is not None and _history_scan_entry((*parts, item.name), directory):
                        history += 1
                        if history > _MAX_HISTORY_SCAN_ENTRIES:
                            raise _ClassificationIssue(
                                "UNKNOWN_CONTENT", "STATE_HISTORY_SCAN_BOUND_EXCEEDED",
                                {"max_entries": _MAX_HISTORY_SCAN_ENTRIES})
                    else:
                        ordinary += 1
                        if ordinary > _MAX_SCAN_ENTRIES:
                            raise _ClassificationIssue(
                                "UNKNOWN_CONTENT", "STATE_SCAN_BOUND_EXCEEDED",
                                {"max_entries": _MAX_SCAN_ENTRIES})
                    if directory:
                        pending.append(folder / item.name)
    except OSError as exc:
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "STATE_ROOT_UNREADABLE",
            {"error_type": type(exc).__name__}) from exc


def _runtime_material_in_state(roots):
    if not roots.state_root.is_dir():
        return None
    for folder, name in _bounded_tree(roots):
        folded = name.casefold()
        if (folded in _RUNTIME_FINGERPRINTS
                or (folded == "emh.py" and folder.parent == roots.state_root
                    and folder.name.casefold() == "console")):
            return (folder / name).relative_to(roots.state_root).as_posix()
    return None


def _persistent_material_in_product_root(root):
    root = Path(root)
    if not root.is_dir():
        return None
    try:
        for marker in sorted(_PERSISTENT_ROOT_MARKERS):
            if (root / marker).exists():
                return marker
        legacy = root / "console" / "run"
        if legacy.is_dir():
            for marker in sorted(_PERSISTENT_ROOT_MARKERS):
                if (legacy / marker).exists():
                    return "console/run/%s" % marker
    except OSError as exc:
        raise _ClassificationIssue(
            "MIXED_RUNTIME_AND_STATE", "PRODUCT_ROOT_UNREADABLE",
            {"error_type": type(exc).__name__}) from exc
    return None


def _read_registry(path, version, collection, *, version_field="registry_version"):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_DUPLICATE_KEY",
                {"registry": Path(path).name})
        return result

    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique)
    except json.JSONDecodeError as exc:
        raise _ClassificationIssue(
            "INVALID_REGISTRY", "REGISTRY_INVALID_JSON",
            {"registry": Path(path).name}) from exc
    except OSError as exc:
        raise _ClassificationIssue(
            "INVALID_REGISTRY", "REGISTRY_UNREADABLE",
            {"registry": Path(path).name, "error_type": type(exc).__name__}) from exc
    if not isinstance(value, dict):
        raise _ClassificationIssue(
            "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
            {"registry": Path(path).name})
    if value.get(version_field) != version:
        raise _ClassificationIssue(
            "INVALID_REGISTRY", "REGISTRY_UNSUPPORTED_VERSION",
            {"registry": Path(path).name})
    body = value.get(collection)
    expected = list if collection == "bindings" else dict
    if not isinstance(body, expected):
        raise _ClassificationIssue(
            "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
            {"registry": Path(path).name})
    return body


def _validate_registries(config_root, *, snapshot=None):
    required = (
        (PROJECT_REGISTRY, PROJECT_REGISTRY_VERSION, "projects"),
        (ACTOR_REGISTRY, AGENT_REGISTRY_VERSION, "actors"),
        (BINDING_FILENAME, BINDING_REGISTRY_VERSION, "bindings"),
    )
    if not Path(config_root).is_dir():
        return False
    loaded = {}
    for name, version, collection in required:
        path = Path(config_root) / name
        if path.exists():
            loaded[name] = _read_registry(path, version, collection)
    missing = [name for name, _version, _collection in required
               if not (Path(config_root) / name).is_file()]
    if missing:
        return False
    projects = loaded[PROJECT_REGISTRY]
    actors = loaded[ACTOR_REGISTRY]
    bindings = loaded[BINDING_FILENAME]
    transport_path = Path(config_root) / TRANSPORT_BINDING_REGISTRY
    if transport_path.exists():
        _read_registry(
            transport_path, TRANSPORT_BINDING_STORE_VERSION, "bindings",
            version_field="store_version")

    directories = {}
    for project_id, record in projects.items():
        if (not isinstance(project_id, str) or not project_id.startswith("project:")
                or not isinstance(record, dict)):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                {"registry": PROJECT_REGISTRY})
        if record.get("project_id") not in (None, project_id):
            raise _ClassificationIssue(
                "CONFLICTING_CANONICAL_IDENTITY", "PROJECT_IDENTITY_CONFLICT",
                {"registry": PROJECT_REGISTRY})
        project_directories = record.get("directories", [])
        if not isinstance(project_directories, list):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                {"registry": PROJECT_REGISTRY})
        for directory in project_directories:
            if not isinstance(directory, str) or not directory:
                raise _ClassificationIssue(
                    "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                    {"registry": PROJECT_REGISTRY})
            identity = os.path.normcase(os.path.abspath(directory))
            owner = directories.setdefault(identity, project_id)
            if owner != project_id:
                raise _ClassificationIssue(
                    "CONFLICTING_CANONICAL_IDENTITY",
                    "PROJECT_DIRECTORY_IDENTITY_CONFLICT",
                    {"registry": PROJECT_REGISTRY})

    for actor_id, record in actors.items():
        if not isinstance(actor_id, str) or not isinstance(record, dict):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                {"registry": ACTOR_REGISTRY})
        if (record.get("actor_id") not in (None, actor_id)
                or record.get("agent_id") not in (None, actor_id)):
            raise _ClassificationIssue(
                "CONFLICTING_CANONICAL_IDENTITY", "ACTOR_IDENTITY_CONFLICT",
                {"registry": ACTOR_REGISTRY})

    seen = set()
    for binding in bindings:
        if not isinstance(binding, dict):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                {"registry": BINDING_FILENAME})
        identity = (binding.get("actor_id"), binding.get("project_id"))
        if not all(isinstance(value, str) and value for value in identity):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                {"registry": BINDING_FILENAME})
        if identity in seen or identity[0] not in actors or identity[1] not in projects:
            raise _ClassificationIssue(
                "CONFLICTING_CANONICAL_IDENTITY", "BINDING_IDENTITY_CONFLICT",
                {"registry": BINDING_FILENAME})
        seen.add(identity)
    if snapshot is not None:
        snapshot.update(loaded)
    return True


def _canonical_complete(canonical_root, *, history=None):
    root = Path(canonical_root)
    if not root.exists():
        return False
    if not root.is_dir():
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "CANONICAL_ROOT_NOT_DIRECTORY")
    try:
        unknown = sorted(path.name for path in root.iterdir()
                         if path.name not in _CANONICAL_ENTRIES and not snapshot_temporary(path))
    except OSError as exc:
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "CANONICAL_ROOT_UNREADABLE",
            {"error_type": type(exc).__name__}) from exc
    if unknown:
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "UNKNOWN_CANONICAL_CONTENT",
            {"entries": unknown[:32]})
    try:
        if history is None:
            checkpoint = CheckpointStore(str(root)).load(read_only=True)
            committed = None if checkpoint is None else checkpoint.get("event_count")
            events, _head, _stats = JournalStore(str(root)).load(
                committed_event_count=committed, read_only=True)
        else:
            # Backup also needs full replay and the corresponding verified
            # checkpoints. Use this same read for the layout consistency check.
            history.update(_replay_identity(root, include_index=True))
            checkpoint, events = history["checkpoint"], history["events"]
    except Exception as exc:
        raise _ClassificationIssue(
            "CONFLICTING_CANONICAL_IDENTITY", "CANONICAL_AUTHORITY_INVALID",
            {"error_type": type(exc).__name__}) from exc
    if checkpoint is None or not events:
        return False
    if (checkpoint.get("event_count") != len(events)
            or checkpoint.get("last_event_id") != events[-1].get("event_id")
            or checkpoint.get("last_event_digest") != events[-1].get("event_digest")
            or checkpoint.get("last_event_sequence") != events[-1].get("sequence_number")):
        raise _ClassificationIssue(
            "CONFLICTING_CANONICAL_IDENTITY", "CANONICAL_CHECKPOINT_CONFLICT")
    return True


def _unknown_entries(root, allowed):
    root = Path(root)
    if not root.exists():
        return []
    if not root.is_dir():
        return [root.name]
    try:
        return sorted(path.name for path in root.iterdir()
                      if path.name not in allowed)
    except OSError as exc:
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "STATE_ROOT_UNREADABLE",
            {"error_type": type(exc).__name__}) from exc


def _recognized_run_discovery(path):
    from .distribution import validate_discovery_locator
    from .installation import InstallationError

    # This record is local Gateway output. Its CLI path is descriptive and
    # never selects a managed control root or grants standalone authority.
    try:
        limit = 32 * 1024
        named = _assert_regular_non_alias(path, max_bytes=limit, code="RUN_DISCOVERY_INVALID")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(named, opened) or opened.st_nlink != 1:
                return False
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            return False
        state, record, _reason = validate_discovery_locator(json.loads(raw.decode("utf-8")))
        if state != "VALID":
            return False
        entry = Path(record["cli_entry"])
        return (entry.is_absolute() and not entry.as_posix().startswith("//")
                and ".." not in entry.parts and "\x00" not in record["cli_entry"])
    except (InstallationError, OSError, ValueError, RecursionError):
        # A malformed or unreadable object keeps its UNKNOWN_STATE_CONTENT classification.
        return False


def _decision(roots, state_class, reason_codes, evidence):
    allowed = state_class in ("ABSENT", "EMPTY")
    resume = state_class == "RECOGNIZED_PARTIAL_EMH"
    blocked = state_class in (
        "UNKNOWN_CONTENT", "MIXED_RUNTIME_AND_STATE", "INVALID_REGISTRY",
        "CONFLICTING_CANONICAL_IDENTITY",
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "BLOCKED" if blocked else "OK",
        "state_class": state_class,
        "setup_allowed": allowed,
        "resume_allowed": resume,
        "recommended_action": {
            "ABSENT": "INITIALIZATION_MAY_BE_ALLOWED",
            "EMPTY": "INITIALIZATION_MAY_BE_ALLOWED",
            "RECOGNIZED_COMPLETE_EMH": "SAFE_NO_OP_OR_STATUS",
            "RECOGNIZED_PARTIAL_EMH": "BOUNDED_RESUME_CANDIDATE",
        }.get(state_class, "FAIL_CLOSED"),
        "reason_codes": sorted(set(reason_codes)),
        "state_root": str(roots.state_root),
        "roots": roots.as_dict(),
        "evidence": evidence,
    }


def _validate_console_lifecycle_context(roots, context):
    """Validate an explicit product-verified Console lifecycle context (read-only)."""
    if context is None:
        return None
    if (not isinstance(context, dict)
            or set(context) != _CONSOLE_LIFECYCLE_CONTEXT_KEYS
            or context["lifecycle"] not in _CONSOLE_ALLOWED_LIFECYCLES
            or context["role"] != "console"
            or not isinstance(context["expected_run_root"], str)
            or not context["expected_run_root"]
            or not Path(context["expected_run_root"]).is_absolute()
            or _key(context["expected_run_root"]) != _key(roots.run_root)
            or not isinstance(context["owner_sid"], str)
            or not context["owner_sid"]
            or not isinstance(context["allow_startup_failure"], bool)):
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "CONSOLE_LIFECYCLE_CONTEXT_INVALID")
    expected_identity = context["expected_run_root_identity"]
    if (not isinstance(expected_identity, (list, tuple))
            or len(expected_identity) != 2
            or any(type(item) is not int for item in expected_identity)
            or expected_identity[1] <= 0):
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "CONSOLE_LIFECYCLE_CONTEXT_INVALID")
    if sys.platform == "win32":
        from . import windows_installation as windows
        if context["owner_sid"] != windows.current_sid():
            raise _ClassificationIssue(
                "UNKNOWN_CONTENT", "CONSOLE_LIFECYCLE_CONTEXT_INVALID")
    try:
        run_info = os.lstat(roots.run_root)
    except OSError as exc:
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "CONSOLE_LIFECYCLE_CONTEXT_INVALID",
            {"error_type": type(exc).__name__}) from exc
    if (not stat.S_ISDIR(run_info.st_mode)
            or roots.run_root.is_symlink()
            or (getattr(run_info, "st_file_attributes", 0) & 0x400)
            or (run_info.st_dev, run_info.st_ino) != tuple(expected_identity)):
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "CONSOLE_LIFECYCLE_CONTEXT_INVALID")
    return {
        "lifecycle": context["lifecycle"],
        "role": context["role"],
        "expected_run_root": context["expected_run_root"],
        "expected_run_root_identity": list(expected_identity),
        "owner_sid": context["owner_sid"],
        "allow_startup_failure": context["allow_startup_failure"],
    }


def _assert_regular_non_alias(path, *, max_bytes, code):
    """Verify path is a regular, non-symlink, non-reparse, non-hardlink file."""
    from .installation import InstallationError
    info = os.lstat(path)
    if (not stat.S_ISREG(info.st_mode)
            or path.is_symlink()
            or (getattr(info, "st_file_attributes", 0) & 0x400)
            or info.st_nlink != 1
            or info.st_size <= 0
            or info.st_size > max_bytes):
        raise InstallationError(code)
    return info


def _validate_descriptor_acl(descriptor, *, owner_sid=None, private=False):
    """Validate an already-fetched Windows security descriptor (read-only)."""
    from .installation import InstallationError, windows
    import win32security as security
    if private:
        trusted = {owner_sid, "S-1-5-18", "S-1-5-32-544"}
        owner = security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
        if owner not in trusted:
            raise InstallationError("CONSOLE_CREDENTIAL_UNTRUSTED_OWNER")
        control, _revision = descriptor.GetSecurityDescriptorControl()
        if not (control & security.SE_DACL_PROTECTED):
            raise InstallationError("CONSOLE_CREDENTIAL_ACL_NOT_PROTECTED")
        acl = descriptor.GetSecurityDescriptorDacl()
        if acl is None:
            raise InstallationError("CONSOLE_CREDENTIAL_NULL_DACL")
        trusted_allow = False
        for index in range(acl.GetAceCount()):
            (kind, flags), rights, sid = acl.GetAce(index)
            if flags & 0x8:  # INHERIT_ONLY_ACE has no rights on this file object.
                continue
            if kind not in (0, 1):
                raise InstallationError("CONSOLE_CREDENTIAL_UNSUPPORTED_ACE")
            sid_str = security.ConvertSidToStringSid(sid)
            if kind == 0:
                if sid_str not in trusted and (rights & _PRIVATE_CREDENTIAL_DISALLOWED_RIGHTS):
                    raise InstallationError("CONSOLE_CREDENTIAL_UNTRUSTED_READER")
                if sid_str in trusted and rights:
                    trusted_allow = True
        if not trusted_allow:
            raise InstallationError("CONSOLE_CREDENTIAL_ACL_EMPTY")
        return
    trusted = {windows.current_sid(), "S-1-5-18", "S-1-5-32-544",
               "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"}
    owner = security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
    if owner not in trusted:
        raise InstallationError("UNTRUSTED_PATH_OWNER")
    acl = descriptor.GetSecurityDescriptorDacl()
    if acl is None:
        raise InstallationError("NULL_DACL_REJECTED")
    write_mask = (0x10000000 | 0x40000000 | 0x10000 | 0x40000 | 0x80000 | 0x40
                  | 0x2 | 0x4 | 0x10 | 0x100)
    for index in range(acl.GetAceCount()):
        (kind, flags), rights, sid = acl.GetAce(index)
        if flags & 0x8:
            continue
        if kind not in (0, 1):
            raise InstallationError("UNSUPPORTED_ACL_ACE")
        if kind == 0 and (rights & write_mask) and security.ConvertSidToStringSid(sid) not in trusted:
            raise InstallationError("CROSS_USER_WRITABLE_PATH")


def _windows_handle_identity(handle):
    """Use Python's full lstat identity format without opening the path again."""
    import msvcrt
    import win32api
    import win32con

    process = win32api.GetCurrentProcess()
    duplicate = win32api.DuplicateHandle(
        process, handle, process, 0, False, win32con.DUPLICATE_SAME_ACCESS)
    try:
        fd = msvcrt.open_osfhandle(int(duplicate), os.O_RDONLY | os.O_BINARY)
    except BaseException:
        duplicate.Close()
        raise
    duplicate.Detach()  # The descriptor now owns only the duplicate.
    try:
        opened = os.fstat(fd)
        return opened.st_dev, opened.st_ino
    finally:
        os.close(fd)


def _read_verified_single_object(path, *, max_bytes, code, private_owner_sid=None):
    """Verify file identity, non-alias/non-reparse, ACL, and read bytes on ONE opened object."""
    from .installation import InstallationError
    lstat_info = _assert_regular_non_alias(path, max_bytes=max_bytes, code=code)
    if sys.platform == "win32":
        import win32file
        import win32security as security
        # FILE_READ_DATA (0x1) | FILE_READ_ATTRIBUTES (0x80) | READ_CONTROL (0x20000)
        desired = 0x00000001 | 0x00000080 | 0x00020000
        share = 0x1 | 0x2 | 0x4  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
        # FILE_FLAG_OPEN_REPARSE_POINT (0x00200000): never follow a reparse point.
        handle = win32file.CreateFile(
            os.fspath(path), desired, share, None,
            win32file.OPEN_EXISTING, 0x00200000, None)
        try:
            (attrs, _ct, _at, _wt, vol_serial, size_hi, size_lo,
             nlinks, idx_hi, idx_lo) = win32file.GetFileInformationByHandle(handle)
            # Preserve the historical credential record. Its 32-bit volume
            # serial cannot be compared to Python 3.12's wider st_dev.
            vol_u32 = vol_serial & 0xFFFFFFFF
            file_size = ((size_hi & 0xFFFFFFFF) << 32) | (size_lo & 0xFFFFFFFF)
            file_index = ((idx_hi & 0xFFFFFFFF) << 32) | (idx_lo & 0xFFFFFFFF)
            if ((attrs & 0x10)      # FILE_ATTRIBUTE_DIRECTORY
                    or (attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
                    or nlinks != 1
                    or file_size <= 0
                    or file_size > max_bytes
                    or _windows_handle_identity(handle) != (lstat_info.st_dev, lstat_info.st_ino)):
                raise InstallationError(code)
            descriptor = security.GetSecurityInfo(
                handle, security.SE_FILE_OBJECT,
                security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION)
            _validate_descriptor_acl(
                descriptor, owner_sid=private_owner_sid,
                private=(private_owner_sid is not None))
            hr, raw = win32file.ReadFile(handle, max_bytes + 1)
            if hr != 0 or not raw or len(raw) > max_bytes:
                raise InstallationError(code)
            return raw, [vol_u32, file_index]
        finally:
            win32file.CloseHandle(handle)
    fd = os.open(os.fspath(path), os.O_RDONLY)
    try:
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (lstat_info.st_dev, lstat_info.st_ino)
                or opened.st_nlink != 1
                or opened.st_size <= 0
                or opened.st_size > max_bytes):
            raise InstallationError(code)
        if private_owner_sid is not None and (opened.st_mode & 0o077):
            raise InstallationError("CONSOLE_CREDENTIAL_UNTRUSTED_READER")
        raw = os.read(fd, max_bytes + 1)
    finally:
        os.close(fd)
    if not raw or len(raw) > max_bytes:
        raise InstallationError(code)
    return raw, [opened.st_dev, opened.st_ino]


def _read_verified_console_write_token(roots, owner_sid):
    """Verify and read write_token on a single opened handle without exposing secrets."""
    from .installation import InstallationError, windows
    from .security import TOKEN_RE
    token_file = roots.run_root / _CONSOLE_WRITE_TOKEN_FILE
    if not token_file.exists() and not token_file.is_symlink():
        return None
    if sys.platform == "win32":
        windows.assert_regular(roots.run_root)
        windows.assert_acl(roots.run_root)
    raw, file_identity = _read_verified_single_object(
        token_file, max_bytes=_CONSOLE_WRITE_TOKEN_MAX_BYTES,
        code="CONSOLE_CREDENTIAL_INVALID", private_owner_sid=owner_sid)
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise InstallationError("CONSOLE_CREDENTIAL_FORMAT_INVALID") from exc
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    if not TOKEN_RE.fullmatch(text):
        raise InstallationError("CONSOLE_CREDENTIAL_FORMAT_INVALID")
    return text, file_identity


def _validate_console_write_token(roots, owner_sid):
    """Strictly validate an existing Console write_token without reading secrets into diagnostics."""
    _read_verified_console_write_token(roots, owner_sid)


def _validate_console_startup_failure(roots):
    """Strictly validate an existing console-startup-failure.json against server.py producer schema."""
    from .installation import InstallationError, windows
    diag_file = roots.run_root / _CONSOLE_STARTUP_FAILURE_FILE
    if not diag_file.exists() and not diag_file.is_symlink():
        return
    if sys.platform == "win32":
        windows.assert_regular(roots.run_root)
        windows.assert_acl(roots.run_root)
    raw, _file_identity = _read_verified_single_object(
        diag_file, max_bytes=_CONSOLE_STARTUP_FAILURE_MAX_BYTES,
        code="CONSOLE_DIAGNOSTIC_INVALID", private_owner_sid=None)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallationError("CONSOLE_DIAGNOSTIC_FORMAT_INVALID") from exc
    if (not isinstance(value, dict)
            or set(value) != {"status", "pid", "stage", "error_class", "reason_code", "frames"}
            or value["status"] != "FAILED"
            or type(value["pid"]) is not int or value["pid"] <= 0
            or value["stage"] not in (_CONSOLE_STARTUP_STAGES | {"UNKNOWN"})
            or value["error_class"] not in (_CONSOLE_STARTUP_CLASSES | {"Exception"})
            or value["reason_code"] not in (_CONSOLE_STARTUP_CODES | {"WRITER_ALREADY_ACTIVE", "UNCLASSIFIED"})
            or not isinstance(value["frames"], list)
            or len(value["frames"]) > 6):
        raise InstallationError("CONSOLE_DIAGNOSTIC_FORMAT_INVALID")
    for frame in value["frames"]:
        if (not isinstance(frame, dict)
                or set(frame) != {"file", "line"}
                or frame["file"] not in _CONSOLE_STARTUP_FILES
                or type(frame["line"]) is not int
                or frame["line"] <= 0
                or frame["line"] >= 10000000):
            raise InstallationError("CONSOLE_DIAGNOSTIC_FORMAT_INVALID")


def _validate_lifecycle_content(roots, *, console_lifecycle_context=None):
    """Recognize owned formats, not merely filenames, without repairing them."""
    from . import gateway_lifecycle as lifecycle
    from .distribution import DistributionRoots
    from .installation import read_record, validate_stop_request, InstallationError
    from . import generation_convergence as generations
    try:
        distribution = DistributionRoots(roots.install_root, roots.resource_root,
            roots.data_root, roots.run_root, roots.config_root)
        tunnel = roots.run_root / "tunnel-generation.json"
        if tunnel.exists():
            from .installation import _attested_child_identity, _attested_ancestry
            if tunnel.is_symlink() or not tunnel.is_file() or tunnel.stat().st_size > 16384:
                raise InstallationError("TUNNEL_ATTESTATION_FORMAT_INVALID")
            value = read_record(tunnel)
            if (not isinstance(value, dict) or set(value) != {"version", "wrapper_pid",
                    "wrapper_creation_time", "child_pid", "child_identity", "child_ancestry",
                    "bundled_cloudflared", "generation_id", "external_dependency_contract_sha256",
                    "external_dependency_root"}
                    or value["version"] != "EMH_TUNNEL_RUNTIME_ATTESTATION_V3"
                    or any(type(value[k]) is not int or value[k] <= 0 for k in
                           ("wrapper_pid", "wrapper_creation_time", "child_pid"))
                    or _attested_child_identity(value["child_identity"]) is None
                    or _attested_ancestry(value["child_ancestry"]) is None
                    or value["child_pid"] != value["child_identity"]["pid"]
                    or value["wrapper_pid"] != value["child_identity"]["parent_pid"]
                    or value["wrapper_pid"] == value["child_pid"]
                    or any(not isinstance(value[k], str) or len(value[k]) != 64
                           or any(c not in "0123456789abcdef" for c in value[k])
                           for k in ("generation_id", "external_dependency_contract_sha256"))):
                raise InstallationError("TUNNEL_ATTESTATION_FORMAT_INVALID")
            generations.validate_bundled_cloudflared(value["bundled_cloudflared"])
            generations.validate_external_dependency_root(value["external_dependency_root"])
            # Recognition only. Installation independently observes live process
            # identities, carrier bytes and dependencies before FULL admission.
        state = roots.run_root / lifecycle.STATE_FILE
        if state.exists():
            if state.is_symlink() or state.stat().st_size > 128 * 1024:
                raise InstallationError("LIFECYCLE_STATE_INVALID")
            lifecycle._read_state(distribution)
        stop = roots.run_root / lifecycle.STOP_FILE
        if stop.exists():
            if stop.is_symlink():
                raise InstallationError("STOP_REQUEST_INVALID")
            validate_stop_request(read_record(stop))
        directory = roots.run_root / lifecycle.CONTROL_DIR
        if directory.exists():
            # Historical lifecycle only owned its OS writer lock in this root.
            # An unknown nested payload is not an installation control record.
            if not directory.is_dir() or directory.is_symlink():
                raise InstallationError("LIFECYCLE_DIRECTORY_INVALID")
            if any(p.name != "writer.lock" or not p.is_file() or p.is_symlink()
                   or p.stat().st_size > 4096 for p in directory.iterdir()):
                raise InstallationError("LIFECYCLE_DIRECTORY_CONTENT_UNKNOWN")
        if console_lifecycle_context is not None:
            _validate_console_write_token(roots, console_lifecycle_context["owner_sid"])
            if console_lifecycle_context["allow_startup_failure"]:
                _validate_console_startup_failure(roots)
    except (OSError, ValueError, TypeError, KeyError, InstallationError,
            lifecycle.GatewayLifecycleError, generations.GenerationConvergenceError) as exc:
        raise _ClassificationIssue("UNKNOWN_CONTENT", "LIFECYCLE_CONTENT_INVALID",
            {"error_code": getattr(exc, "code", type(exc).__name__)}) from exc


def classify_setup_state(roots, *, console_lifecycle_context=None):
    """Classify one explicit Setup layout without creating or repairing it."""
    return _classify_setup_state(roots, console_lifecycle_context=console_lifecycle_context)


def _classify_setup_state(roots, *, console_lifecycle_context=None, history=None):
    if not isinstance(roots, ResolvedEmhRoots):
        raise TypeError("roots must be ResolvedEmhRoots")
    try:
        _validate_roots(roots)
        for name, root in (
                ("install_root", roots.install_root),
                ("resource_root", roots.resource_root)):
            marker = _persistent_material_in_product_root(root)
            if marker is not None:
                raise _ClassificationIssue(
                    "MIXED_RUNTIME_AND_STATE", "PERSISTENT_STATE_IN_PRODUCT_ROOT",
                    {"root": name, "marker": marker})
        if not roots.state_root.exists():
            return _decision(roots, "ABSENT", ["STATE_ROOT_ABSENT"], [])
        if not roots.state_root.is_dir():
            raise _ClassificationIssue(
                "UNKNOWN_CONTENT", "STATE_ROOT_NOT_DIRECTORY")
        try:
            top_entries = sorted(roots.state_root.iterdir(), key=lambda item: item.name.casefold())
        except OSError as exc:
            raise _ClassificationIssue(
                "UNKNOWN_CONTENT", "STATE_ROOT_UNREADABLE",
                {"error_type": type(exc).__name__}) from exc
        if not top_entries:
            return _decision(roots, "EMPTY", ["STATE_ROOT_EMPTY"], [])

        runtime_marker = _runtime_material_in_state(roots)
        if runtime_marker is not None:
            raise _ClassificationIssue(
                "MIXED_RUNTIME_AND_STATE", "PRODUCT_RUNTIME_IN_STATE_ROOT",
                {"marker": runtime_marker})
        run_state_marker = _persistent_material_in_product_root(roots.run_root)
        if run_state_marker is not None:
            raise _ClassificationIssue(
                "MIXED_RUNTIME_AND_STATE", "PERSISTENT_STATE_IN_RUN_ROOT",
                {"marker": run_state_marker})
        verified_console = _validate_console_lifecycle_context(
            roots, console_lifecycle_context)
        allowed_run = _RUN_ENTRIES
        if verified_console is not None:
            extra_run = {_CONSOLE_WRITE_TOKEN_FILE}
            if verified_console["allow_startup_failure"]:
                extra_run.add(_CONSOLE_STARTUP_FAILURE_FILE)
            allowed_run = _RUN_ENTRIES | extra_run
        routed_top = {
            root.relative_to(roots.state_root).parts[0]
            for root in (roots.data_root, roots.config_root, roots.run_root)
        }
        unknown_top = sorted(
            path.name for path in top_entries if path.name not in routed_top)
        unknown_data = _unknown_entries(roots.data_root, _DATA_ENTRIES)
        unknown_config = _unknown_entries(roots.config_root, _CONFIG_ENTRIES)
        unknown_run = _unknown_entries(roots.run_root, allowed_run)
        if ("discovery.json" in unknown_run
                and _recognized_run_discovery(roots.run_root / "discovery.json")):
            unknown_run.remove("discovery.json")
        unknown = unknown_top + unknown_data + unknown_config + unknown_run
        if unknown:
            raise _ClassificationIssue(
                "UNKNOWN_CONTENT", "UNKNOWN_STATE_CONTENT",
                {"entries": unknown[:32]})

        _validate_lifecycle_content(
            roots, console_lifecycle_context=verified_console)
        registries_complete = _validate_registries(roots.config_root)
        canonical_complete = _canonical_complete(roots.canonical_root, history=history)
        if canonical_complete and registries_complete:
            return _decision(
                roots, "RECOGNIZED_COMPLETE_EMH",
                ["MINIMUM_AUTHORITY_SET_COMPLETE"], [])
        return _decision(
            roots, "RECOGNIZED_PARTIAL_EMH",
            ["RECOGNIZED_AUTHORITY_INCOMPLETE"], [])
    except _ClassificationIssue as issue:
        evidence = [issue.evidence] if issue.evidence else []
        return _decision(roots, issue.state_class, [issue.reason_code], evidence)


def observe_setup_write_state(roots, *, project_id, require_genesis=False,
                              console_lifecycle_context=None):
    """Read current integrity, not an assertion that this instance has no history.

    Installation holds Candidate + Canonical writer locks when minting authority.
    Ordinary admission rechecks a stable read; it never repairs partial stores.
    """
    return _observe_setup_write_state(roots, project_id=project_id, require_genesis=require_genesis,
                                      console_lifecycle_context=console_lifecycle_context)


def _observe_setup_write_state(roots, *, project_id, require_genesis=False,
                               console_lifecycle_context=None, history=None):
    from .candidate_store import CandidateStore
    # Bracket the complete backup observation, including the single journal
    # scan, with the head check. Keep raw history out of every public report.
    head_path = roots.canonical_root / "journal_head.json"
    head = head_path.read_bytes() if history is not None else None
    state = _classify_setup_state(
        roots, console_lifecycle_context=console_lifecycle_context, history=history)
    if state["state_class"] != "RECOGNIZED_COMPLETE_EMH":
        raise StateGenesisError("SETUP_WRITE_STATE_NOT_COMPLETE", "state is not complete",
                                evidence={"reason_codes": state["reason_codes"]})
    if head is None:
        head = head_path.read_bytes()
    journal_size = sum(path.stat().st_size for path in journal_files(roots.canonical_root))
    if journal_size != json.loads(head).get("byte_offset"):
        raise StateGenesisError("SETUP_WRITE_JOURNAL_TAIL", "uncommitted journal bytes are preserved")
    identity = history if history is not None else _load_canonical_identity(roots)
    events = identity["events"]
    active = [r for r in identity["rooms"] if r.get("project_id") == project_id
              and r.get("status") == "ACTIVE" and r.get("default_detail_search") is True]
    if len(active) != 1:
        raise StateGenesisError("SETUP_WRITE_PROJECT_CONFLICT", "project Room is not unique")
    exists = roots.candidate_store_path.exists()
    snapshot = CandidateStore(str(roots.candidate_store_path), read_only=True)._read_state()
    if snapshot[4]:
        raise StateGenesisError("SETUP_WRITE_PARTIAL_CANDIDATE", "partial candidate is preserved")
    genesis = (len(events) == 1 and events[0].get("event_type") == "ENTITY_CREATED"
               and events[0].get("producer") == "SYSTEM"
               and events[0].get("payload", {}).get("entity_type") == "ROOM"
               and events[0]["payload"].get("entity") == active[0])
    if require_genesis and (exists or not genesis):
        raise StateGenesisError("SETUP_WRITE_REQUIRES_CURRENT_GENESIS", "forward initialization refused")
    if not exists and not genesis and not _only_registered_project_rooms(roots, events):
        raise StateGenesisError("SETUP_WRITE_MISSING_CANDIDATES", "business state has no candidate store")
    if not genesis:
        from ingestion.approval import entity_digest
        # The Pipeline commits before WriteLoop publishes APPROVED. Its exact
        # prepared entity identities cover that durable-response-loss interval.
        prepared = {(v.get("entity_id"), v.get("entity_digest"))
                    for c in snapshot[0].values()
                    for v in (c.get("review_packet") or {}).get("candidates", [])
                    if v.get("entity_type") == "MEMORY"}
        memories = {(e["payload"]["entity_id"], entity_digest("MEMORY", e["payload"]["entity"]))
                    for e in events if e.get("event_type") == "ENTITY_CREATED"
                    and e.get("payload", {}).get("entity_type") == "MEMORY"}
        if not memories.issubset(prepared):
            raise StateGenesisError("SETUP_WRITE_CANDIDATE_HISTORY_GAP", "memory lacks candidate binding")
    if head != head_path.read_bytes():
        raise StateGenesisError("SETUP_WRITE_STATE_CHANGED", "canonical changed during observation")
    if history is not None:
        history["candidates"] = snapshot[0]
    return {"project_id": project_id, "room_id": active[0]["room_id"],
            "canonical_revision": identity["revision"],
            "event_count": len(events), "candidate_present": exists,
            "candidate_count": len(snapshot[0]),
            "genesis_event_digest": events[0]["event_digest"],
            "head_sha256": hashlib.sha256(head).hexdigest()}


def _only_registered_project_rooms(roots, events):
    """Additional Owner-created Rooms can precede the first Candidate."""
    if len(events) < 2:
        return False
    projects = ProjectRegistry(
        roots.config_root, lock_root=roots.lock_path("project-registry"))._load()
    # Creation history outlives directory moves and membership revocation.
    # Current visibility still requires separate registry and binding checks.
    seen = set()
    for index, event in enumerate(events):
        payload = event["payload"]
        room = payload.get("entity") or {}
        project = room.get("project_id")
        extensions = room.get("extensions") or {}
        intent = extensions.get("local_creation_v1") if isinstance(extensions, dict) else None
        if (event["event_type"] != "ENTITY_CREATED" or event["producer"] != "SYSTEM"
                or not event.get("actor")
                or payload.get("entity_type") != "ROOM"
                or payload.get("entity_id") != room.get("room_id")
                or room.get("room_type") != "PROJECT" or room.get("status") != "ACTIVE"
                or room.get("default_detail_search") is not True
                or (index and (not isinstance(intent, str)
                               or not re.fullmatch(r"[a-f0-9]{64}", intent)))
                or project in seen):
            return False
        seen.add(project)
    return seen == set(projects)


def _now_iso():
    return datetime.now(timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def _project_room(project_id, room_id):
    return {
        "room_id": room_id,
        "room_type": "PROJECT",
        "title": project_id,
        "status": "ACTIVE",
        "project_id": project_id,
        "parent_room_id": None,
        "description": "State Genesis V1 project room",
        "created_at": _now_iso(),
        "closed_at": None,
        "archived_at": None,
        "default_detail_search": True,
        "catalog_discoverable": True,
        "summary_readable": True,
        "sensitivity_class": "PUBLIC",
        "authority_scope": "ROOM",
        "schema_version": "0.1",
        "extensions": {},
    }


def _load_canonical_identity(roots):
    return _replay_identity(roots.canonical_root)


def _replay_identity(canonical_root, *, include_index=False):
    engine = JournalEngine(str(canonical_root))
    try:
        engine.open(read_only=True)
        events = engine.journal.events
        rooms = []
        for event in events:
            payload = event.get("payload") or {}
            entity = payload.get("entity") or {}
            if (event.get("event_type") == "ENTITY_CREATED"
                    and payload.get("entity_type") == "ROOM"):
                rooms.append(entity)
        identity = {
            "events": events,
            "rooms": rooms,
            "current_rooms": engine.state.room_entities(),
            "revision": engine.canonical_revision(),
            "checkpoint": engine.checkpoints.latest,
        }
        if include_index:
            identity.update(checkpoints=engine.checkpoints, partial_tail=engine.partial_tail_detected)
        return identity
    finally:
        engine.close()


def _assert_genesis_partial_identity(roots, project_id, actor_id):
    if not _canonical_complete(roots.canonical_root):
        raise StateGenesisError(
            "STATE_GENESIS_INSTANCE_BINDING_CONTRACT_REQUIRED",
            "partial state lacks a complete canonical genesis identity")
    identity = _load_canonical_identity(roots)
    events = identity["events"]
    if len(events) != 1:
        raise StateGenesisError(
            "STATE_GENESIS_INSTANCE_BINDING_CONTRACT_REQUIRED",
            "partial state is not the unique initial genesis event")
    event = events[0]
    payload = event.get("payload") or {}
    room = payload.get("entity") or {}
    if (event.get("event_type") != "ENTITY_CREATED"
            or event.get("producer") != "SYSTEM"
            or payload.get("entity_type") != "ROOM"
            or room.get("room_type") != "PROJECT"
            or room.get("status") != "ACTIVE"
            or room.get("default_detail_search") is not True):
        raise StateGenesisError(
            "STATE_GENESIS_INSTANCE_BINDING_CONTRACT_REQUIRED",
            "partial canonical state is not a State Genesis initial room")
    if room.get("project_id") != project_id:
        raise StateGenesisError(
            "PROJECT_IDENTITY_CONFLICT",
            "canonical project identity conflicts with setup input")
    if event.get("actor") != actor_id:
        raise StateGenesisError(
            "ACTOR_IDENTITY_CONFLICT",
            "canonical genesis actor conflicts with setup input")
    return identity


def _portable_project_identity(roots, history):
    """Prove the original Owner and current project scopes from one verified replay.

    A directory is a machine-local locator. Never open a prior project directory
    or infer a membership from a Room's creation event during recovery.
    """
    snapshot = {}
    try:
        if not _validate_registries(roots.config_root, snapshot=snapshot):
            raise StateGenesisError("INVALID_REGISTRY", "portable registries are incomplete")
    except _ClassificationIssue as exc:
        raise StateGenesisError(exc.reason_code, "portable registries are inconsistent") from exc
    projects = snapshot[PROJECT_REGISTRY]
    actors = snapshot[ACTOR_REGISTRY]
    bindings = snapshot[BINDING_FILENAME]
    creation = [event for event in history["events"]
                if event["event_type"] == "ENTITY_CREATED"
                and event["payload"]["entity_type"] == "ROOM"]
    current = history["current_rooms"]
    if (not creation or creation[0] != history["events"][0]
            or len(creation) != len(current) or len(current) != len(projects)):
        raise StateGenesisError("PROJECT_IDENTITY_CONFLICT", "project inventory mismatch")
    owner = creation[0]["actor"]
    genesis = creation[0]["payload"]["entity"]["project_id"]
    room_ids = {}
    for event in creation:
        payload = event["payload"]
        room_id = payload["entity_id"]
        original = payload["entity"]
        project = original.get("project_id")
        room = current.get(room_id, {})
        if (event["producer"] != "SYSTEM" or event["actor"] != owner
                or project not in projects or project in room_ids
                or original.get("room_type") != "PROJECT" or original.get("room_id") != room_id
                or room.get("room_type") != "PROJECT" or room.get("room_id") != room_id
                or room.get("project_id") != project or room.get("title") != projects[project].get("title")
                or room.get("status") != "ACTIVE" or room.get("default_detail_search") is not True):
            raise StateGenesisError("PROJECT_IDENTITY_CONFLICT", "project Room binding mismatch")
        room_ids[project] = room_id
    if actors.get(owner, {}).get("onboarding_status") != "ENABLED":
        raise StateGenesisError("UNSUPPORTED_PROJECT_OR_ACTOR", "original Owner is unavailable")
    for key, record in actors.items():
        if (normalize_actor_id(key) != key or record.get("agent_id") != key
                or record.get("actor_id") != key
                or record.get("onboarding_status") not in ("ENABLED", "DISABLED")):
            raise StateGenesisError("ACTOR_IDENTITY_CONFLICT", "invalid actor identity")
        salt, verifier = record.get("credential_salt"), record.get("credential_verifier")
        if (key != owner and record.get("registration_source") == "BUILTIN_COMPATIBILITY"
                and salt is None and verifier is None):
            continue
        if (not isinstance(salt, str) or not re.fullmatch(r"[0-9a-f]{32}", salt)
                or not isinstance(verifier, str) or not _HISTORY_HASH.fullmatch(verifier)):
            code = "OWNER_VERIFIER_INVALID" if key == owner else "ACTOR_VERIFIER_INVALID"
            raise StateGenesisError(code, "invalid credential verifier")
    if not any(b["project_id"] == genesis and b["actor_id"] == owner for b in bindings):
        raise StateGenesisError("OWNER_PROJECT_BINDING_INVALID", "original Owner binding absent")
    return owner, genesis, room_ids


def _assert_complete_identity(roots, project_id, actor_id, credential, *, standalone=False):
    if standalone:
        # The restored files can have changed since backup verification. Use
        # the same full replay for the journal tail, Candidate and Owner checks.
        identity = {}
        try:
            _observe_setup_write_state(roots, project_id=project_id, history=identity)
        except StateGenesisError as exc:
            if exc.code != "SETUP_WRITE_PROJECT_CONFLICT":
                raise
            raise StateGenesisError(
                "PROJECT_IDENTITY_CONFLICT", "original project required") from exc
        owner, genesis, _ = _portable_project_identity(roots, identity)
        if project_id != genesis:
            raise StateGenesisError("PROJECT_IDENTITY_CONFLICT", "original project required")
        if actor_id != owner:
            raise StateGenesisError("ACTOR_IDENTITY_CONFLICT", "original Owner required")
        actors = ActorRegistry(
            config_root=roots.config_root, lock_root=roots.lock_path("actor-registry"))
        try:
            authenticated = actors.authenticate(credential)
        except ActorRegistryError as exc:
            raise StateGenesisError(
                "ACTOR_CREDENTIAL_CONFLICT", "original Owner credential required") from exc
        if authenticated["actor_id"] != owner:
            raise StateGenesisError("ACTOR_CREDENTIAL_CONFLICT", "original Owner credential required")
        return identity
    identity = _load_canonical_identity(roots)
    active = [
        room for room in identity["rooms"]
        if room.get("room_type") == "PROJECT"
        and room.get("status") == "ACTIVE"
        and room.get("default_detail_search") is True
    ]
    if len(active) != 1 or active[0].get("project_id") != project_id:
        raise StateGenesisError(
            "PROJECT_IDENTITY_CONFLICT",
            "canonical project identity conflicts with setup input")
    projects = ProjectRegistry(
        roots.config_root, lock_root=roots.lock_path("project-registry"))
    project_records = projects._load()
    if set(project_records) != {project_id}:
        raise StateGenesisError(
            "PROJECT_IDENTITY_CONFLICT",
            "project registry conflicts with setup input")
    actors = ActorRegistry(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-registry"))
    actor_records = actors._load()
    if set(actor_records) != {actor_id}:
        raise StateGenesisError(
            "ACTOR_IDENTITY_CONFLICT",
            "actor registry conflicts with setup input")
    if not actors._credential_matches(actor_records[actor_id], credential):
        raise StateGenesisError(
            "ACTOR_CREDENTIAL_CONFLICT",
            "owner credential does not match the existing verifier")
    bindings = ActorProjectBindings(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-project-bindings"))
    if not bindings.check(actor_id, project_id):
        raise StateGenesisError(
            "ACTOR_PROJECT_BINDING_CONFLICT",
            "actor-project binding conflicts with setup input")
    return identity


def _assert_partial_registries(roots, project_id, actor_id, credential):
    project_owner = ProjectRegistry(
        roots.config_root, lock_root=roots.lock_path("project-registry"))
    projects = project_owner._load()
    if projects and (set(projects) != {project_id}
                     or projects[project_id].get("project_id") != project_id):
        raise StateGenesisError(
            "PROJECT_IDENTITY_CONFLICT",
            "partial project registry conflicts with setup input")
    actor_owner = ActorRegistry(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-registry"))
    actors = actor_owner._load()
    if actors:
        if set(actors) != {actor_id}:
            raise StateGenesisError(
                "ACTOR_IDENTITY_CONFLICT",
                "partial actor registry conflicts with setup input")
        if not actor_owner._credential_matches(actors[actor_id], credential):
            raise StateGenesisError(
                "ACTOR_CREDENTIAL_CONFLICT",
                "owner credential does not match the existing verifier")
    binding_owner = ActorProjectBindings(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-project-bindings"))
    existing = binding_owner._load()
    if existing and not (
            len(existing) == 1
            and existing[0].get("actor_id") == actor_id
            and existing[0].get("project_id") == project_id):
        raise StateGenesisError(
            "ACTOR_PROJECT_BINDING_CONFLICT",
            "partial actor-project binding conflicts with setup input")


def _guard_for_step(roots, project_id, actor_id, credential, allowed):
    result = classify_setup_state(roots)
    if result["state_class"] not in allowed:
        code = (result.get("reason_codes") or ["STATE_GENESIS_ADMISSION_BLOCKED"])[0]
        raise StateGenesisError(code, "state genesis admission re-check failed")
    if result["state_class"] == "RECOGNIZED_PARTIAL_EMH":
        _assert_genesis_partial_identity(roots, project_id, actor_id)
        _assert_partial_registries(roots, project_id, actor_id, credential)
    return result


def _check_project_write_paths(roots, candidate_lock):
    """Reject link aliases before even opening a lock file for writing."""
    locks = [roots.lock_path(name) for name in (
        "actor-registry", "project-registry", "actor-project-bindings")]
    targets = [roots.lock_root, roots.readmodel_root.parent, roots.readmodel_root,
               roots.canonical_root, candidate_lock, *locks]
    targets.extend(path / "writer.lock" for path in (candidate_lock, *locks))
    targets.extend(roots.canonical_root.iterdir())
    for path in targets:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not (stat.S_ISDIR(info.st_mode)
                        or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))):
            raise ValueError("PROJECT_STORAGE_ALIAS_REJECTED")


@contextmanager
def project_creation_scope(state_root, *, actor_id, apply, install_root, resource_root):
    """Local Owner operation, never a new standalone MCP write capability."""
    from . import installation
    if installation._explicit_control_root() is not None:
        raise ValueError("STANDALONE_BLOCKED_BY_MANAGED_CONTROL_ROOT")
    # Resolve only after checking the spelling supplied by the operator.
    # ResolvedEmhRoots.resolve would otherwise hide a link into another tree.
    state = Path(state_root)
    if not state.is_absolute() or ".." in state.parts:
        raise ValueError("STANDALONE_EXPLICIT_ROUTES_REQUIRED")
    for path in (*reversed(state.parents), state, state / "config",
                 state / "run", state / "data"):
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("PROJECT_STORAGE_ALIAS_REJECTED")
    roots = ResolvedEmhRoots.resolve(
        state_root=state, install_root=install_root, resource_root=resource_root)
    lock_root = roots.lock_path("candidates")
    with ExitStack() as stack:
        _enter_standalone_path_guards(stack, roots)
        authority = verify_standalone_write_authority(roots)
        if authority.get("provisioned_by_actor") != normalize_actor_id(actor_id):
            raise ValueError("STANDALONE_OWNER_ACTOR_REQUIRED")
        if classify_setup_state(roots)["state_class"] != "RECOGNIZED_COMPLETE_EMH":
            raise ValueError("PROJECT_WORKSPACE_NOT_READY")
        _check_project_write_paths(roots, lock_root)
        if apply:
            lock = WriterLock(str(lock_root))
            try:
                lock.acquire()
            except WriterAlreadyActiveError as exc:
                raise ValueError("PROJECT_CANDIDATE_BUSY") from exc
            stack.callback(lock.release)
            if verify_standalone_write_authority(roots) != authority:
                raise ValueError("STANDALONE_AUTHORITY_CHANGED")
            _check_project_write_paths(roots, lock_root)
        yield roots


def append_project_room(engine, room, actor_id):
    """Publish a system-created Room using the caller's held canonical writer."""
    event = engine.append_event(
        event_id=new_event_id(), event_type="ENTITY_CREATED",
        producer="SYSTEM", actor=actor_id,
        payload={
            "entity_type": "ROOM",
            "entity_id": room["room_id"],
            "entity": room,
        })
    return event, engine.create_checkpoint()


def _create_canonical_genesis(roots, project_id, actor_id):
    engine = JournalEngine(str(roots.canonical_root))
    try:
        engine.open()
        room = _project_room(project_id, "ROOM-" + ulid())
        event, checkpoint = append_project_room(engine, room, actor_id)
        return {
            "event_id": event["event_id"],
            "room_id": room["room_id"],
            "checkpoint_id": checkpoint["checkpoint_id"],
            "canonical_revision": "journal:" + checkpoint["checkpoint_digest"],
        }
    finally:
        engine.close()


def _derived_current(roots):
    from .candidate_store import CandidateStore
    from .health import build_health
    health = build_health(
        canonical_root_dir=str(roots.canonical_root),
        run_dir_path=str(roots.run_root),
        readmodel_dir_path=str(roots.readmodel_root),
        store=CandidateStore(
            roots.candidate_store_path, read_only=True,
            lock_root=roots.lock_path("candidates")),
    )
    return (
        health.get("canonical", {}).get("health") != "ERROR"
        and health.get("sqlite") == "CURRENT_AT_CHECKPOINT"
        and health.get("fts") == "CURRENT_AT_PROJECTION"
        and health.get("read_model", {}).get("status") == "OK"
    )


def _ensure_derived(roots):
    if _derived_current(roots):
        return False
    identity = _load_canonical_identity(roots)
    checkpoint = identity["checkpoint"]
    projection = SQLiteProjection(str(roots.canonical_root))
    fts = None
    try:
        projection.rebuild(identity["events"], checkpoint)
        fts = Fts5DiscoveryIndex(
            str(roots.canonical_root), projection=projection)
        fts.rebuild()
        ReadModelBuilderV2(
            projection, output_dir=str(roots.readmodel_root)).build()
    finally:
        if fts is not None:
            fts.close()
        projection.close()
    return True


def _acceptance(roots, project_id):
    from .bootstrap import ENGINEERING_CONTEXT_READY, restore_engineering_context
    from .candidate_store import CandidateStore
    from .health import build_health
    from .orchestrator import OrchestratorGateway
    health = build_health(
        canonical_root_dir=str(roots.canonical_root),
        run_dir_path=str(roots.run_root),
        readmodel_dir_path=str(roots.readmodel_root),
        store=CandidateStore(
            roots.candidate_store_path, read_only=True,
            lock_root=roots.lock_path("candidates")),
        project_id=project_id,
    )
    bootstrap = restore_engineering_context(
        OrchestratorGateway(root_routes=roots, read_only=True), project_id)
    safe = (
        health.get("canonical", {}).get("health") != "ERROR"
        and health.get("sqlite") == "CURRENT_AT_CHECKPOINT"
        and health.get("fts") == "CURRENT_AT_PROJECTION"
        and health.get("read_model", {}).get("status") == "OK"
    )
    if not safe:
        raise StateGenesisError(
            "HEALTH_NOT_READY", "synthetic state health is not ready")
    if bootstrap.get("status") != ENGINEERING_CONTEXT_READY:
        raise StateGenesisError(
            "BOOTSTRAP_NOT_READY", "synthetic state bootstrap is not ready")
    return {
        "health_safe": True,
        "bootstrap_status": bootstrap["status"],
        "canonical_revision": bootstrap.get("canonical_revision"),
    }


def _current_owner_identity():
    if os.name == "nt":
        from . import windows_installation as windows
        return windows.current_sid()
    return f"posix-uid:{os.getuid()}"


def _has_managed_runtime_fingerprint(runtime_root=None):
    root = (Path(runtime_root) if runtime_root is not None
            else Path(__file__).resolve().parents[2])
    return any((root / marker).exists() for marker in ("runtime-manifest.json", "python311._pth"))


def _paths_overlap_or_alias(path_a, path_b):
    a = Path(os.path.abspath(path_a))
    b = Path(os.path.abspath(path_b))
    try:
        a_res = a.resolve(strict=False)
        b_res = b.resolve(strict=False)
    except OSError:
        return True
    for left, right in ((a, b), (a_res, b_res)):
        if left == right or left.is_relative_to(right) or right.is_relative_to(left):
            return True
    if os.name == "nt":
        from . import windows_installation as windows
        if windows.same_file_identity(a, b) is True:
            return True
    return False


def _locator_managed_control_roots():
    from . import distribution as dist

    locator_path = dist.standard_discovery_locator_path()
    state, record, reason_code = dist.inspect_discovery_locator(locator_path)
    if state == "ABSENT":
        return []
    if state != "VALID":
        raise StateGenesisError(
            "STANDALONE_MANAGED_CONTROL_UNREADABLE",
            f"standard discovery locator cannot be verified ({reason_code}): {locator_path}",
        )
    try:
        st_loc = os.lstat(locator_path)
    except OSError as exc:
        raise StateGenesisError(
            "STANDALONE_MANAGED_CONTROL_UNREADABLE",
            f"standard discovery locator stat failed: {locator_path}",
        ) from exc
    if stat.S_ISLNK(st_loc.st_mode) or (getattr(st_loc, "st_file_attributes", 0) & 0x400):
        raise StateGenesisError(
            "STANDALONE_MANAGED_CONTROL_UNREADABLE",
            f"standard discovery locator is a symlink or reparse point: {locator_path}",
        )
    raw_cli_entry = Path(record["cli_entry"])
    if not raw_cli_entry.is_absolute():
        raise StateGenesisError(
            "STANDALONE_MANAGED_CONTROL_UNVERIFIABLE",
            f"locator cli_entry is not an absolute path: {locator_path}",
        )
    entry_path = Path(os.path.abspath(raw_cli_entry))
    for parent in entry_path.parents:
        if parent.name.lower() == "artifacts" and parent.parent != parent:
            ctrl = parent.parent
            if not os.path.lexists(ctrl):
                raise StateGenesisError(
                    "STANDALONE_MANAGED_CONTROL_UNVERIFIABLE",
                    f"locator-advertised managed control root is unavailable: {ctrl}",
                )
            return [ctrl]
    if not os.path.lexists(entry_path):
        raise StateGenesisError(
            "STANDALONE_MANAGED_CONTROL_UNVERIFIABLE",
            f"locator-advertised cli_entry is unavailable: {entry_path}",
        )
    install_candidate = entry_path.parent.parent if entry_path.parent != entry_path else entry_path.parent
    if _has_managed_runtime_fingerprint(install_candidate):
        raise StateGenesisError(
            "STANDALONE_MANAGED_CONTROL_UNVERIFIABLE",
            f"locator-advertised managed runtime has no verifiable control root: {install_candidate}",
        )
    return []


def _managed_control_has_markers(ctrl, record_name):
    if os.path.lexists(ctrl / record_name):
        return True
    try:
        entries = list(ctrl.iterdir())
    except OSError as exc:
        raise StateGenesisError(
            "STANDALONE_MANAGED_CONTROL_UNREADABLE",
            f"managed control root cannot be inspected: {ctrl}",
        ) from exc
    for entry in entries:
        name = entry.name.lower()
        if name in ("artifacts", "launch-intent.json", "incarnation.json", "controller-child.json") or name.endswith(".lock"):
            return True
    return False


def _assert_disjoint_from_managed_installation(roots):
    from . import installation as inst

    control_roots = []
    control_root_index = {}

    def _add_control_root(candidate, *, locator_declared=False):
        abs_path = Path(os.path.abspath(candidate))
        key = os.path.normcase(str(abs_path))
        idx = control_root_index.get(key)
        if idx is None:
            control_root_index[key] = len(control_roots)
            control_roots.append([abs_path, bool(locator_declared)])
        elif locator_declared:
            control_roots[idx][1] = True

    explicit = os.environ.get("EMH_CONTROL_ROOT")
    if explicit:
        _add_control_root(Path(explicit))
    try:
        default_root = inst.default_control_root()
    except (RuntimeError, OSError) as exc:
        raise StateGenesisError(
            "STANDALONE_MANAGED_CONTROL_UNVERIFIABLE",
            "unable to resolve default managed control root",
        ) from exc
    if os.path.lexists(default_root):
        _add_control_root(default_root)
    for loc_ctrl in _locator_managed_control_roots():
        _add_control_root(loc_ctrl, locator_declared=True)

    standalone_paths = (
        roots.state_root,
        roots.data_root,
        roots.config_root,
        roots.run_root,
        roots.canonical_root,
        roots.candidate_store_path,
        roots.candidate_store_path.parent,
    )
    for ctrl, locator_declared in control_roots:
        for sp in standalone_paths:
            if _paths_overlap_or_alias(sp, ctrl):
                raise StateGenesisError(
                    "STANDALONE_PATH_OVERLAPS_MANAGED_PRODUCTION",
                    "standalone workspace path overlaps managed control root",
                )
        has_markers = _managed_control_has_markers(ctrl, inst.RECORD)
        try:
            record = inst.Installation(ctrl, scheduler=object()).read()
        except Exception as exc:
            raise StateGenesisError(
                "STANDALONE_MANAGED_CONTROL_UNREADABLE",
                f"managed control record cannot be read: {ctrl}",
            ) from exc
        if record is None:
            if has_markers:
                raise StateGenesisError(
                    "STANDALONE_MANAGED_CONTROL_UNREADABLE",
                    f"managed control root has markers but unreadable selection record: {ctrl}",
                )
            if locator_declared:
                raise StateGenesisError(
                    "STANDALONE_MANAGED_CONTROL_UNVERIFIABLE",
                    f"locator-advertised managed control root has no verifiable selection record: {ctrl}",
                )
            continue
        if not isinstance(record, dict) or not isinstance(record.get("current"), dict):
            raise StateGenesisError(
                "STANDALONE_MANAGED_CONTROL_UNREADABLE",
                f"managed control record is malformed: {ctrl}",
            )
        selected = record["current"]
        try:
            mroots = inst._roots(selected)
            mbinding = inst.production_binding(selected)
            managed_paths = (
                mroots.data_root,
                mroots.runtime_root,
                mroots.install_root,
                mroots.config_root,
                Path(mbinding["path"]),
            )
        except Exception as exc:
            raise StateGenesisError(
                "STANDALONE_MANAGED_ROOTS_UNRESOLVABLE",
                f"managed production roots cannot be resolved from selection record: {ctrl}",
            ) from exc
        for mp in managed_paths:
            for sp in standalone_paths:
                if _paths_overlap_or_alias(sp, mp):
                    raise StateGenesisError(
                        "STANDALONE_PATH_OVERLAPS_MANAGED_PRODUCTION",
                        "standalone workspace path overlaps managed production root",
                    )


def _preflight_standalone_write_eligibility(roots, *, actor_role=None, runtime_root=None):
    if not isinstance(roots, ResolvedEmhRoots):
        raise StateGenesisError("STANDALONE_EXPLICIT_ROUTES_REQUIRED", "ResolvedEmhRoots required")
    if actor_role is not None and actor_role != "OWNER":
        raise StateGenesisError("STANDALONE_OWNER_ROLE_REQUIRED", "OWNER role required")
    if os.environ.get("EMH_CONTROL_ROOT"):
        raise StateGenesisError(
            "STANDALONE_BLOCKED_BY_MANAGED_CONTROL_ROOT",
            "managed EMH_CONTROL_ROOT forbids standalone write authority",
        )
    if _has_managed_runtime_fingerprint(runtime_root):
        raise StateGenesisError(
            "STANDALONE_BLOCKED_BY_MANAGED_RUNTIME",
            "managed runtime installation forbids standalone write authority",
        )
    _assert_disjoint_from_managed_installation(roots)
    if os.name == "posix":
        require_private_posix_workspace(roots)


def _bound_directory_identity(path):
    p = Path(os.path.abspath(path))
    if not p.is_dir() or p.is_symlink():
        raise StateGenesisError(
            "STANDALONE_AUTHORITY_DIRECTORY_INVALID",
            f"bound directory missing or symlink: {p}",
        )
    st = os.stat(p, follow_symlinks=False)
    if stat.S_ISLNK(st.st_mode):
        raise StateGenesisError(
            "STANDALONE_AUTHORITY_DIRECTORY_INVALID",
            f"bound directory is symlink: {p}",
        )
    return {
        "path": str(p.resolve(strict=True)),
        "dev": int(st.st_dev),
        "ino": int(st.st_ino),
    }


def _standalone_bound_root_map(roots):
    return {
        "state_root": roots.state_root,
        "data_root": roots.data_root,
        "config_root": roots.config_root,
        "run_root": roots.run_root,
        "canonical_root": roots.canonical_root,
        "candidate_store_parent": roots.candidate_store_path.parent,
    }


def require_private_posix_workspace(roots):
    """Check the resolved standalone routes using POSIX ownership and mode bits."""
    uid = os.getuid()
    for name, path in _standalone_bound_root_map(roots).items():
        if not path.is_absolute():
            raise StateGenesisError("STANDALONE_POSIX_WORKSPACE_UNVERIFIABLE",
                                    "workspace route must be absolute", evidence={"root": name})
        private = False
        for directory in (*reversed(path.parents), path):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                # New descendants can be created beneath an existing private directory.
                break
            except OSError as exc:
                raise StateGenesisError("STANDALONE_POSIX_WORKSPACE_UNVERIFIABLE",
                                        "cannot inspect workspace permissions",
                                        evidence={"root": name}) from exc
            mode = info.st_mode
            # A sticky ancestor such as /tmp protects the existing child name.
            shared_writable = (mode & 0o022) and not (mode & stat.S_ISVTX)
            if (not stat.S_ISDIR(mode) or info.st_uid not in (0, uid)
                    or (not private and shared_writable)):
                raise StateGenesisError("STANDALONE_POSIX_PRIVATE_WORKSPACE_REQUIRED",
                                        "workspace directory ancestry is not protected",
                                        evidence={"root": name})
            if info.st_uid == uid and (mode & 0o777) == 0o700:
                private = True
        if not private:
            raise StateGenesisError("STANDALONE_POSIX_PRIVATE_WORKSPACE_REQUIRED",
                                    "create a new owner-only workspace directory with mode 0700",
                                    evidence={"root": name, "required_directory_mode": "0700"})


def _enter_standalone_path_guards(stack, roots):
    if os.name == "posix":
        require_private_posix_workspace(roots)
        return
    if os.name != "nt":
        return
    from . import windows_installation as windows
    for p in _standalone_bound_root_map(roots).values():
        try:
            stack.enter_context(windows.path_guard(p))
        except Exception as exc:
            code = getattr(exc, "code", None) or "CROSS_USER_WRITABLE_PATH"
            raise StateGenesisError(code, str(exc)) from exc


def provision_standalone_write_authority(roots, *, actor_id, runtime_root=None):
    """Owner-explicit standalone local write authority binding for non-managed workspaces."""
    from contextlib import ExitStack

    _preflight_standalone_write_eligibility(roots, runtime_root=runtime_root)

    roots.candidate_store_path.parent.mkdir(parents=True, exist_ok=True)
    roots.run_root.mkdir(parents=True, exist_ok=True)
    roots.config_root.mkdir(parents=True, exist_ok=True)

    with ExitStack() as stack:
        _enter_standalone_path_guards(stack, roots)
        bound_roots = {
            name: _bound_directory_identity(path)
            for name, path in _standalone_bound_root_map(roots).items()
        }
        payload = {
            "schema_version": STANDALONE_WRITE_AUTHORITY_SCHEMA,
            "authority_source": "STANDALONE_LOCAL_WORKSPACE",
            "enabled": True,
            "owner_sid": _current_owner_identity(),
            "provisioned_by_actor": normalize_actor_id(actor_id),
            "provisioned_at": datetime.now(timezone.utc).isoformat(),
            "allowed_tools": list(STANDALONE_ADMITTED_WRITE_TOOLS),
            "bound_roots": bound_roots,
            "candidate_store_path": str(Path(os.path.abspath(roots.candidate_store_path))),
        }
        target = roots.config_root / STANDALONE_WRITE_AUTHORITY_FILE
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        try:
            with tmp.open("wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    return payload


def verify_standalone_write_authority(roots, *, tool_name=None, runtime_root=None):
    """Fail-closed live verification of explicit Owner-provisioned standalone write authority."""
    from contextlib import ExitStack

    if os.environ.get("EMH_CONTROL_ROOT"):
        raise StateGenesisError(
            "STANDALONE_BLOCKED_BY_MANAGED_CONTROL_ROOT",
            "managed EMH_CONTROL_ROOT forbids standalone writes",
        )
    if _has_managed_runtime_fingerprint(runtime_root):
        raise StateGenesisError(
            "STANDALONE_BLOCKED_BY_MANAGED_RUNTIME",
            "managed runtime fingerprint present; never degrade to standalone mode",
        )
    if not isinstance(roots, ResolvedEmhRoots):
        raise StateGenesisError(
            "STANDALONE_EXPLICIT_ROUTES_REQUIRED",
            "explicit ResolvedEmhRoots required for standalone writes",
        )
    if tool_name is not None and tool_name not in STANDALONE_ADMITTED_WRITE_TOOLS:
        raise StateGenesisError(
            "STANDALONE_TOOL_NOT_ADMITTED",
            f"tool {tool_name} is outside standalone v1 write scope",
        )
    _assert_disjoint_from_managed_installation(roots)
    if os.name == "posix":
        require_private_posix_workspace(roots)

    auth_file = roots.config_root / STANDALONE_WRITE_AUTHORITY_FILE
    if not auth_file.is_file() or auth_file.is_symlink():
        raise StateGenesisError(
            "STANDALONE_WRITE_AUTHORITY_NOT_ENABLED",
            "standalone local writes were not explicitly enabled by Owner",
        )
    try:
        st_auth = os.stat(auth_file, follow_symlinks=False)
        if st_auth.st_nlink != 1:
            raise StateGenesisError("STORE_PATH_ALIAS_REJECTED", "authority file has hardlink alias")
        record = json.loads(auth_file.read_text(encoding="utf-8"))
    except StateGenesisError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise StateGenesisError("STANDALONE_WRITE_AUTHORITY_INVALID", "invalid standalone authority file") from exc

    if (not isinstance(record, dict)
            or record.get("schema_version") != STANDALONE_WRITE_AUTHORITY_SCHEMA
            or record.get("authority_source") != "STANDALONE_LOCAL_WORKSPACE"
            or record.get("enabled") is not True
            or record.get("allowed_tools") != list(STANDALONE_ADMITTED_WRITE_TOOLS)):
        raise StateGenesisError("STANDALONE_WRITE_AUTHORITY_INVALID", "standalone authority contract mismatch")
    if record.get("owner_sid") != _current_owner_identity():
        raise StateGenesisError("STANDALONE_OWNER_MISMATCH", "standalone workspace owner SID mismatch")

    expected_roots = record.get("bound_roots")
    if not isinstance(expected_roots, dict):
        raise StateGenesisError("STANDALONE_WRITE_AUTHORITY_INVALID", "missing bound_roots")

    with ExitStack() as stack:
        _enter_standalone_path_guards(stack, roots)
        for name, path in _standalone_bound_root_map(roots).items():
            try:
                live_id = _bound_directory_identity(path)
            except StateGenesisError as exc:
                raise StateGenesisError("STANDALONE_AUTHORITY_DIRECTORY_REPLACED", str(exc)) from exc
            if expected_roots.get(name) != live_id:
                raise StateGenesisError(
                    "STANDALONE_AUTHORITY_DIRECTORY_REPLACED",
                    f"bound directory {name} identity changed since Owner authorization",
                )
        cand = Path(os.path.abspath(roots.candidate_store_path))
        if str(cand) != record.get("candidate_store_path"):
            raise StateGenesisError("STANDALONE_AUTHORITY_DIRECTORY_REPLACED", "candidate_store_path mismatch")
        if cand.exists():
            if cand.is_symlink() or os.stat(cand, follow_symlinks=False).st_nlink != 1:
                raise StateGenesisError("STORE_PATH_ALIAS_REJECTED", "candidate store alias rejected")
    return record


def initialize_setup_state(roots, *, project_id, actor_id, actor_role,
                           credential, enable_standalone_local_writes=False,
                           _before_step=None, _after_step=None,
                           _enter_durable_step=None):
    """Build or monotonically resume one explicitly routed empty EMH state."""
    if not isinstance(roots, ResolvedEmhRoots):
        raise TypeError("roots must be ResolvedEmhRoots")
    if not isinstance(project_id, str) or not project_id.startswith("project:"):
        raise StateGenesisError("INVALID_PROJECT_ID", "project_id is required")
    actor_id = normalize_actor_id(actor_id)
    actor_role = _normalize_actor_role(actor_role)
    ActorRegistry._validate_credential(credential)
    if enable_standalone_local_writes:
        _preflight_standalone_write_eligibility(roots, actor_role=actor_role)
    initial = classify_setup_state(roots)
    state_before = initial["state_class"]
    if initial["status"] == "BLOCKED":
        code = (initial.get("reason_codes") or ["STATE_GENESIS_ADMISSION_BLOCKED"])[0]
        raise StateGenesisError(code, "state genesis admission failed")
    if state_before == "RECOGNIZED_PARTIAL_EMH":
        _assert_genesis_partial_identity(roots, project_id, actor_id)
        _assert_partial_registries(roots, project_id, actor_id, credential)
    elif state_before == "RECOGNIZED_COMPLETE_EMH":
        identity = _assert_complete_identity(
            roots, project_id, actor_id, credential, standalone=enable_standalone_local_writes)
        derived_changed = _ensure_derived(roots)
        standalone_changed = False
        if enable_standalone_local_writes:
            if actor_role != "OWNER":
                raise StateGenesisError("STANDALONE_OWNER_ROLE_REQUIRED", "OWNER role required")
            auth_path = roots.config_root / STANDALONE_WRITE_AUTHORITY_FILE
            if auth_path.is_file():
                if verify_standalone_write_authority(roots).get("provisioned_by_actor") != actor_id:
                    raise StateGenesisError("STANDALONE_OWNER_MISMATCH", "authority Owner mismatch")
            else:
                provision_standalone_write_authority(roots, actor_id=actor_id)
                standalone_changed = True
        acceptance = _acceptance(roots, project_id)
        return {
            "schema_version": GENESIS_SCHEMA_VERSION,
            "status": "OK",
            "operation": "STATE_GENESIS",
            "state_before": state_before,
            "state_after": state_before,
            "project_id": project_id,
            "actor_id": actor_id,
            "actor_role": actor_role,
            "credential_delivery": "COMPLETED_REDACTED",
            "canonical_revision": identity["revision"],
            "changed": bool(derived_changed or standalone_changed),
            "authority_changed": standalone_changed,
            "standalone_local_writes_enabled": bool(enable_standalone_local_writes or (roots.config_root / STANDALONE_WRITE_AUTHORITY_FILE).is_file()),
            "completed_steps": ["STANDALONE_WRITE_AUTHORITY"] if standalone_changed else [],
            **acceptance,
        }
    elif state_before not in ("ABSENT", "EMPTY"):
        raise StateGenesisError(
            "STATE_GENESIS_ADMISSION_BLOCKED",
            "state class is not admitted for genesis")

    completed = []
    canonical_revision = None

    if state_before in ("ABSENT", "EMPTY"):
        if _before_step is not None:
            _before_step("canonical")
        _guard_for_step(roots, project_id, actor_id, credential, {"ABSENT", "EMPTY"})
        if _enter_durable_step is not None:
            _enter_durable_step("canonical")
        canonical = _create_canonical_genesis(roots, project_id, actor_id)
        canonical_revision = canonical["canonical_revision"]
        completed.append("CANONICAL_GENESIS")
        if _after_step is not None:
            _after_step("canonical")

    def prepare(step):
        if _before_step is not None:
            _before_step(step)
        result = _guard_for_step(
            roots, project_id, actor_id, credential,
            {"RECOGNIZED_PARTIAL_EMH"})
        return result

    prepare("project_registry")
    if _enter_durable_step is not None:
        _enter_durable_step("project_registry")
    ProjectRegistry(
        roots.config_root,
        lock_root=roots.lock_path("project-registry")).register(project_id)
    completed.append("PROJECT_REGISTRY")
    if _after_step is not None:
        _after_step("project_registry")

    prepare("actor_registry")
    if _enter_durable_step is not None:
        _enter_durable_step("actor_registry")
    ActorRegistry(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-registry")).provision_owner_credential(
            actor_id, credential)
    completed.append("ACTOR_REGISTRY_VERIFIER")
    if _after_step is not None:
        _after_step("actor_registry")

    prepare("actor_project_binding")
    if _enter_durable_step is not None:
        _enter_durable_step("actor_project_binding")
    ActorProjectBindings(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-project-bindings")).bind(
            actor_id, project_id)
    completed.append("ACTOR_PROJECT_BINDING")
    if _after_step is not None:
        _after_step("actor_project_binding")

    final = classify_setup_state(roots)
    if final["state_class"] != "RECOGNIZED_COMPLETE_EMH":
        raise StateGenesisError(
            "STATE_GENESIS_FINAL_CLASSIFICATION_FAILED",
            "minimum authority set did not classify complete")
    identity = _assert_complete_identity(roots, project_id, actor_id, credential)
    canonical_revision = canonical_revision or identity["revision"]
    if _before_step is not None:
        _before_step("final_readiness")
    _ensure_derived(roots)
    if enable_standalone_local_writes:
        if actor_role != "OWNER":
            raise StateGenesisError("STANDALONE_OWNER_ROLE_REQUIRED", "OWNER role required")
        provision_standalone_write_authority(roots, actor_id=actor_id)
        completed.append("STANDALONE_WRITE_AUTHORITY")
    acceptance = _acceptance(roots, project_id)
    return {
        "schema_version": GENESIS_SCHEMA_VERSION,
        "status": "OK",
        "operation": "STATE_GENESIS",
        "state_before": state_before,
        "state_after": final["state_class"],
        "project_id": project_id,
        "actor_id": actor_id,
        "actor_role": actor_role,
        "credential_delivery": "COMPLETED_REDACTED",
        "canonical_revision": canonical_revision,
        "changed": True,
        "authority_changed": True,
        "standalone_local_writes_enabled": bool(enable_standalone_local_writes),
        "completed_steps": completed,
        **acceptance,
    }


_PRODUCT_FAILURE_CLASS = {
    "MIXED_RUNTIME_AND_STATE": "ROOT_CONFLICT",
    "ROOT_OVERLAP": "ROOT_CONFLICT",
    "ROOT_ALIAS_AMBIGUOUS": "ROOT_CONFLICT",
    "PERSISTENT_STATE_IN_PRODUCT_ROOT": "ROOT_CONFLICT",
    "PERSISTENT_STATE_IN_RUN_ROOT": "ROOT_CONFLICT",
    "PRODUCT_RUNTIME_IN_STATE_ROOT": "ROOT_CONFLICT",
    "UNKNOWN_CONTENT": "UNKNOWN_STATE",
    "UNKNOWN_STATE_CONTENT": "UNKNOWN_STATE",
    "STATE_ROOT_NOT_DIRECTORY": "UNKNOWN_STATE",
    "INVALID_REGISTRY": "INVALID_REGISTRY",
    "REGISTRY_INVALID_JSON": "INVALID_REGISTRY",
    "REGISTRY_UNREADABLE": "INVALID_REGISTRY",
    "REGISTRY_WRONG_TOP_LEVEL_SHAPE": "INVALID_REGISTRY",
    "REGISTRY_UNSUPPORTED_VERSION": "INVALID_REGISTRY",
    "PROJECT_REGISTRY_UNAVAILABLE": "INVALID_REGISTRY",
    "PROJECT_REGISTRY_INVALID": "INVALID_REGISTRY",
    "ACTOR_REGISTRY_UNAVAILABLE": "INVALID_REGISTRY",
    "ACTOR_REGISTRY_INVALID": "INVALID_REGISTRY",
    "ACTOR_PROJECT_BINDINGS_UNAVAILABLE": "INVALID_REGISTRY",
    "ACTOR_PROJECT_BINDINGS_INVALID": "INVALID_REGISTRY",
    "CONFLICTING_CANONICAL_IDENTITY": "IDENTITY_CONFLICT",
    "PROJECT_IDENTITY_CONFLICT": "IDENTITY_CONFLICT",
    "ACTOR_IDENTITY_CONFLICT": "IDENTITY_CONFLICT",
    "ACTOR_PROJECT_BINDING_CONFLICT": "IDENTITY_CONFLICT",
    "BINDING_IDENTITY_CONFLICT": "IDENTITY_CONFLICT",
    "ACTOR_CREDENTIAL_CONFLICT": "CREDENTIAL_SETUP_FAILED",
    "ACTOR_CREDENTIAL_INVALID": "CREDENTIAL_SETUP_FAILED",
    "ACTOR_CREDENTIAL_REQUIRED": "CREDENTIAL_SETUP_FAILED",
    "STATE_GENESIS_INSTANCE_BINDING_CONTRACT_REQUIRED": (
        "PARTIAL_STATE_UNSAFE_TO_RESUME"),
    "STATE_GENESIS_ACCEPTANCE_NOT_READY": "HEALTH_NOT_READY",
    "HEALTH_NOT_READY": "HEALTH_NOT_READY",
    "BOOTSTRAP_NOT_READY": "BOOTSTRAP_NOT_READY",
}

_DURABLE_POSTCONDITION_CODES = frozenset({
    "PROJECT_REGISTRY_POSTCONDITION_FAILED",
    "ACTOR_REGISTRY_POSTCONDITION_FAILED",
    "ACTOR_PROJECT_BINDINGS_POSTCONDITION_FAILED",
})

_REGISTRY_UNAVAILABLE_AFTER_DURABLE_WRITER_CODES = frozenset({
    "PROJECT_REGISTRY_UNAVAILABLE",
    "ACTOR_REGISTRY_UNAVAILABLE",
    "ACTOR_PROJECT_BINDINGS_UNAVAILABLE",
})


def _normalize_actor_role(actor_role):
    """Keep State Genesis and the product front door on one role validator."""
    if (not isinstance(actor_role, str) or not actor_role.strip()
            or len(actor_role.strip()) > 64):
        raise StateGenesisError("INVALID_ACTOR_ROLE", "actor_role is required")
    return actor_role.strip()


def _invalid_product_input(exc):
    return SetupProductError(
        getattr(exc, "code", "SETUP_PRODUCT_INPUT_INVALID"),
        "INVALID_INPUT",
        evidence={
            "error_type": type(exc).__name__,
            "durable_write_entered": False,
            "safe_rerun": False,
        })


def _prevalidate_product_actor(*, actor_id, actor_role, credential):
    """Invoke the existing Actor/Genesis authorities before any durable step."""
    try:
        normalized_actor = normalize_actor_id(actor_id)
        normalized_role = _normalize_actor_role(actor_role)
        ActorRegistry._validate_credential(credential)
    except (ActorRegistryError, StateGenesisError, TypeError, ValueError) as exc:
        raise _invalid_product_input(exc) from exc
    return normalized_actor, normalized_role


def _product_failure(code, *, evidence=None, exit_code=2):
    return SetupProductError(
        code, _PRODUCT_FAILURE_CLASS.get(code, "INVALID_INPUT"),
        evidence=evidence, exit_code=exit_code)


def _resolve_product_project(roots, *, project_id, working_dir):
    if (project_id is None) == (working_dir is None):
        raise SetupProductError(
            "EXACTLY_ONE_PROJECT_INPUT_REQUIRED", "INVALID_INPUT",
            evidence={"durable_write_entered": False,
                      "safe_rerun": False})
    if project_id is not None:
        if (not isinstance(project_id, str)
                or not project_id.startswith("project:")
                or project_id != project_id.strip()):
            raise SetupProductError(
                "INVALID_PROJECT_ID", "INVALID_INPUT",
                evidence={"durable_write_entered": False,
                          "safe_rerun": False})
        return project_id, "EXPLICIT_PROJECT_ID"
    try:
        resolved = resolve_project(
            working_dir=str(working_dir),
            run_dir_path=str(roots.config_root))
    except (OSError, ProjectResolutionError, ValueError) as exc:
        raise SetupProductError(
            "WORKING_DIRECTORY_PROJECT_NOT_RESOLVED", "INVALID_INPUT",
            evidence={"error_type": type(exc).__name__,
                      "durable_write_entered": False,
                      "safe_rerun": False}) from exc
    return resolved["project_id"], "REGISTERED_WORKING_DIRECTORY"


def _file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


_GATEWAY_APPLICATION_PROBE = """\
import sys
from console_runtime.paths import ResolvedEmhRoots
from console_runtime.mcp_server import build_mcp_application
roots = ResolvedEmhRoots.resolve(
    state_root=sys.argv[1], install_root=sys.argv[2], resource_root=sys.argv[3],
    data_root=sys.argv[4], config_root=sys.argv[5], run_root=sys.argv[6])
application, gateway, server = build_mcp_application(root_routes=roots)
if application is None or gateway is None or server is None:
    raise SystemExit(4)
"""


def _construct_gateway_with_artifact_python(roots, interpreter):
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("EMH_", "PYTHON", "GIT_"))
    }
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    try:
        completed = subprocess.run(
            [str(interpreter), "-I", "-B", "-c", _GATEWAY_APPLICATION_PROBE,
             str(roots.state_root), str(roots.install_root),
             str(roots.resource_root), str(roots.data_root),
             str(roots.config_root), str(roots.run_root)],
            cwd=str(roots.install_root), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SetupProductError(
            "GATEWAY_APPLICATION_CONSTRUCTION_FAILED",
            "GATEWAY_START_OR_STARTABILITY_FAILED",
            evidence={"error_type": type(exc).__name__,
                      "probe_stage": "IMPORT_AND_APPLICATION_CONSTRUCTION"},
            exit_code=3) from exc
    if completed.returncode != 0:
        raise SetupProductError(
            "GATEWAY_APPLICATION_CONSTRUCTION_FAILED",
            "GATEWAY_START_OR_STARTABILITY_FAILED",
            evidence={"probe_stage": "IMPORT_AND_APPLICATION_CONSTRUCTION",
                      "probe_returncode": completed.returncode},
            exit_code=3)


def _gateway_startability(roots, *, installation_control_root=None):
    """Import and construct the real Gateway with the artifact interpreter."""
    install = roots.install_root.resolve(strict=False)
    resource = roots.resource_root.resolve(strict=False)
    executing_install = Path(__file__).resolve().parents[2]
    if install != executing_install:
        raise SetupProductError(
            "INSTALL_ROOT_NOT_EXECUTING_CARRIER",
            "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)
    from .installation import Installation
    try:
        Installation(installation_control_root).verify_setup_target(roots)
    except Exception as exc:
        raise SetupProductError(
            getattr(exc, "code", "SETUP_APPROVED_INSTALLATION_TARGET_REQUIRED"),
            "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3) from exc
    gateway = install / "console" / "console_runtime" / "mcp_server.py"
    cli = install / "console" / "emh.py"
    schema = resource / "schema" / "v0.1" / "manifest.json"
    required = (gateway, cli, schema)
    if not all(path.is_file() for path in required):
        raise SetupProductError(
            "PRODUCT_CARRIER_INCOMPLETE",
            "GATEWAY_START_OR_STARTABILITY_FAILED",
            evidence={"missing_count": sum(not path.is_file() for path in required)},
            exit_code=3)

    runtime_manifest_path = install / "runtime-manifest.json"
    artifact_bound = runtime_manifest_path.is_file()
    source_commit = None
    source_tree = None
    if artifact_bound:
        interpreter = install / "python.exe"
        if (resource != install or not interpreter.is_file()
                or _key(interpreter) != _key(sys.executable)):
            raise SetupProductError(
                "ARTIFACT_ROOT_BINDING_INVALID",
                "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)
        try:
            manifest = json.loads(runtime_manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SetupProductError(
                "ARTIFACT_MANIFEST_INVALID",
                "GATEWAY_START_OR_STARTABILITY_FAILED",
                evidence={"error_type": type(exc).__name__}, exit_code=3) from exc
        source = manifest.get("source") if isinstance(manifest, dict) else None
        source_commit = source.get("commit") if isinstance(source, dict) else None
        source_tree = source.get("tree") if isinstance(source, dict) else None
        files = manifest.get("files") if isinstance(manifest, dict) else None
        indexed = {
            item.get("path"): item for item in files or []
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        }
        critical = (
            "console/emh.py", "console/console_runtime/setup.py",
            "console/console_runtime/mcp_server.py", "python.exe",
        )
        valid_identity = (
            manifest.get("runtime_manifest_version")
            == "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1"
            and isinstance(source_commit, str)
            and re.fullmatch(r"[0-9a-f]{40}", source_commit)
            and isinstance(source_tree, str)
            and re.fullmatch(r"[0-9a-f]{40}", source_tree)
            and all(
                name in indexed
                and indexed[name].get("sha256")
                == _file_sha256(install.joinpath(*name.split("/")))
                for name in critical)
        )
        dependency_names = {
            item.get("normalized_name") for item in manifest.get("dependencies", [])
            if isinstance(item, dict)
        }
        if not valid_identity or not {"mcp", "uvicorn"}.issubset(dependency_names):
            raise SetupProductError(
                "ARTIFACT_IDENTITY_NOT_VERIFIED",
                "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)
        _construct_gateway_with_artifact_python(roots, interpreter)
    else:
        raise SetupProductError(
            "ARTIFACT_RUNTIME_REQUIRED",
            "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)
    return {
        "startability_verified": True,
        "startable_from_artifact": True,
        "interpreter": "ARTIFACT_OWNED",
        "preflight": "IMPORT_AND_APPLICATION_CONSTRUCTION",
        "resident_lifecycle_managed_by_orchestrator": False,
        "source_checkout_required": False,
        "system_python_required": False,
        "source_commit": source_commit,
        "source_tree": source_tree,
    }


def _product_error_from_exception(exc, roots, stage):
    code = getattr(exc, "code", "SETUP_PRODUCT_FAILED")
    current = classify_setup_state(roots)
    evidence = {
        "error_type": type(exc).__name__,
        "observed_state_class": current.get("state_class"),
        "durable_step": stage.get("name"),
        "durable_write_entered": stage.get("durable_write_entered", False),
        "safe_rerun": False,
    }
    ambiguous = (
        code in _DURABLE_POSTCONDITION_CODES
        or (
            stage.get("durable_write_entered") is True
            and (
                isinstance(exc, OSError)
                or code in _REGISTRY_UNAVAILABLE_AFTER_DURABLE_WRITER_CODES
            )
        )
    )
    if ambiguous:
        evidence["cause_reason_code"] = code
        evidence["safe_rerun"] = True
        return SetupProductError(
            "DURABLE_STEP_OUTCOME_REQUIRES_REREAD",
            "DURABLE_STEP_OUTCOME_AMBIGUOUS",
            evidence=evidence)
    return _product_failure(code, evidence=evidence)


def orchestrate_setup_product(
        roots, *, project_id=None, working_dir=None, actor_id, actor_role,
        credential, _before_step=None, _after_step=None, _gateway_probe=None,
        installation_control_root=None, write_admission=None):
    """Compose verified Setup primitives into one bounded EMH Ready product path."""
    if not isinstance(roots, ResolvedEmhRoots):
        raise SetupProductError(
            "ROOT_ARGUMENT_INVALID", "INVALID_INPUT",
            evidence={"durable_write_entered": False,
                      "safe_rerun": False})
    actor_id, actor_role = _prevalidate_product_actor(
        actor_id=actor_id, actor_role=actor_role, credential=credential)
    if write_admission is not None:
        from .installation import artifacts, _identifier
        if (not installation_control_root or not isinstance(write_admission, dict)
                or set(write_admission) != {"operation_id", "expected_control_sha256"}
                or not _identifier(write_admission["operation_id"])
                or not artifacts.valid_digest(write_admission["expected_control_sha256"])):
            raise SetupProductError("SETUP_WRITE_OPERATION_BINDING_REQUIRED", "INVALID_INPUT")
    resolved_project, resolution_method = _resolve_product_project(
        roots, project_id=project_id, working_dir=working_dir)
    inspected = classify_setup_state(roots)
    state_before = inspected["state_class"]
    if inspected["status"] != "OK":
        code = (inspected.get("reason_codes") or [state_before])[0]
        raise SetupProductError(
            code, _PRODUCT_FAILURE_CLASS.get(
                state_before, _PRODUCT_FAILURE_CLASS.get(code, "INVALID_INPUT")),
            evidence={"state_class": state_before,
                      "durable_write_entered": False,
                      "safe_rerun": False})
    action = {
        "ABSENT": "INITIALIZE",
        "EMPTY": "INITIALIZE",
        "RECOGNIZED_PARTIAL_EMH": "BOUNDED_RESUME",
        "RECOGNIZED_COMPLETE_EMH": "VERIFY_AND_NO_OP",
    }.get(state_before)
    if action is None:
        raise SetupProductError(
            "SETUP_STATE_ACTION_UNAVAILABLE",
            "PARTIAL_STATE_UNSAFE_TO_RESUME",
            evidence={"state_class": state_before})

    gateway = (_gateway_probe(roots) if _gateway_probe is not None else
               _gateway_startability(roots, installation_control_root=installation_control_root))
    if gateway.get("startability_verified") is not True:
        raise SetupProductError(
            "GATEWAY_STARTABILITY_NOT_VERIFIED",
            "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)

    stage = {"name": "PREWRITE_VALIDATION", "durable_write_entered": False}

    def before_step(name):
        stage.update(name=name, durable_write_entered=False)
        if _before_step is not None:
            _before_step(name)

    def enter_durable_step(name):
        stage.update(name=name, durable_write_entered=True)

    def after_step(name):
        if _after_step is not None:
            _after_step(name)

    try:
        genesis = initialize_setup_state(
            roots, project_id=resolved_project, actor_id=actor_id,
            actor_role=actor_role, credential=credential,
            _before_step=before_step, _after_step=after_step,
            _enter_durable_step=enter_durable_step)
    except (StateGenesisError, ProjectRegistryError, ActorRegistryError,
            ActorProjectBindingError, OSError, TypeError, ValueError) as exc:
        current = classify_setup_state(roots)
        if (isinstance(exc, (ProjectRegistryError, ActorRegistryError,
                            ActorProjectBindingError))
                and current.get("state_class") == "RECOGNIZED_COMPLETE_EMH"):
            try:
                genesis = initialize_setup_state(
                    roots, project_id=resolved_project, actor_id=actor_id,
                    actor_role=actor_role, credential=credential)
            except (StateGenesisError, ProjectRegistryError, ActorRegistryError,
                    ActorProjectBindingError, OSError, TypeError, ValueError) as retry:
                raise _product_error_from_exception(retry, roots, stage) from retry
        else:
            raise _product_error_from_exception(exc, roots, stage) from exc

    final = classify_setup_state(roots)
    if final.get("state_class") != "RECOGNIZED_COMPLETE_EMH":
        raise SetupProductError(
            "FINAL_STATE_NOT_COMPLETE", "PARTIAL_STATE_UNSAFE_TO_RESUME",
            evidence={"state_class": final.get("state_class")})
    if genesis.get("health_safe") is not True:
        raise SetupProductError("HEALTH_NOT_READY", "HEALTH_NOT_READY", exit_code=3)
    if genesis.get("bootstrap_status") != "ENGINEERING_CONTEXT_READY":
        raise SetupProductError(
            "BOOTSTRAP_NOT_READY", "BOOTSTRAP_NOT_READY", exit_code=3)
    write_result = None
    delivery_registration = None
    if write_admission is not None:
        from . import console_credential_authority as console_cred
        from .installation import Installation, InstallationError, _setup_roots
        manager = Installation(installation_control_root)
        fresh_new_delivery = (
            state_before in ("ABSENT", "EMPTY")
            and action == "INITIALIZE"
            and genesis.get("authority_changed") is True
        )
        try:
            record = manager.read()
            if not record or not record.get("current") or _setup_roots(record["current"]) != roots:
                raise InstallationError("SETUP_WRITE_ROOT_BINDING_MISMATCH")
            write_result = manager.initialize_setup_writes(
                project_id=resolved_project, **write_admission)
            refreshed = manager.read()
            if write_result.get("written") is True:
                if fresh_new_delivery:
                    delivery_registration = console_cred.register_initial_delivery(
                        manager,
                        refreshed,
                        delivered_by=f"setup.orchestrate_setup_product:{Path(__file__).resolve()}",
                        expected_operation_id=write_admission["operation_id"],
                    )
                else:
                    # Pre-existing complete or partial state gaining local_write for the first time
                    # cannot prove Console was never previously enabled: read-only, zero eligibility minted.
                    readback = console_cred.readback_initial_delivery(manager, refreshed)
                    delivery_registration = {
                        **readback,
                        "status": "NOT_ELIGIBLE_PREEXISTING_STATE",
                        "registered": False,
                        "state_before": state_before,
                        "reason_code": "CONSOLE_DELIVERY_REGISTRATION_REQUIRES_FRESH_NEW_DELIVERY",
                    }
            else:
                # Completed-installation or retry reentry is strictly read-only: never backfills eligibility.
                delivery_registration = console_cred.readback_initial_delivery(
                    manager, refreshed)
        except InstallationError as exc:
            raise SetupProductError(exc.code, "WRITE_ADMISSION_NOT_ESTABLISHED",
                evidence={"setup_complete": True, "write_effect_requires_readback": True}) from exc
    return {
        **({"write_admission": write_result} if write_result is not None else {}),
        **({"console_delivery_registration": delivery_registration} if delivery_registration is not None else {}),
        "schema_version": PRODUCT_SCHEMA_VERSION,
        "setup_status": "OK",
        "result": "EMH_READY",
        "state_before": state_before,
        "state_class": final["state_class"],
        "action": action,
        "project_id": resolved_project,
        "project_resolution": resolution_method,
        "actor_id": actor_id,
        "project_ready": True,
        "actor_ready": True,
        "actor_project_binding_ready": True,
        "health": "OK",
        "bootstrap": "ENGINEERING_CONTEXT_READY",
        "gateway": gateway,
        "credential_delivery": (
            "NOT_REISSUED" if state_before == "RECOGNIZED_COMPLETE_EMH"
            else genesis.get("credential_delivery")),
        "authority_changed": genesis.get("authority_changed"),
        "runtime_materialization_changed": bool(
            genesis.get("changed") and not genesis.get("authority_changed")),
        "canonical_revision": genesis.get("canonical_revision"),
        "auth3_required": False,
        "trae_integration_started": False,
        "cross_registry_transactionality_claimed": False,
    }
