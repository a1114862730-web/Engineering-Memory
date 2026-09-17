"""One per-user installation selection and recoverable ownership transfer.

This is an on-demand Setup/Distribution control plane, not a resident or business
registry. Its record owns desired configuration and pending intent only. Task,
process and listener observations are never committed as a second RUNNING truth.
"""
from contextlib import contextmanager
import argparse
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import uuid

from runtime.writer_lock import WriterLock, WriterAlreadyActiveError
from . import artifact_verification as artifacts
from . import windows_installation as windows
from .distribution import DistributionRoots, standard_discovery_locator_path


VERSION = "EMH_INSTALLATION_SELECTION_V1"
VERSION_V2 = "EMH_INSTALLATION_SELECTION_V2"
WRITE_MODES = frozenset(("V2_WRITABLE", "WRITE_BLOCKED", "LEGACY_ACTIVE", "RECOVERY_REQUIRED"))
RECORD = "selection.json"
RUNTIME_RECORD = "incarnation.json"
TASK = "EMH-MCP-Gateway"
RUNTIME_RECORD_V2 = "controller-child.json"
LAUNCH_INTENT = "launch-intent.json"


class InstallationError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def atomic_record(path, body):
    path = Path(path)
    temporary = path.with_name(".%s.%s.tmp" % (path.name, uuid.uuid4().hex))
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(body, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "nt":
            import win32file
            # REPLACE_EXISTING | WRITE_THROUGH. Never report a durable intent
            # merely because a userspace buffer or rename call completed.
            win32file.MoveFileEx(str(temporary), str(path), 1 | 8)
        else:
            os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_record(path):
    try:
        with Path(path).open('rb') as handle:
            raw = handle.read(128 * 1024 + 1)
    except FileNotFoundError:
        return None
    if len(raw) > 128 * 1024:
        raise InstallationError("CONTROL_RECORD_TOO_LARGE")
    try:
        def unique_fields(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError('duplicate control field')
                result[key] = value
            return result
        value = json.loads(raw, object_pairs_hook=unique_fields)
    except (UnicodeError, ValueError) as exc:
        raise InstallationError("CONTROL_RECORD_CORRUPT") from exc
    if not isinstance(value, dict):
        raise InstallationError("CONTROL_RECORD_CORRUPT")
    return value


def default_control_root():
    # Not AppData: its ancestry may grant application capabilities write access.
    try:
        home = Path.home()
    except RuntimeError:
        # Minimal supported Windows CLI environments need not carry HOME or
        # USERPROFILE. The current logon token supplies the existing OS locator.
        # Failure to obtain it is not permission to classify a store as scratch.
        if os.name != "nt":
            raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE")
        try:
            home = windows.current_profile_directory()
        except Exception as exc:
            raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE") from exc
    return home / ".emh-installation"


def production_binding(selection):
    roots = _roots(selection)
    path = (roots.runtime_root / "candidates.jsonl" if selection["layout"] == "legacy"
            else roots.data_root / "candidates" / "candidates.jsonl")
    return {"path": str(path), "lock_root": str(path.parent / (".%s.lock" % path.name))}


def _plain_path(path):
    """Reject unresolved aliases before assigning a storage role."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise InstallationError("STORE_PATH_UNRESOLVED")
    for part in (path, *path.parents):
        if part.exists():
            info = part.lstat()
            if part.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                raise InstallationError("STORE_PATH_ALIAS_REJECTED")
    return windows.path_key(path)


def candidate_mutation_context(path):
    """Fresh production admission. An explicit invalid root never falls back."""
    target = Path(os.path.abspath(path))
    target_key = _plain_path(target)
    explicit = os.environ.get("EMH_CONTROL_ROOT")
    try:
        root = Path(explicit) if explicit is not None else default_control_root()
    except RuntimeError as exc:
        raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE") from exc
    if explicit is not None and (not explicit or not root.is_absolute() or not root.is_dir()):
        raise InstallationError("CONTROL_ROOT_INVALID")
    if not root.exists():
        # Only a provably isolated temp path can operate without an Installation.
        # This is a path role, never an opt-out flag on production callers.
        scratch = Path(tempfile.gettempdir()).resolve()
        if target.is_relative_to(scratch) and explicit is None:
            if target.is_file() and target.stat().st_nlink != 1:
                raise InstallationError("STORE_PATH_ALIAS_REJECTED")
            return None
        raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE")
    with windows.path_guard(root):
        record = Installation(root, scheduler=object()).read()
        if not record or not record["current"]:
            raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE")
        selected = record["current"]
        binding = production_binding(selected)
        production_key = _plain_path(binding["path"])
        same_object = windows.same_file_identity(target, binding["path"])
        if target_key == production_key and same_object is False:
            raise InstallationError("AMBIGUOUS_PRODUCTION_PATH")
        # A missing exact selected name can be created under the authoritative
        # lock. A different spelling needs physical identity, even if normcase
        # collapses it (Windows directories can be case sensitive).
        exact_name = os.path.abspath(target) == os.path.abspath(binding["path"])
        if same_object is not True and not exact_name:
            if target_key == production_key:
                raise InstallationError("AMBIGUOUS_PRODUCTION_PATH")
            roots = _roots(selected)
            if any(target.is_relative_to(value) for value in (roots.data_root, roots.runtime_root,
                                                              roots.install_root, roots.config_root)):
                raise InstallationError("ALTERNATE_PRODUCTION_STORE_DENIED")
            if target.is_relative_to(Path(tempfile.gettempdir()).resolve()):
                if target.is_file() and target.stat().st_nlink != 1:
                    raise InstallationError("STORE_PATH_ALIAS_REJECTED")
                return None
            raise InstallationError("STORE_ROLE_UNRESOLVED")
        if record["version"] != VERSION_V2:
            raise InstallationError("PRODUCTION_GUARD_NOT_ESTABLISHED")
        guard = record["guard"]
        if guard["mode"] != "V2_WRITABLE" or record["pending"] is not None:
            raise InstallationError("PRODUCTION_WRITE_BLOCKED")
        return {**binding, "control_root": str(root), "revision": guard["revision"],
                "selection_id": selected["selection_id"], "mode": guard["mode"]}


def validate_guard(record):
    guard = record["guard"]
    if (not isinstance(guard, dict) or set(guard) != {
            "controller", "production", "mode", "revision", "operation"}
            or guard["mode"] not in WRITE_MODES or type(guard["revision"]) is not int
            or guard["revision"] < 1 or record["current"] is None):
        raise InstallationError("CONTROL_GUARD_INVALID")
    validate_selection(guard["controller"])
    if guard["production"] != production_binding(record["current"]):
        raise InstallationError("PRODUCTION_BINDING_CONFLICT")
    controller, application = guard["controller"], record["current"]
    if (controller["task_name"] != application["task_name"]
            or controller["task_identity"] != application["task_identity"]):
        raise InstallationError("CONTROLLER_TASK_CONFLICT")
    operation = guard["operation"]
    if operation is not None:
        if (not isinstance(operation, dict) or set(operation) != {
                "id", "before", "expected_after_sha256", "expected_physical_class"}
                or not _identifier(operation["id"])
                or not artifacts.valid_digest(operation["expected_after_sha256"])
                or operation["expected_physical_class"] != "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT"
                or not isinstance(operation["before"], dict)):
            raise InstallationError("CONTROL_GUARD_OPERATION_INVALID")


def recovery_decision(record, facts):
    """Pure decision over validated pending plus fresh, bounded observations.

    A report is not executable authority. Both plan and resume call this model;
    resume never accepts a caller-supplied report or an observation cache.
    Steps after a mutation remain conditional on fresh full-identity/readiness
    gates. Unknown observations have no mutation plan.
    """
    pending = record and record['pending']
    target = pending and pending['target']
    result = {'status': 'BLOCKED', 'reason_code': None,
        'operation_id': pending and pending['id'],
        'selection_id': target and target['selection_id'],
        'stage': pending and pending['stage'],
        'current_state': copy.deepcopy(facts), 'recognized_pending': bool(pending),
        'expected_target': copy.deepcopy(target), 'preconditions': [],
        'blockers': [], 'required_mutations': [], 'steps': [],
        'forbidden_mutations': ['CREATE_NEW_OPERATION', 'CREATE_NEW_SELECTION',
            'REWRITE_TARGET', 'MOVE_PERSISTENT_ROOTS', 'CHANGE_CREDENTIAL', 'OPERATE_TUNNEL'],
        'plan_is_authorization': False, 'subsequent_gates_recomputed': True,
        'security_side_effect_on_execution_conflict': 'POSSIBLE_OR_OBSERVED',
        'automatic_restore_descriptor': False}
    def block(reason):
        result.update(reason_code=reason, blockers=[reason], recovery_class='BLOCKED')
        return result
    if facts.get('error'):
        return block(facts['error'])
    if not pending:
        result.update(status='NO_PENDING_OPERATION', recovery_class='NO_PENDING_OPERATION')
        return result
    kind, stage = pending['kind'], pending['stage']
    task = facts['task']
    target_present = bool(task and (task['identity'] == target['task_identity']
        or task.get('definition_identity') == target['task_identity']))
    exact = bool(task and task['identity'] == target['task_identity'])
    old = pending['before'] or pending['retirement'].get('legacy')
    old_present = bool(task and old and task['identity'] == old['task_identity'])
    if kind in ('start', 'transfer') and facts['planned_identity'] != target['task_identity']:
        return block('TASK_SECURITY_PLAN_CONFLICT')
    if stage == 'selected' or kind == 'start':
        if not target_present:
            return block('OWNERSHIP_CONFLICT')
    elif not target_present and not old_present and not (task is None and (old is None or kind == 'uninstall')):
        return block('OWNERSHIP_CONFLICT')
    if (target_present and kind == 'transfer') or task is None:
        if facts['old_process'] != 'ABSENT':
            return block('UNREGISTERED_LIVE_PROCESS')
    if old_present and not target_present and facts['old_process'] == 'OTHER_INCARNATION':
        return block('RETIREMENT_INCARNATION_CONFLICT')
    active = bool(task and (task['instances'] or task['state'] in (2, 4)))
    if exact and facts['runtime_status'] not in ('RUNNING', 'INSTALLED_STOPPED'):
        return block('TASK_PROCESS_LISTENER_CORRELATION')
    if active and facts['runtime_status'] != 'RUNNING':
        return block('TASK_PROCESS_LISTENER_CORRELATION')
    if old_present and active and kind != 'start' and not facts['retirement_correlated']:
        return block('RETIREMENT_INCARNATION_CONFLICT')
    if facts['listeners'] and facts['runtime_status'] != 'RUNNING':
        return block('LISTENER_OWNERSHIP_CONFLICT')
    if not active and facts['runtime_owner_active']:
        return block('RUNTIME_OWNER_STILL_ACTIVE')
    if not exact and target_present:
        if kind != 'transfer' or not facts['security_recovery_approved']:
            return block('TASK_SECURITY_RECOVERY_NOT_AUTHORIZED')
    steps = []
    if stage == 'intent' and kind != 'start':
        if old_present and (kind != 'transfer' or not target_present):
            steps.append('RETIRE_PREDECESSOR')
        if kind == 'uninstall':
            if task is not None:
                steps.append('DELETE_TARGET_TASK')
            steps += ['REMOVE_MATCHING_LOCATOR', 'COMMIT_UNINSTALL']
        elif kind == 'stop':
            steps.append('COMMIT_STOP')
        else:
            if not target_present:
                steps.append('REGISTER_TARGET_DEFINITION')
            if target_present and not exact:
                steps.append('APPLY_PLANNED_SECURITY_DESCRIPTOR')
            steps += ['VERIFY_FULL_TARGET_IDENTITY', 'PERSIST_SELECTED']
    if kind in ('start', 'transfer'):
        if stage == 'selected' and not exact:
            steps.append('APPLY_PLANNED_SECURITY_DESCRIPTOR')
        steps.append('VERIFY_FULL_TARGET_IDENTITY')
        if not task or not task['enabled']:
            steps.append('ENABLE_TARGET')
        if not active:
            steps.append('START_TARGET')
        steps += ['VERIFY_READINESS', 'COMMIT_OPERATION']
    result.update(status='RECOVERY_PLAN', recovery_class=(
        'SECURITY_RECONCILIATION_REQUIRED' if 'APPLY_PLANNED_SECURITY_DESCRIPTOR' in steps
        else 'PENDING_RECOVERY'), steps=steps,
        required_mutations=[step for step in steps if not step.startswith('VERIFY_')],
        preconditions=['VALIDATED_PENDING', 'FRESH_TASK_OBSERVATION',
            'PROCESS_LISTENER_CORRELATION', 'PROTECTED_ARTIFACT_AND_ROOTS'],
        target={'definition': 'EXACT_PENDING_TARGET' if target_present else 'PREDECESSOR_OR_ABSENT',
            'security': 'EXACT' if exact else ('RECONCILIATION_REQUIRED' if target_present else 'REGISTRATION_REQUIRED'),
            'enabled': task and task['enabled'], 'running_instances': len(task['instances']) if task else 0},
        retirement={'old_process_present': facts['old_process'] != 'ABSENT',
            'legacy_retired': bool(pending['retirement'].get('legacy') and facts['old_process'] == 'ABSENT')})
    result['explicitly_not_required'] = result['forbidden_mutations'] + [
        name for name in ('REGISTER_TARGET_DEFINITION', 'RETIRE_PREDECESSOR') if name not in steps]
    result['conditional_steps'] = (['REOBSERVE_REGISTERED_TARGET',
        'APPLY_PLANNED_SECURITY_DESCRIPTOR_IF_APPROVED_MISMATCH']
        if 'REGISTER_TARGET_DEFINITION' in steps else [])
    return result


def selected_cli_routes(carrier_root, *, control_root=None):
    """Read-only route selection for installed CLI; source checkout stays source.

    An unselected artifact must not silently initialize stores next to its code.
    Setup/preflight/installation commands pass their own explicit roots instead.
    """
    carrier = Path(carrier_root)
    if not (carrier / "runtime-manifest.json").is_file():
        return None
    installation = Installation(control_root)
    with windows.path_guard(installation.root):
        record = installation.read()
        selection = record and record["current"]
        if (not selection or windows.path_key(selection["roots"]["install_root"])
                != windows.path_key(carrier) or record["pending"] is not None):
            raise InstallationError("CLI_INSTALLATION_NOT_COMMITTED")
        installation._verify(selection)
        roots = _roots(selection)
        from .paths import ResolvedEmhRoots
        for key, value in roots.release_environment().items():
            os.environ[key] = value
        if selection["layout"] == "legacy":
            return None
        return ResolvedEmhRoots.resolve(state_root=roots.runtime_root.parent,
            install_root=roots.install_root, resource_root=roots.resource_root,
            data_root=roots.data_root, run_root=roots.runtime_root, config_root=roots.config_root)


def _roots(selection):
    values = selection["roots"]
    if not isinstance(values, dict) or set(values) != {"install_root", "resource_root", "data_root", "runtime_root", "config_root"}:
        raise InstallationError("STORAGE_ROUTE_INVALID")
    if any(not isinstance(value, str) or not Path(value).is_absolute()
           or ".." in Path(value).parts for value in values.values()):
        raise InstallationError("STORAGE_ROUTE_INVALID")
    roots = DistributionRoots(**{key: Path(value) for key, value in values.items()})
    if selection["layout"] == "legacy":
        if (roots.config_root != roots.runtime_root
                or roots.runtime_root != roots.data_root / "console" / "run"):
            raise InstallationError("LEGACY_LAYOUT_MISMATCH")
    elif selection["layout"] == "split_setup":
        state = roots.runtime_root.parent
        if (roots.data_root != state / "data" or roots.config_root != state / "config"
                or roots.runtime_root != state / "run"):
            raise InstallationError("SPLIT_LAYOUT_MISMATCH")
    else:
        raise InstallationError("UNKNOWN_STORAGE_LAYOUT")
    return roots


def _identifier(value):
    return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def validate_process(value):
    if (not isinstance(value, dict) or set(value) != {"pid", "creation_time", "executable", "owner_sid"}
            or type(value["pid"]) is not int or value["pid"] <= 0
            or type(value["creation_time"]) is not int or value["creation_time"] <= 0
            or not isinstance(value["executable"], str) or not Path(value["executable"]).is_absolute()
            or not isinstance(value["owner_sid"], str) or not value["owner_sid"]):
        raise InstallationError("PROCESS_IDENTITY_INVALID")


def validate_runtime(value):
    if (not isinstance(value, dict) or set(value) != {"version", "selection_id", "incarnation", "process"}
            or value["version"] != VERSION or not _identifier(value["selection_id"])
            or not _identifier(value["incarnation"])):
        raise InstallationError("RUNTIME_RECORD_INVALID")
    validate_process(value["process"])


def validate_stop_request(value):
    if (not isinstance(value, dict) or set(value) != {
            "version", "operation_id", "selection_id", "incarnation", "process", "request"}
            or not _identifier(value["operation_id"]) or value["request"] != "GRACEFUL_STOP"):
        raise InstallationError("STOP_REQUEST_INVALID")
    validate_runtime({key: value[key] for key in ("version", "selection_id", "incarnation", "process")})


def validate_selection(value):
    required = {"selection_id", "artifact", "layout", "roots", "task_name",
                "task_identity", "port", "delegation_mode", "projection_restore", "release_order", "locator_path"}
    if (not isinstance(value, dict) or set(value) != required
            or not _identifier(value["selection_id"])
            or not isinstance(value["task_name"], str) or not value["task_name"]
            or any(c in value["task_name"] for c in "\\/\x00")
            or not artifacts.valid_digest(value["task_identity"])
            or type(value["port"]) is not int or not 1 <= value["port"] <= 65535
            or value["delegation_mode"] not in ("MANUAL", "DELEGATED", "CONFIRM_ON_HIGH_IMPACT")
            or type(value["projection_restore"]) is not bool
            or not isinstance(value["locator_path"], str) or not Path(value["locator_path"]).is_absolute()
            or type(value["release_order"]) is not int or value["release_order"] < 1
            or not isinstance(value["artifact"], dict)
            or set(value["artifact"]) != {"archive_sha256", "manifest_sha256"}
            or not all(artifacts.valid_digest(item) for item in value["artifact"].values())):
        raise InstallationError("CONTROL_SELECTION_INVALID")
    _roots(value)


class Installation:
    def __init__(self, control_root=None, *, scheduler=None):
        self.root = Path(control_root or default_control_root())
        if not self.root.is_absolute():
            raise InstallationError("ABSOLUTE_CONTROL_ROOT_REQUIRED")
        self.scheduler = scheduler if scheduler is not None else windows.Scheduler()

    def read(self):
        record = read_record(self.root / RECORD)
        if record is None:
            return None
        if record.get("version") not in (VERSION, VERSION_V2):
            raise InstallationError("UNSUPPORTED_CONTROL_RECORD_VERSION")
        required = {"version", "owner_sid", "current", "pending", "release_floor"}
        if record["version"] == VERSION_V2:
            required.add("guard")
        if (set(record) != required
                or record["owner_sid"] != windows.current_sid()
                or type(record["release_floor"]) is not int or record["release_floor"] < 0):
            raise InstallationError("CONTROL_RECORD_INVALID")
        if record["current"] is not None:
            validate_selection(record["current"])
        pending = record["pending"]
        if pending is not None:
            if (not isinstance(pending, dict) or set(pending) != {
                    "id", "kind", "before", "target", "retirement", "stage"}
                    or pending["kind"] not in ("transfer", "start", "stop", "uninstall")
                    or pending["stage"] not in ("intent", "selected")
                    or not _identifier(pending["id"])):
                raise InstallationError("CONTROL_PENDING_INVALID")
            validate_selection(pending["target"])
            if pending["before"] is not None:
                validate_selection(pending["before"])
            if not isinstance(pending["retirement"], dict):
                raise InstallationError("CONTROL_PENDING_INVALID")
            if pending["stage"] == "selected" and record["current"] != pending["target"]:
                raise InstallationError("CONTROL_SELECTION_CONFLICT")
            if pending["stage"] == "intent" and record["current"] != pending["before"]:
                raise InstallationError("CONTROL_SELECTION_CONFLICT")
            if pending["kind"] != "transfer" and (
                    pending["before"] is None or pending["before"] != pending["target"]
                    or pending["stage"] != "intent"):
                raise InstallationError("CONTROL_PENDING_INVALID")
            if pending["kind"] == "transfer":
                if record["version"] == VERSION and pending["target"]["release_order"] <= record["release_floor"]:
                    raise InstallationError("CONTROL_DOWNGRADE_REJECTED")
                before = pending["before"]
                if before and (before["selection_id"] == pending["target"]["selection_id"]
                        or before["layout"] != pending["target"]["layout"]
                        or before["task_name"] != pending["target"]["task_name"]
                        or before["locator_path"] != pending["target"]["locator_path"]
                        or any(before["roots"][key] != pending["target"]["roots"][key]
                               for key in ("data_root", "config_root", "runtime_root"))):
                    raise InstallationError("CONTROL_SELECTION_CONFLICT")
            retirement = pending["retirement"]
            if retirement:
                if set(retirement) == {"process", "incarnation"}:
                    validate_process(retirement["process"])
                    if pending["before"] is None or not _identifier(retirement["incarnation"]):
                        raise InstallationError("CONTROL_RETIREMENT_INVALID")
                elif set(retirement) == {"legacy", "authorization_ref"}:
                    legacy = retirement["legacy"]
                    if (pending["kind"] != "transfer" or pending["before"] is not None
                            or pending["target"]["layout"] != "legacy"
                            or not isinstance(retirement["authorization_ref"], str)
                            or not retirement["authorization_ref"]
                            or not isinstance(legacy, dict) or set(legacy) != {
                                "task_name", "task_identity", "process", "instance_guid", "port", "data_root", "executable_sha256"}
                            or legacy["task_name"] != pending["target"]["task_name"]
                            or legacy["data_root"] != pending["target"]["roots"]["data_root"]
                            or legacy["port"] != pending["target"]["port"]
                            or not artifacts.valid_digest(legacy["task_identity"])
                            or not artifacts.valid_digest(legacy["executable_sha256"])
                            or not isinstance(legacy["instance_guid"], str) or not legacy["instance_guid"]):
                        raise InstallationError("CONTROL_RETIREMENT_INVALID")
                    validate_process(legacy["process"])
                else:
                    raise InstallationError("CONTROL_RETIREMENT_INVALID")
        if (record["version"] == VERSION and record["current"] is not None and pending is None
                and record["release_floor"] != record["current"]["release_order"]):
            raise InstallationError("CONTROL_RELEASE_FLOOR_CONFLICT")
        for selection in (record["current"], pending and pending["target"], pending and pending["before"]):
            if selection is not None and windows.path_key(selection["roots"]["install_root"]) != windows.path_key(
                    self.root / "artifacts" / selection["artifact"]["archive_sha256"]):
                raise InstallationError("ARTIFACT_OUTSIDE_PROTECTED_INSTALLATION")
        if record["version"] == VERSION_V2:
            validate_guard(record)
            controller = record["guard"]["controller"]
            if windows.path_key(controller["roots"]["install_root"]) != windows.path_key(
                    self.root / "artifacts" / controller["artifact"]["archive_sha256"]):
                raise InstallationError("ARTIFACT_OUTSIDE_PROTECTED_INSTALLATION")
        return record

    @contextmanager
    def locked(self, *, create=False):
        if create and not self.root.exists():
            windows.protect_new_directory(self.root)
        with windows.path_guard(self.root):
            lock = WriterLock(str(self.root))
            lock.acquire()
            try:
                yield
            finally:
                lock.release()

    def save(self, value):
        atomic_record(self.root / RECORD, value)

    def establish_guard(self):
        """V1 migration publishes a blocked V2 record under the operation lock."""
        with self.locked():
            record = self.read()
            if not record or not record["current"] or record["pending"]:
                raise InstallationError("GUARD_REQUIRES_COMMITTED_SELECTION")
            if record["version"] == VERSION_V2:
                return record
            record["version"] = VERSION_V2
            record["guard"] = {"controller": copy.deepcopy(record["current"]),
                "production": production_binding(record["current"]), "mode": "WRITE_BLOCKED",
                "revision": 1, "operation": None}
            validate_guard(record)
            self.save(record)
            return self.read()

    def _retained_owner(self, lock, acquired_identity):
        if (lock is not getattr(self, "_runtime_owner", None) or not lock.held
                or windows.path_key(lock.data_dir) != windows.path_key(self.root / "runtime-owner")
                or acquired_identity != getattr(self, "_controller_identity", None)):
            raise InstallationError("EXACT_RETAINED_RUNTIME_OWNER_REQUIRED")
        with windows.ProcessHandle(os.getpid()) as process:
            if process.exited() or process.identity() != acquired_identity:
                raise InstallationError("CONTROLLER_IDENTITY_CHANGED")

    @contextmanager
    def store_exclusive(self, record):
        """Short-lived data lock, distinct from controller lifetime ownership."""
        validate_guard(record)
        lock = WriterLock(record["guard"]["production"]["lock_root"])
        deadline = time.monotonic() + 30
        while True:
            try:
                lock.acquire()
                break
            except WriterAlreadyActiveError:
                if time.monotonic() >= deadline:
                    raise InstallationError("ADMITTED_WRITER_DRAIN_TIMEOUT")
                time.sleep(.01)
        try:
            fresh = self.read()
            if (fresh["guard"]["production"] != record["guard"]["production"]
                    or fresh["guard"]["mode"] not in ("WRITE_BLOCKED", "RECOVERY_REQUIRED")):
                raise InstallationError("MAINTENANCE_CONTROL_CHANGED")
            yield lock
        finally:
            lock.release()

    def block_writes(self):
        with self.locked():
            record = self.read()
            if not record or record["version"] != VERSION_V2:
                raise InstallationError("PRODUCTION_GUARD_NOT_ESTABLISHED")
            record["guard"]["mode"] = "WRITE_BLOCKED"
            record["guard"]["revision"] += 1
            self.save(record)
        # Publication alone does not prove drain; admission owns this same lock.
        #
        # RT-01 作用域修正（独立复核裁决）：`store_exclusive` 取的锁来自
        # `production_binding()`，其 `lock_root` 是 **Candidate Store** 的 admission
        # 锁（<data_root>/candidates/.candidates.jsonl.lock），**不是** canonical
        # Journal 的 writer lock（后者在 runtime/engine.py 里对 journal root 取锁，
        # 是另一条路径、另一把锁）。
        #
        # 因此原来的 `admitted_writers_drained: True` 是**范围过宽**的措辞：它能
        # 证明的只是"Candidate Store 的准入写入者当时已排空"，而且锁在本函数返回
        # 前就已释放。它**不能**证明 canonical Journal 没有写入者。
        #
        # 这里不改行为（不改锁、不改持久化的 WRITE_BLOCKED，实测该持久态会继续
        # 拒绝后续写入），只把**声称的范围说准确**：保留旧字段以免破坏既有消费者，
        # 同时给出带范围信息的字段与显式否定项。
        with self.store_exclusive(record):
            lock_root = record["guard"]["production"]["lock_root"]
            return {
                "mode": "WRITE_BLOCKED",
                # 保留：既有消费者语义不变
                "admitted_writers_drained": True,
                # 新增：把范围说清楚，供下游门判断它是否够用
                "admitted_writers_drained_scope": "CANDIDATE_STORE_ADMISSION_LOCK",
                "admitted_writers_drained_lock_root": str(lock_root),
                "admitted_writers_drained_released_before_return": True,
                "canonical_journal_writer_observed": False,
                "scope_note": (
                    "Candidate Store admission writers were drained under this lock. "
                    "The canonical Journal writer lock is a different lock and is NOT "
                    "observed here; a quiescence claim covering all writers must "
                    "additionally check the journal root writer lock."
                ),
            }

    def suppress_task(self, name):
        observed = self.scheduler.observe(name)
        if observed is None:
            return {"task": name, "absent": True}
        captured = observed["identity"]
        self.scheduler.enable(name, captured, False)
        after = self.scheduler.observe(name)
        if not after or after["identity"] != captured or after["enabled"]:
            raise InstallationError("TASK_OWNERSHIP_CONFLICT")
        return after

    def flatten_selected(self, *, runtime_owner, controller_identity):
        self._retained_owner(runtime_owner, controller_identity)
        self.block_writes()
        with self.locked():
            record = self.read()
            if self.observe_v2(record)["status"] != "INSTALLED_STOPPED":
                raise InstallationError("CHILD_RETIREMENT_REQUIRED")
            from . import candidate_store_maintenance as maintenance
            path = Path(record["guard"]["production"]["path"])
            with self.store_exclusive(record) as lock:
                before = maintenance.observe_store(path)
                payload = maintenance.flatten_bytes(path.read_bytes())
                operation = {"id": uuid.uuid4().hex, "before": before,
                    "expected_after_sha256": artifacts.digest_bytes(payload),
                    "expected_physical_class": maintenance.PURE_LEGACY}
                record["guard"]["operation"] = operation
                record["guard"]["revision"] += 1
                self.save(record)
                # Reread durable intent before replace; never trust a caller token.
                if self.read()["guard"]["operation"] != operation:
                    raise InstallationError("DURABLE_OPERATION_BINDING_REQUIRED")
                try:
                    result = maintenance.replace_flattened(path, before=before,
                        payload=payload, operation=operation, retained_lock=lock)
                except Exception:
                    record["guard"]["mode"] = "RECOVERY_REQUIRED"
                    record["guard"]["revision"] += 1
                    self.save(record)
                    raise
                record["guard"]["operation"] = None
                record["guard"]["revision"] += 1
                self.save(record)
                return result

    def publish_write_mode(self, mode, *, runtime_owner, controller_identity):
        if mode not in ("V2_WRITABLE", "LEGACY_ACTIVE"):
            raise InstallationError("WRITE_MODE_INVALID")
        self._retained_owner(runtime_owner, controller_identity)
        with self.locked():
            record = self.read()
            if record["pending"] or record["guard"]["operation"]:
                raise InstallationError("PENDING_OPERATION_REQUIRES_RESUME")
            with self.store_exclusive(record):
                if self.observe_v2(record)["status"] != "INSTALLED_STOPPED":
                    raise InstallationError("CHILD_RETIREMENT_REQUIRED")
                if mode == "LEGACY_ACTIVE":
                    from .candidate_store_maintenance import observe_store
                    if not observe_store(record["guard"]["production"]["path"])["legacy_safe"]:
                        raise InstallationError("LEGACY_ACTIVE_REQUIRES_PURE_LEGACY")
                record["guard"]["mode"] = mode
                record["guard"]["revision"] += 1
                self.save(record)
                return self.read()

    def select_application(self, target):
        """Queue one verified child switch; the retained controller executes it."""
        with self.locked():
            record = self.read()
            if not record or record["version"] != VERSION_V2 or record["pending"]:
                raise InstallationError("COMMITTED_V2_SELECTION_REQUIRED")
            validate_selection(target)
            if (target["selection_id"] == record["current"]["selection_id"]
                    or production_binding(target) != record["guard"]["production"]
                    or target["task_identity"] != record["guard"]["controller"]["task_identity"]
                    or target["task_name"] != record["current"]["task_name"]
                    or target["locator_path"] != record["current"]["locator_path"]
                    or any(target["roots"][key] != record["current"]["roots"][key]
                           for key in ("data_root", "runtime_root", "config_root"))):
                raise InstallationError("APPLICATION_SELECTION_CONFLICT")
            self._verify(target)
            application_write_mode(target)
            if windows.path_key(target["roots"]["install_root"]) != windows.path_key(
                    self.root / "artifacts" / target["artifact"]["archive_sha256"]):
                raise InstallationError("ARTIFACT_OUTSIDE_PROTECTED_INSTALLATION")
            observed = self.observe_v2(record)
            if observed["status"] != "RUNNING":
                raise InstallationError("EXACT_LIVE_CONTROLLER_REQUIRED")
            record["guard"]["mode"] = "WRITE_BLOCKED"
            record["guard"]["revision"] += 1
            record["pending"] = {"id": uuid.uuid4().hex, "kind": "transfer",
                "before": copy.deepcopy(record["current"]), "target": copy.deepcopy(target),
                "retirement": {"process": observed["process"], "incarnation": observed["incarnation"]},
                "stage": "intent"}
            self.save(record)
            return {"status": "PENDING_TRANSFER", "operation_id": record["pending"]["id"]}

    def observe_v2(self, record, *, launch_readiness=False):
        if launch_readiness:
            self._retained_owner(self._runtime_owner, self._controller_identity)
        return observe_controller_child(self, record, launch_readiness=launch_readiness)

    def recover_control(self, *, expected_operation_id):
        """Control-only recovery cannot borrow another controller's ownership."""
        with self.locked():
            record = self.read()
            pending = record and record["pending"]
            if (not record or record["version"] != VERSION_V2 or not pending
                    or pending["id"] != expected_operation_id):
                raise InstallationError("PENDING_OPERATION_IDENTITY_CONFLICT")
            owner = WriterLock(str(self.root / "runtime-owner"))
            try:
                owner.acquire()
            except WriterAlreadyActiveError as exc:
                raise InstallationError("RUNTIME_OWNER_STILL_ACTIVE") from exc
            try:
                controller = record["guard"]["controller"]
                task = self.scheduler.observe(controller["task_name"])
                if (not task or task["identity"] != controller["task_identity"] or task["enabled"]
                        or task["instances"] or task["state"] in (2, 4)
                        or windows.listener_pids(record["current"]["port"])):
                    raise InstallationError("UNKNOWN_RESIDUE")
                runtime = read_record(self.root / RUNTIME_RECORD_V2)
                legacy = read_record(self.root / RUNTIME_RECORD)
                intent = read_record(self.root / LAUNCH_INTENT)
                if intent is not None and (runtime is None or not launch_matches(intent, runtime, record, self.root)):
                    raise InstallationError("UNKNOWN_RESIDUE")
                if runtime:
                    if (runtime.get("selection_id") != record["current"]["selection_id"]
                            or runtime.get("controller_artifact") != controller["artifact"]
                            or runtime.get("application_artifact") != record["current"]["artifact"]):
                        raise InstallationError("RUNTIME_RECORD_INVALID")
                    for identity in (runtime["controller"], runtime["application"]):
                        validate_process(identity)
                        try:
                            with windows.ProcessHandle(identity["pid"]) as process:
                                if process.identity() != identity or not process.exited():
                                    raise InstallationError("UNKNOWN_RESIDUE")
                        except windows.ProcessNotRunning:
                            pass
                    if legacy and legacy != {"version": VERSION, "selection_id": runtime["selection_id"],
                            "incarnation": runtime["incarnation"], "process": runtime["application"]}:
                        raise InstallationError("RUNTIME_RECORD_INVALID")
                elif legacy:
                    raise InstallationError("LEGACY_RUNTIME_RETIREMENT_REQUIRED")
                if record["guard"]["operation"] is not None:
                    from .candidate_store_maintenance import observe_store, replacement_effect
                    with self.store_exclusive(record):
                        operation = record["guard"]["operation"]
                        actual = observe_store(record["guard"]["production"]["path"])
                        if replacement_effect(operation["before"], operation["expected_after_sha256"], actual) == "UNKNOWN_EFFECT":
                            record["guard"]["mode"] = "RECOVERY_REQUIRED"
                            record["guard"]["revision"] += 1
                            self.save(record)
                            raise InstallationError("REPLACE_EFFECT_UNKNOWN")
                        record["guard"]["operation"] = None
                for name, value in ((RUNTIME_RECORD, legacy), (RUNTIME_RECORD_V2, runtime), (LAUNCH_INTENT, intent)):
                    if value is not None and not windows.remove_matching_json(self.root / name, lambda actual: actual == value):
                        raise InstallationError("RUNTIME_RECORD_CHANGED")
                record["guard"]["mode"] = "WRITE_BLOCKED"
                record["guard"]["revision"] += 1
                self.save(record)
                return {"status": "WRITE_BLOCKED", "operation_id": pending["id"], "activation_authorized": False}
            finally:
                owner.release()

    def _xml(self, selection):
        from .gateway_lifecycle import _task_xml
        roots = _roots(selection)
        return _task_xml(user=windows.current_sid(),
            pythonw=roots.install_root / "pythonw.exe",
            working_directory=roots.install_root,
            arguments=["-I", "-B", "-m", "console_runtime.installation", "run",
                       "--control-root", str(self.root),
                       "--selection-id", selection["selection_id"]]).replace(
                           "<Enabled>true</Enabled>\n    <RestartOnFailure>",
                           "<Enabled>false</Enabled>\n    <RestartOnFailure>")

    def _verify(self, selection):
        roots = _roots(selection)
        with windows.path_guard(roots.install_root):
            manifest = artifacts.verify_directory(roots.install_root,
                manifest_sha256=selection["artifact"]["manifest_sha256"])
            self._verify_protocol(manifest)
        if roots.resource_root != roots.install_root:
            raise InstallationError("UNVERIFIED_RESOURCE_ROOT")

    @staticmethod
    def _verify_protocol(manifest):
        files = {item["path"] for item in manifest["files"]}
        if ("console/console_runtime/installation.py" not in files or
                manifest.get("installation_contract") != {
                    "protocol": VERSION, "storage_layouts": ["legacy", "split_setup"],
                    "locator": "EMH_DISCOVERY_LOCATOR_V1"}):
            raise InstallationError("ARTIFACT_INSTALLATION_PROTOCOL_UNSUPPORTED")

    def _verify_stores(self, selection):
        roots = _roots(selection)
        # No initialization fallback during runtime transfer. Both layouts must
        # already have their authority stores. Only Setup may create fresh state.
        required = [roots.data_root / "canonical-main" / "events.jsonl",
                    roots.config_root / "actor-registry.json",
                    roots.config_root / "project-registry.json",
                    roots.config_root / "actor-project-bindings.json"]
        if not all(path.is_file() for path in required):
            raise InstallationError("SETUP_AUTHORITY_STORES_REQUIRED")

    def verify_setup_target(self, roots):
        with windows.path_guard(self.root):
            record = self.read()
            pending = record and record["pending"]
            selection = (pending["target"] if pending and pending["kind"] == "transfer"
                         else record and record["current"])
            if not selection:
                raise InstallationError("SETUP_APPROVED_INSTALLATION_TARGET_REQUIRED")
            expected = _roots(selection)
            if (selection["layout"] != "split_setup" or expected.install_root != roots.install_root
                    or expected.resource_root != roots.resource_root or expected.data_root != roots.data_root
                    or expected.config_root != roots.config_root or expected.runtime_root != roots.run_root):
                raise InstallationError("SETUP_INSTALLATION_ROUTE_CONFLICT")
            self._verify(selection)

    def observe(self, selection):
        record = self.read()
        if record and record["version"] == VERSION_V2:
            return self.observe_v2(record)
        if selection is None:
            return {"status": "NOT_INSTALLED"}
        validate_selection(selection)
        task = self.scheduler.observe(selection["task_name"])
        if task is None or task["identity"] != selection["task_identity"]:
            return {"status": "OWNERSHIP_CONFLICT", "reason": "TASK_IDENTITY"}
        listeners = windows.listener_pids(selection["port"])
        runtime = read_record(self.root / RUNTIME_RECORD)
        if runtime is not None:
            validate_runtime(runtime)
        if not task["instances"] and task["state"] not in (2, 4) and not listeners:
            if runtime:
                try:
                    with windows.ProcessHandle(runtime["process"]["pid"]) as handle:
                        if not handle.exited() and handle.identity() == runtime["process"]:
                            return {"status": "OWNERSHIP_CONFLICT", "reason": "UNREGISTERED_LIVE_PROCESS"}
                except windows.ProcessNotRunning:
                    pass
            return {"status": "INSTALLED_STOPPED", "task": task}
        if not runtime or runtime.get("selection_id") != selection["selection_id"]:
            return {"status": "OWNERSHIP_CONFLICT", "reason": "INCARNATION_MISSING"}
        try:
            with windows.ProcessHandle(runtime["process"]["pid"]) as handle:
                details = windows.process_details(handle.pid)
                action = task["actions"]
                matched = (
                    handle.identity() == runtime["process"] and not handle.exited()
                    and handle.sid == windows.current_sid()
                    and len(action) == 1 and action[0]["path"] == handle.executable
                    and details["argv"][1:] == action[0]["arguments"]
                    and len(task["instances"]) == 1
                    and task["instances"][0]["engine_pid"] == handle.pid
                    and listeners == [handle.pid])
                if matched:
                    from .mcp_server import read_discovery_locator
                    locator = read_discovery_locator(locator_path=Path(selection["locator_path"]))
                    if (locator.get("gateway") != "http://127.0.0.1:%d/mcp" % selection["port"]
                            or windows.path_key(locator.get("cli_entry", "")) != windows.path_key(
                                Path(selection["roots"]["install_root"]) / "console" / "emh.py")):
                        return {"status": "OWNERSHIP_CONFLICT", "reason": "LOCATOR_OWNER_MISMATCH"}
                    return {"status": "RUNNING", "process": handle.identity(),
                            "incarnation": runtime["incarnation"], "task": task}
        except windows.ProcessNotRunning:
            pass
        return {"status": "OWNERSHIP_CONFLICT", "reason": "TASK_PROCESS_LISTENER_CORRELATION"}

    def status(self):
        if not self.root.exists():
            return {"status": "UNMANAGED_OWNER" if self.scheduler.observe(TASK) else "NOT_INSTALLED", "pending": None}
        with windows.path_guard(self.root):
            record = self.read()
            if record is None:
                return {"status": "UNMANAGED_OWNER" if self.scheduler.observe(TASK) else "NOT_INSTALLED", "pending": None}
            if record["current"]:
                self._verify(record["current"])
            result = self.observe(record["current"])
            result["pending"] = copy.deepcopy(record["pending"])
            return result

    def _transfer_eligibility(self, *, archive, archive_sha256, manifest_sha256, layout,
               data_root, run_root, config_root, release_order, replaces=None,
               port=8790, task_name=TASK, projection_restore=False,
               legacy_maintenance=None, locator_path=None, expected_current=None):
        """Shared observational qualification, never a stored operation or capability.

        Select calls this inside its operation lock, before materialization. The
        optional source fingerprint is only a compare-and-reject condition.
        """
        original = self.read()
        record = original or {"version": VERSION, "owner_sid": windows.current_sid(),
                                     "current": None, "pending": None, "release_floor": 0}
        if record["pending"] is not None:
            raise InstallationError("PENDING_OPERATION_REQUIRES_RESUME")
        current = record["current"]
        same = bool(current and archive_sha256 == current["artifact"]["archive_sha256"])
        if (type(release_order) is not int or release_order < 1
                or not same and release_order <= record["release_floor"]
                or current and replaces != current["artifact"]["archive_sha256"]):
            raise InstallationError("DOWNGRADE_OR_UNAPPROVED_TRANSITION")
        # External approval binds release order AND predecessor to exact
        # artifact bytes. Neither order nor approval is inferred from Git dates.
        if current and any(str(value) != current["roots"][key] for key, value in (
                    ("data_root", data_root), ("runtime_root", run_root), ("config_root", config_root))):
            raise InstallationError("BUSINESS_DATA_MOVE_FORBIDDEN")
        if current and (layout != current["layout"] or task_name != current["task_name"]):
            raise InstallationError("INSTALLATION_IDENTITY_CHANGE_FORBIDDEN")
        locator_path = str(locator_path or standard_discovery_locator_path())
        if current and locator_path != current["locator_path"]:
            raise InstallationError("LOCATOR_LOCATION_CHANGE_FORBIDDEN")
        if current and (port != current['port'] or projection_restore != current['projection_restore']
                        or current['delegation_mode'] != 'CONFIRM_ON_HIGH_IMPACT'):
            raise InstallationError('RUNTIME_CONTRACT_CHANGE_FORBIDDEN')
        if current and legacy_maintenance is not None:
            raise InstallationError('LEGACY_RETIREMENT_FOR_NORMAL_TRANSFER_FORBIDDEN')
        manifest = artifacts.verify_archive(archive, archive_sha256=archive_sha256,
                                            manifest_sha256=manifest_sha256)
        self._verify_protocol(manifest)
        target_root = self.root / 'artifacts' / archive_sha256
        # Placeholder validates the existing shape in memory only. It is neither
        # an allocated selection identity nor a recoverable pending operation.
        target = {"selection_id": '0' * 32,
            "artifact": {"archive_sha256": archive_sha256, "manifest_sha256": manifest_sha256},
            "layout": layout, "roots": {"install_root": str(target_root),
                "resource_root": str(target_root), "data_root": str(data_root),
                "runtime_root": str(run_root), "config_root": str(config_root)},
            "task_name": task_name, "task_identity": "0" * 64, "port": port,
            "delegation_mode": "CONFIRM_ON_HIGH_IMPACT", "locator_path": locator_path,
            "projection_restore": projection_restore, "release_order": release_order}
        validate_selection(target)
        self.scheduler.assert_folder_boundary()
        if current:
            self._verify(current)
            self._verify_stores(current)
        legacy = None
        if not current and self.scheduler.observe(task_name) is not None:
            if layout != "legacy" or not legacy_maintenance:
                raise InstallationError("LEGACY_MAINTENANCE_AUTHORIZATION_REQUIRED")
            legacy = self.recognize_legacy(task_name=task_name, data_root=data_root, port=port)
            if legacy_maintenance.get("observed_owner") != legacy or not legacy_maintenance.get("authorization_ref"):
                raise InstallationError("LEGACY_MAINTENANCE_AUTHORIZATION_MISMATCH")
        before_observed = self.observe(current)
        if before_observed['status'] not in ('NOT_INSTALLED', 'RUNNING', 'INSTALLED_STOPPED'):
            raise InstallationError('OWNERSHIP_CONFLICT')
        if not current and not legacy and windows.listener_pids(port):
            raise InstallationError('LISTENER_OWNERSHIP_CONFLICT')
        binding = artifacts.digest_bytes(json.dumps(
            {'record': record, 'observation': before_observed}, sort_keys=True,
            separators=(',', ':')).encode())
        if expected_current is not None and expected_current != binding:
            raise InstallationError('PROPOSED_SOURCE_CHANGED')
        if self.read() != original or self.observe(current) != before_observed:
            raise InstallationError('TRANSFER_OBSERVATION_CHANGED')
        if same and (manifest_sha256 != current['artifact']['manifest_sha256']):
            raise InstallationError('CURRENT_ARTIFACT_ANCHOR_CONFLICT')
        return record, target, before_observed, legacy, manifest, binding, same

    def plan_transfer(self, **proposal):
        """Explicit proposed-target read path; recovery plan remains separate."""
        try:
            guard_root = self.root
            while not guard_root.exists():
                guard_root = guard_root.parent
            with windows.path_guard(guard_root):
                if windows.writer_lock_active(self.root / 'writer.lock'):
                    raise InstallationError('INSTALLATION_OPERATION_ACTIVE')
                if proposal.get('legacy_maintenance') is not None:
                    raise InstallationError('LEGACY_RETIREMENT_NOT_A_PROPOSED_TRANSFER')
                record, target, observed, _legacy, manifest, binding, same = self._transfer_eligibility(**proposal)
                return {'status': 'NO_CHANGE' if same else 'PROPOSED_TRANSFER_PLAN',
                    'transfer_class': 'NORMAL_ARTIFACT_TO_ARTIFACT' if record['current'] else 'INITIAL_INSTALLATION',
                    'source': copy.deepcopy(record['current']),
                    'proposed_target': {key: value for key, value in target.items()
                                        if key not in ('selection_id', 'task_identity')},
                    'target_source': manifest.get('source'), 'expected_current': binding,
                    'operation_id': None, 'target_selection_id': None,
                    'checked_now': ['SOURCE_IDENTITY_AND_PERSISTENT_ROUTES', 'EXTERNAL_ARCHIVE_AND_MANIFEST_DIGESTS',
                        'ARCHIVE_MEMBER_CLOSURE', 'INSTALLATION_PROTOCOL_COMPATIBLE', 'RELEASE_AND_PREDECESSOR',
                        'SCHEDULER_FOLDER_BOUNDARY'],
                    'source_state': observed['status'],
                    'execution_preconditions': ['OWNER_AUTHORIZATION', 'CLIENT_QUIESCENCE_AND_ENTRY_PAUSE',
                        'DRAIN_IN_FLIGHT_REQUESTS', 'OPERATION_LOCK_AND_FRESH_ELIGIBILITY'],
                    'planned_changes': [] if same else ['MATERIALIZE_PROTECTED_TARGET', 'PERSIST_NEW_TRANSFER_INTENT',
                        *(['GRACEFUL_STOP_SOURCE'] if record['current'] else []),
                        'REGISTER_TARGET_TASK', 'RECONCILE_SECURITY_IF_EXISTING_PROTOCOL_PERMITS',
                        'PERSIST_SELECTED', 'ENABLE_AND_START_TARGET', 'COMMIT_AFTER_READINESS'],
                    'later_verification_gates': [] if same else ['MATERIALIZED_CLOSURE_AND_ACL',
                        'SOURCE_EXIT_AND_RUNTIME_OWNER_RELEASE', 'EXACT_TARGET_TASK_SECURITY',
                        'TARGET_INCARNATION_PROCESS_LISTENER_LOCATOR', 'GATEWAY_READINESS',
                        'BUSINESS_FACT_READBACK'],
                    'prohibited_changes': ['MOVE_PERSISTENT_ROOTS', 'CHANGE_CREDENTIAL', 'CHANGE_BUSINESS_AUTHORITY',
                        'LEGACY_MAINTENANCE_RETIREMENT', 'FORCE_TERMINATE_SOURCE'],
                    'plan_is_authorization': False, 'installation_mutation': False}
        except (InstallationError, windows.WindowsInstallationError, artifacts.ArtifactVerificationError) as exc:
            return {'status': 'BLOCKED', 'reason_code': exc.code, 'plan_is_authorization': False,
                    'planned_changes': [], 'installation_mutation': False}
        except (OSError, ValueError, KeyError, TypeError):
            return {'status': 'BLOCKED', 'reason_code': 'PROPOSED_TARGET_OR_OBSERVATION_UNKNOWN',
                    'planned_changes': [], 'plan_is_authorization': False, 'installation_mutation': False}

    def select(self, **proposal):
        with self.locked(create=True):
            existing = self.read()
            if existing and existing["version"] == VERSION_V2:
                raise InstallationError("V2_APPLICATION_SELECTION_REQUIRED")
            record, target, before_observed, legacy, _manifest, _binding, same = self._transfer_eligibility(**proposal)
            if same:
                return {'status': 'NO_CHANGE', 'operation_id': None}
            current = record['current']
            before_record = self.read()
            parent = self.root / "artifacts"
            if not parent.exists():
                windows.protect_new_directory(parent)
            target_root = artifacts.materialize(proposal['archive'],
                archive_sha256=target['artifact']['archive_sha256'], manifest_sha256=target['artifact']['manifest_sha256'],
                destination_parent=parent)
            if str(target_root) != target['roots']['install_root']:
                raise InstallationError('MATERIALIZATION_TARGET_CHANGED')
            target['selection_id'] = uuid.uuid4().hex
            validate_selection(target)
            target["task_identity"] = self.scheduler.plan(self._xml(target))["identity"]
            self._verify(target)
            if (self.read() != before_record
                    or self.observe(current) != before_observed):
                raise InstallationError('TRANSFER_OBSERVATION_CHANGED_AFTER_MATERIALIZATION')
            record["pending"] = {"id": uuid.uuid4().hex, "kind": "transfer",
                "before": current, "target": target, "stage": "intent",
                "retirement": {key: before_observed[key] for key in ("process", "incarnation")
                               if key in before_observed}}
            if legacy:
                record["pending"]["retirement"] = {"legacy": legacy,
                    "authorization_ref": proposal['legacy_maintenance']["authorization_ref"]}
            self.save(record)
            return {"status": "PENDING_TRANSFER", "operation_id": record["pending"]["id"]}

    def recognize_legacy(self, *, task_name, data_root, port):
        """Read-only recognition of the ONE supported historical launch shape."""
        task = self.scheduler.observe(task_name)
        root = Path(data_root)
        if (not task or task["principal"] != windows.current_sid()
                or task["logon_type"] != 3 or task["run_level"] != 0
                or task["settings"]["MultipleInstances"] != 2
                or len(task["actions"]) != 1 or len(task["instances"]) != 1):
            raise InstallationError("LEGACY_OWNER_NOT_RECOGNIZED")
        action = task["actions"][0]
        arguments = action["arguments"]
        expected = ["-m", "console_runtime.mcp_server", "--runtime-site-packages",
                    str(root / ".venv" / "Lib" / "site-packages"),
                    "--host", "127.0.0.1", "--port", str(port),
                    "--delegation-mode", "CONFIRM_ON_HIGH_IMPACT", "--projection-restore"]
        if (arguments != expected or action["cwd"] != windows.path_key(root / "console")
                or Path(action["path"]).name not in ("python.exe", "pythonw.exe")):
            raise InstallationError("LEGACY_LAUNCH_SHAPE_UNKNOWN")
        pid = task["instances"][0]["engine_pid"]
        with windows.ProcessHandle(pid) as process:
            details = windows.process_details(pid)
            if (process.executable != windows.path_key(Path(action["path"]).resolve())
                    or details["argv"][1:] != expected
                    or process.sid != windows.current_sid() or process.exited()
                    or windows.listener_pids(port) != [pid]):
                raise InstallationError("LEGACY_OWNER_CORRELATION_FAILED")
            return {"task_name": task_name, "task_identity": task["identity"],
                    "process": process.identity(), "instance_guid": task["instances"][0]["guid"],
                    "port": port, "data_root": str(root),
                    "executable_sha256": artifacts.digest_file(process.executable)}

    def _retire_legacy(self, legacy, timeout):
        task = self.scheduler.observe(legacy["task_name"])
        if not task or task["identity"] != legacy["task_identity"]:
            raise InstallationError("LEGACY_TASK_OWNERSHIP_CONFLICT")
        self.scheduler.enable(legacy["task_name"], legacy["task_identity"], False)
        try:
            process = windows.ProcessHandle(legacy["process"]["pid"], allow_maintenance=True)
        except windows.ProcessNotRunning:
            process = None
        if process is not None:
            with process:
                if process.identity() != legacy["process"]:
                    # PID reuse does not authorize terminating the new process.
                    raise InstallationError("LEGACY_PROCESS_INCARNATION_CONFLICT")
                if not process.exited():
                    instances = self.scheduler.observe(legacy["task_name"])["instances"]
                    if (len(instances) != 1 or instances[0]["guid"] != legacy["instance_guid"]
                            or instances[0]["engine_pid"] != process.pid):
                        raise InstallationError("LEGACY_RUNNING_INSTANCE_CONFLICT")
                    process.retire_maintenance(legacy["process"])
                if not process.exited(int(timeout * 1000)):
                    raise InstallationError("LEGACY_MAINTENANCE_RETIREMENT_TIMEOUT")
        if not _wait(lambda: not self.scheduler.observe(legacy["task_name"])["instances"]
                     and self.scheduler.observe(legacy["task_name"])["state"] not in (2, 4)
                     and not windows.listener_pids(legacy["port"]), timeout):
            raise InstallationError("LEGACY_RETIREMENT_NOT_CONFIRMED")

    def request(self, kind):
        if kind not in ("start", "stop", "uninstall"):
            raise InstallationError("ACTION_INVALID")
        with self.locked():
            record = self.read()
            if not record or not record["current"]:
                raise InstallationError("NOT_INSTALLED")
            if record["pending"]:
                raise InstallationError("PENDING_OPERATION_REQUIRES_RESUME")
            observed = self.observe(record["current"])
            if observed["status"] not in ("RUNNING", "INSTALLED_STOPPED"):
                raise InstallationError("OWNERSHIP_CONFLICT")
            record["pending"] = {"id": uuid.uuid4().hex, "kind": kind,
                "before": record["current"], "target": record["current"], "stage": "intent",
                "retirement": {key: observed[key] for key in ("process", "incarnation") if key in observed}}
            if record["version"] == VERSION_V2:
                record["guard"]["mode"] = "WRITE_BLOCKED"
                record["guard"]["revision"] += 1
            self.save(record)
        return self.resume(expected_operation_id=record["pending"]["id"])

    def abort(self):
        with self.locked():
            record = self.read()
            if record and record["version"] == VERSION_V2:
                raise InstallationError("V2_CONTROL_RECOVERY_REQUIRED")
            pending = record and record["pending"]
            if not pending:
                return {"status": "NO_PENDING_OPERATION"}
            if pending["kind"] != "transfer" or pending["stage"] != "intent":
                raise InstallationError("ABORT_BOUNDARY_PASSED_FORWARD_REPAIR_REQUIRED")
            actual = self.scheduler.observe(pending["target"]["task_name"])
            before = pending["before"] or pending["retirement"].get("legacy")
            if (before is None and actual is not None or before is not None and
                    (actual is None or not actual["enabled"]
                     or actual["identity"] != before["task_identity"])):
                raise InstallationError("ABORT_BOUNDARY_PASSED_FORWARD_REPAIR_REQUIRED")
            record["pending"] = None
            self.save(record)
            return {"status": "ABORTED_BEFORE_RETIREMENT", "software_rollback": False}

    def _retire(self, pending, timeout):
        before = pending["before"]
        if before is None:
            if pending["retirement"].get("legacy"):
                self._retire_legacy(pending["retirement"]["legacy"], timeout)
            return
        task = self.scheduler.observe(before["task_name"])
        if not task or task["identity"] != before["task_identity"]:
            raise InstallationError("OWNERSHIP_CONFLICT")
        self.scheduler.enable(before["task_name"], before["task_identity"], False)
        observed = self.observe(before)
        if observed["status"] == "INSTALLED_STOPPED":
            return
        retirement = pending["retirement"]
        if (observed["status"] != "RUNNING" or observed.get("process") != retirement.get("process")
                or observed.get("incarnation") != retirement.get("incarnation")):
            raise InstallationError("RETIREMENT_INCARNATION_CONFLICT")
        roots = _roots(before)
        with windows.ProcessHandle(observed["process"]["pid"]) as handle:
            if handle.identity() != observed["process"]:
                raise InstallationError("RETIREMENT_INCARNATION_CONFLICT")
            atomic_record(roots.runtime_root / "gateway-stop.request", {
                "version": VERSION, "operation_id": pending["id"],
                "selection_id": before["selection_id"], "incarnation": observed["incarnation"],
                "process": observed["process"], "request": "GRACEFUL_STOP"})
            if not handle.exited(int(timeout * 1000)):
                raise InstallationError("GRACEFUL_STOP_TIMEOUT_NO_FORCE_FALLBACK")
        if not _wait(lambda: self.observe(before)["status"] == "INSTALLED_STOPPED", timeout):
            raise InstallationError("RETIREMENT_NOT_CONFIRMED")

    def _assert_no_runtime_owner(self):
        # Pending intent already fences future logon entries. Acquiring the same
        # OS lock proves no earlier entry is between its check and publication.
        # Release before starting the target; never wait for a child while holding
        # its lifetime lock, and never use lock metadata as runtime truth.
        lock = WriterLock(str(self.root / "runtime-owner"))
        try:
            lock.acquire()
        except WriterAlreadyActiveError as exc:
            raise InstallationError("RUNTIME_OWNER_STILL_ACTIVE") from exc
        finally:
            lock.release()

    def _recovery_observation(self, record, *, expected_operation_id=None):
        """Read-only inputs for BOTH paths; no lock acquisition or lazy stores."""
        pending = record and record['pending']
        if expected_operation_id is not None and (not pending or pending['id'] != expected_operation_id):
            raise InstallationError('PENDING_OPERATION_IDENTITY_CONFLICT')
        if not pending:
            return {}
        target = pending['target']
        self._verify(target)
        if pending['kind'] in ('start', 'transfer'):
            self._verify_stores(target)
        self.scheduler.assert_folder_boundary()
        task = self.scheduler.observe(target['task_name'])
        xml = self._xml(target)
        planned = self.scheduler.plan(xml)['identity']
        old = pending['retirement'].get('process') or pending['retirement'].get('legacy', {}).get('process')
        old_process = 'ABSENT'
        if old:
            try:
                with windows.ProcessHandle(old['pid']) as handle:
                    if not handle.exited():
                        old_process = 'EXACT_LIVE' if handle.identity() == old else 'OTHER_INCARNATION'
            except windows.ProcessNotRunning:
                pass
        security_approved = False
        if task and task['identity'] != target['task_identity'] and task.get('definition_identity') == target['task_identity']:
            self.scheduler.inspect_security_recovery(target['task_name'], xml, target['task_identity'],
                allow_inherited_registration=bool(pending['kind'] == 'transfer' and
                    (pending['before'] or pending['retirement'].get('legacy'))))
            security_approved = True
        runtime_status = 'INSTALLED_STOPPED'
        runtime_observation = {}
        if task and task['identity'] == target['task_identity']:
            runtime_observation = self.observe(target)
            runtime_status = runtime_observation['status']
        elif task and (task['instances'] or task['state'] in (2, 4)):
            if pending['before'] and task['identity'] == pending['before']['task_identity']:
                runtime_observation = self.observe(pending['before'])
                runtime_status = runtime_observation['status']
            elif pending['retirement'].get('legacy'):
                legacy = pending['retirement']['legacy']
                observed = self.recognize_legacy(task_name=target['task_name'],
                    data_root=legacy['data_root'], port=legacy['port'])
                if observed == legacy:
                    runtime_status = 'RUNNING'
                else:
                    runtime_status = 'OWNERSHIP_CONFLICT'
        listeners = windows.listener_pids(target['port'])
        owner_active = windows.writer_lock_active(self.root / 'runtime-owner' / 'writer.lock')
        if self.read() != record or self.scheduler.observe(target['task_name']) != task:
            raise InstallationError('RECOVERY_OBSERVATION_CHANGED')
        return {'task': task, 'planned_identity': planned, 'old_process': old_process,
            'listeners': listeners, 'runtime_owner_active': owner_active,
            'runtime_status': runtime_status, 'security_recovery_approved': security_approved,
            'retirement_correlated': (not pending['before'] or all(
                runtime_observation.get(key) == pending['retirement'].get(key)
                for key in ('process', 'incarnation')))}

    def _decide_recovery(self, record, *, expected_operation_id=None):
        return recovery_decision(record, self._recovery_observation(record,
            expected_operation_id=expected_operation_id))

    def plan(self, *, expected_operation_id=None):
        """A non-authorizing snapshot. Does not acquire WriterLock or initialize."""
        record = None
        try:
            with windows.path_guard(self.root):
                if windows.writer_lock_active(self.root / 'writer.lock'):
                    raise InstallationError('INSTALLATION_OPERATION_ACTIVE')
                record = self.read()
                return self._decide_recovery(record, expected_operation_id=expected_operation_id)
        except (InstallationError, windows.WindowsInstallationError, artifacts.ArtifactVerificationError) as exc:
            return recovery_decision(record, {'error': exc.code})
        except Exception:
            return recovery_decision(record, {'error': 'RECOVERY_OBSERVATION_UNKNOWN'})

    def resume(self, *, timeout=30, expected_operation_id=None):
        initial = self.read()
        if initial and initial["version"] == VERSION_V2:
            return self._resume_v2(timeout=timeout, expected_operation_id=expected_operation_id)
        with self.locked():
            record = self.read()
            if expected_operation_id is not None and (
                    not record or not record["pending"] or record["pending"]["id"] != expected_operation_id):
                raise InstallationError("PENDING_OPERATION_IDENTITY_CONFLICT")
            if not record or not record["pending"]:
                return self.status()
            decision = self._decide_recovery(record, expected_operation_id=expected_operation_id)
            if decision['status'] == 'BLOCKED':
                raise InstallationError(decision['reason_code'])
            steps = decision['steps']
            pending = record["pending"]
            target = pending["target"]
            if pending["kind"] in ("start", "transfer"):
                self._verify_stores(target)
            if pending["kind"] != "start" and pending["stage"] == "intent":
                # The intent precedes every OS mutation. If task registration
                # completed but the selection write did not, recover from exact
                # target identity, never by assuming the old task still exists.
                actual = self.scheduler.observe(target["task_name"])
                if 'RETIRE_PREDECESSOR' in steps:
                    self._retire(pending, timeout)
                self._assert_no_runtime_owner()
                if pending["kind"] == "uninstall":
                    before = pending["before"]
                    self.scheduler.delete(before["task_name"], before["task_identity"])
                    self._cleanup_locator(before)
                    record.update(current=None, pending=None)
                    self.save(record)
                    return {"status": "UNINSTALLED", "data_preserved": True}
                if pending["kind"] == "stop":
                    record["pending"] = None
                    self.save(record)
                    return self.observe(record["current"])
                self._verify(target)
                if 'REGISTER_TARGET_DEFINITION' in steps:
                    self.scheduler.register(target["task_name"], self._xml(target),
                        expected_identity=((pending["before"] or {}).get("task_identity")
                            or pending["retirement"].get("legacy", {}).get("task_identity")))
                self._reconcile_pending_security(record)
                pending["stage"] = "selected"
                record["current"] = target
                self.save(record)
            self._verify(target)
            if pending["kind"] == "transfer":
                self._reconcile_pending_security(record)
            decision = self._decide_recovery(record, expected_operation_id=expected_operation_id)
            if decision['status'] == 'BLOCKED':
                raise InstallationError(decision['reason_code'])
            steps = decision['steps']
            actual = self.scheduler.observe(target["task_name"])
            if actual is None or actual["identity"] != target["task_identity"]:
                raise InstallationError("OWNERSHIP_CONFLICT")
            if 'ENABLE_TARGET' in steps:
                self.scheduler.enable(target["task_name"], target["task_identity"], True)
            if 'START_TARGET' in steps:
                if windows.listener_pids(target["port"]):
                    raise InstallationError("LISTENER_OWNERSHIP_CONFLICT")
                self.scheduler.start(target["task_name"], target["task_identity"])
            if not _wait(lambda: self.observe(target)["status"] == "RUNNING", timeout):
                raise InstallationError("TARGET_NOT_VERIFIED_MAINTENANCE_FORWARD_REPAIR")
            record["release_floor"] = max(record["release_floor"], target["release_order"])
            record["pending"] = None
            self.save(record)
            return self.observe(target)

    def _resume_v2(self, *, timeout, expected_operation_id):
        with self.locked():
            record = self.read()
            pending = record["pending"]
            if expected_operation_id is not None and (not pending or pending["id"] != expected_operation_id):
                raise InstallationError("PENDING_OPERATION_IDENTITY_CONFLICT")
            if not pending:
                return self.observe_v2(record)
            controller = record["guard"]["controller"]
            task = self.scheduler.observe(controller["task_name"])
            if not task or task["identity"] != controller["task_identity"]:
                raise InstallationError("TASK_OWNERSHIP_CONFLICT")
            active = bool(task["instances"] or task["state"] in (2, 4))
            if not active:
                self._assert_no_runtime_owner()
                if (read_record(self.root / LAUNCH_INTENT) is not None
                        or read_record(self.root / RUNTIME_RECORD_V2) is not None
                        or read_record(self.root / RUNTIME_RECORD) is not None
                        or windows.listener_pids(record["current"]["port"])):
                    raise InstallationError("UNKNOWN_RESIDUE")
                if pending["kind"] == "start":
                    self.scheduler.enable(controller["task_name"], task["identity"], True)
                    self.scheduler.start(controller["task_name"], task["identity"])
                elif pending["kind"] == "transfer":
                    raise InstallationError("EXACT_LIVE_CONTROLLER_REQUIRED")
            if pending["kind"] in ("stop", "uninstall"):
                self.suppress_task(controller["task_name"])
        # Never hold the operation lock while the retained controller needs it.
        if pending["kind"] in ("start", "transfer"):
            if not _wait(lambda: self.read()["pending"] is None
                         and self.observe_v2(self.read())["status"] == "RUNNING", timeout):
                raise InstallationError("CHILD_READINESS_NOT_PROVEN")
            return self.status()
        def stopped():
            current_task = self.scheduler.observe(controller["task_name"])
            return bool(current_task and current_task["identity"] == controller["task_identity"]
                and not current_task["instances"] and current_task["state"] not in (2, 4)
                and not windows.listener_pids(record["current"]["port"])
                and read_record(self.root / LAUNCH_INTENT) is None
                and read_record(self.root / RUNTIME_RECORD_V2) is None
                and read_record(self.root / RUNTIME_RECORD) is None)
        if not _wait(stopped, timeout):
            raise InstallationError("GRACEFUL_STOP_TIMEOUT_NO_FORCE_FALLBACK")
        with self.locked():
            fresh = self.read()
            if fresh["pending"] != pending or not stopped():
                raise InstallationError("RETIREMENT_NOT_CONFIRMED")
            self._assert_no_runtime_owner()
            if pending["kind"] == "uninstall":
                # V2 control/guard must survive; removing its authority is a separate operation.
                raise InstallationError("V2_CONTROL_UNINSTALL_NOT_AUTHORIZED")
            fresh["pending"] = None
            self.save(fresh)
            return {"status": "INSTALLED_STOPPED"}

    def _reconcile_pending_security(self, record):
        """Caller holds the same installation lock as select/request/abort.

        V1 stays byte/schema compatible: no new operation, target rewrite, or
        inferred progress flag. Exact live security identifies a completed write
        after a crash. Unknown outcomes retain pending and forbid activation.
        """
        pending = record["pending"]
        target = pending["target"]
        decision = self._decide_recovery(record, expected_operation_id=pending['id'])
        if decision['status'] == 'BLOCKED':
            raise InstallationError(decision['reason_code'])
        if 'APPLY_PLANNED_SECURITY_DESCRIPTOR' not in decision['steps']:
            return
        self._assert_no_runtime_owner()
        self.scheduler.reconcile_security(target["task_name"], self._xml(target), target["task_identity"],
            allow_inherited_registration=bool(pending["before"] or pending["retirement"].get("legacy")))

    def _cleanup_locator(self, selection):
        from .gateway_lifecycle import _remove_matching_locator
        _remove_matching_locator({"endpoint": "http://127.0.0.1:%d/mcp" % selection["port"],
                                  "roots": selection["roots"]}, locator_path=Path(selection["locator_path"]))


def _wait(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.2)
    return predicate()


def matching_stop_request(path, runtime):
    try:
        request = read_record(path)
        record = read_record(Path(runtime["control_root"]) / RECORD)
        pending = record and record.get("pending")
        return bool(request and pending and request.get("version") == VERSION
            and request.get("request") == "GRACEFUL_STOP"
            and request.get("operation_id") == pending.get("id")
            and pending.get("kind") in ("transfer", "stop", "uninstall")
            and all(request.get(key) == runtime[key]
                    for key in ("selection_id", "incarnation", "process")))
    except (OSError, InstallationError, KeyError, TypeError):
        return False


def child_environment(selection, control_root, base=None):
    environment = dict(os.environ if base is None else base)
    environment.update(_roots(selection).release_environment())
    environment["EMH_CONTROL_ROOT"] = str(control_root)
    return environment


# A fixed application adapter. No module/function/expression is selected by input.
# It is executed by the selected private interpreter and imports only its artifact.
CHILD_ENTRY = r'''
import json, os, sys
from pathlib import Path
from console_runtime import mcp_server, installation, candidate_store
from console_runtime.paths import ResolvedEmhRoots
p = json.loads(sys.argv[1])
root = Path(p["roots"]["install_root"])
for module in (mcp_server, installation, candidate_store):
    if not Path(module.__file__).resolve().is_relative_to(root.resolve()):
        raise RuntimeError("APPLICATION_MODULE_ORIGIN_MISMATCH")
runtime = installation.read_record(Path(p["control_root"]) / "incarnation.json")
if not runtime or runtime["selection_id"] != p["selection_id"] or runtime["incarnation"] != p["incarnation"]:
    raise RuntimeError("STOP_IDENTITY_UNAVAILABLE")
with installation.windows.ProcessHandle(os.getpid()) as handle:
    if runtime["process"] != handle.identity():
        raise RuntimeError("STOP_IDENTITY_UNAVAILABLE")
identity = dict(runtime, control_root=p["control_root"])
routes = None
if p["layout"] == "split_setup":
    r = p["roots"]
    routes = ResolvedEmhRoots.resolve(state_root=Path(r["runtime_root"]).parent,
        install_root=r["install_root"], resource_root=r["resource_root"],
        data_root=r["data_root"], config_root=r["config_root"], run_root=r["runtime_root"])
mcp_server.main(p["arguments"], root_routes=routes, stop_identity=identity,
                locator_path=Path(p["locator_path"]))
'''


def child_launch_spec(selection, control_root, incarnation):
    validate_selection(selection)
    if not _identifier(incarnation):
        raise InstallationError("STOP_IDENTITY_UNAVAILABLE")
    roots = _roots(selection)
    arguments = ["--host", "127.0.0.1", "--port", str(selection["port"]),
                 "--stop-file", str(roots.runtime_root / "gateway-stop.request"),
                 "--delegation-mode", selection["delegation_mode"]]
    if selection["projection_restore"]:
        arguments.append("--projection-restore")
    if selection["layout"] == "legacy":
        arguments += ["--canonical-root", str(roots.data_root / "canonical-main"),
                      "--run-dir", str(roots.runtime_root),
                      "--readmodel-dir", str(roots.data_root / "readmodel" / "generated-v0.1")]
    payload = {"selection_id": selection["selection_id"], "incarnation": incarnation,
        "control_root": str(control_root), "roots": selection["roots"],
        "layout": selection["layout"], "arguments": arguments, "locator_path": selection["locator_path"]}
    return [str(roots.install_root / "pythonw.exe"), "-I", "-B", "-c", CHILD_ENTRY,
            json.dumps(payload, sort_keys=True, separators=(",", ":"))]


def controller_launch_spec(selection, control_root):
    return [str(_roots(selection).install_root / "pythonw.exe"), "-I", "-B", "-m",
            "console_runtime.installation", "run", "--control-root", str(control_root),
            "--selection-id", selection["selection_id"]]


def _argv_matches(actual, expected):
    return bool(actual and expected and windows.path_key(actual[0]) == windows.path_key(expected[0])
                and actual[1:] == expected[1:])


def launch_matches(intent, runtime, record, root):
    required = {"operation_id", "selection_id", "application_artifact", "launch_incarnation",
                "expected_child_spec", "controller_identity", "control_revision", "status"}
    return bool(isinstance(intent, dict) and set(intent) == required
        and _identifier(intent["operation_id"])
        and intent["status"] in ("LAUNCH_PENDING", "LAUNCH_COMPLETE")
        and intent["selection_id"] == runtime.get("selection_id") == record["current"]["selection_id"]
        and intent["application_artifact"] == runtime.get("application_artifact") == record["current"]["artifact"]
        and intent["launch_incarnation"] == runtime.get("incarnation")
        and intent["controller_identity"] == runtime.get("controller")
        and intent["control_revision"] == runtime.get("launch_control_revision")
        and (intent["status"] == "LAUNCH_COMPLETE" or
             record["pending"] is not None and record["pending"]["id"] == intent["operation_id"])
        and intent["expected_child_spec"] == child_launch_spec(record["current"], root, runtime["incarnation"]))


def launch_checkpoint(stage):
    """Deterministic crash boundary; production execution has no callback."""


def observe_controller_child(manager, record, *, launch_readiness=False):
    validate_guard(record)
    controller = record["guard"]["controller"]
    application = record["current"]
    task = manager.scheduler.observe(controller["task_name"])
    blocked = {"status": "OWNERSHIP_CONFLICT", "reason": "UNKNOWN_RESIDUE"}
    if not task or task["identity"] != controller["task_identity"]:
        return {"status": "OWNERSHIP_CONFLICT", "reason": "TASK_IDENTITY"}
    listeners = windows.listener_pids(application["port"])
    runtime = read_record(manager.root / RUNTIME_RECORD_V2)
    intent = read_record(manager.root / LAUNCH_INTENT)
    if intent is not None:
        if runtime is None or not launch_matches(intent, runtime, record, manager.root):
            return blocked
        if intent["status"] != "LAUNCH_COMPLETE" and not launch_readiness:
            return blocked
    elif runtime is not None:
        return blocked
    if runtime is None:
        if task["instances"] or task["state"] in (2, 4) or listeners:
            return blocked
        return {"status": "INSTALLED_STOPPED", "task": task}
    required = {"version", "controller", "application", "incarnation", "control_root",
                "selection_id", "launch_control_revision", "controller_artifact", "application_artifact"}
    if (set(runtime) != required or runtime["version"] != VERSION_V2
            or runtime["selection_id"] != application["selection_id"]
            or runtime["control_root"] != str(manager.root)
            or runtime["controller_artifact"] != controller["artifact"]
            or runtime["application_artifact"] != application["artifact"]
            or not _identifier(runtime["incarnation"])):
        return blocked
    validate_process(runtime["controller"])
    validate_process(runtime["application"])
    try:
        with windows.ProcessHandle(runtime["controller"]["pid"]) as owner:
            if owner.exited() or owner.identity() != runtime["controller"]:
                return blocked
            controller_spec = controller_launch_spec(controller, manager.root)
            actions = task["actions"]
            if (len(task["instances"]) != 1
                    or task["instances"][0]["engine_pid"] != owner.pid
                    or len(actions) != 1 or windows.path_key(actions[0]["path"]) != windows.path_key(controller_spec[0])
                    or actions[0]["arguments"] != controller_spec[1:]
                    or windows.path_key(owner.identity()["executable"]) != windows.path_key(controller_spec[0])
                    or owner.identity()["owner_sid"] != windows.current_sid()
                    or not _argv_matches(windows.process_details(owner.pid)["argv"], controller_spec)):
                return blocked
            try:
                with windows.ProcessHandle(runtime["application"]["pid"]) as child:
                    if child.exited():
                        return blocked if listeners else {"status": "INSTALLED_STOPPED", "task": task}
                    details = windows.process_details(child.pid)
                    child_spec = child_launch_spec(application, manager.root, runtime["incarnation"])
                    if (child.identity() != runtime["application"] or child.sid != owner.sid
                            or windows.path_key(child.identity()["executable"]) != windows.path_key(child_spec[0])
                            or details["parent_pid"] != owner.pid
                            or not _argv_matches(details["argv"], child_spec)
                            or listeners != [child.pid]):
                        return blocked
                    legacy = read_record(manager.root / RUNTIME_RECORD)
                    expected = {"version": VERSION, "selection_id": runtime["selection_id"],
                                "incarnation": runtime["incarnation"], "process": child.identity()}
                    if legacy != expected:
                        return blocked
                    return {"status": "RUNNING", "controller": owner.identity(),
                            "process": child.identity(), "incarnation": runtime["incarnation"], "task": task}
            except windows.ProcessNotRunning:
                return blocked if listeners else {"status": "INSTALLED_STOPPED", "task": task}
    except windows.ProcessNotRunning:
        # Parent PID after controller death never establishes a new owner.
        return blocked


def application_write_mode(selection):
    manifest = artifacts.verify_directory(_roots(selection).install_root,
        manifest_sha256=selection["artifact"]["manifest_sha256"])
    paths = {row["path"] for row in manifest["files"]}
    if "console/console_runtime/candidate_store_maintenance.py" in paths:
        return "V2_WRITABLE"
    if selection["layout"] != "legacy":
        raise InstallationError("LEGACY_SPLIT_LOCK_NOT_COMPATIBLE")
    return "LEGACY_ACTIVE"


def run_controller(manager, record):
    """Retain one controller and at most one child; switches require exact intent."""
    controller = record["guard"]["controller"]
    manager._retained_owner(manager._runtime_owner, manager._controller_identity)
    if windows.path_key(sys.executable) != windows.path_key(_roots(controller).install_root / "pythonw.exe"):
        raise InstallationError("PRIVATE_RUNTIME_EXECUTABLE_MISMATCH")
    manager._verify(controller)
    task = manager.scheduler.observe(controller["task_name"])
    spec = controller_launch_spec(controller, manager.root)
    if (not task or task["identity"] != controller["task_identity"]
            or len(task["instances"]) != 1 or task["instances"][0]["engine_pid"] != os.getpid()
            or len(task["actions"]) != 1 or windows.path_key(task["actions"][0]["path"]) != windows.path_key(spec[0])
            or task["actions"][0]["arguments"] != spec[1:]):
        raise InstallationError("RUNTIME_NOT_OWNED_BY_SELECTED_TASK")
    if (read_record(manager.root / LAUNCH_INTENT) is not None
            or read_record(manager.root / RUNTIME_RECORD_V2) is not None):
        raise InstallationError("UNKNOWN_RESIDUE")
    if read_record(manager.root / RUNTIME_RECORD) is not None:
        raise InstallationError("LEGACY_RUNTIME_RETIREMENT_REQUIRED")
    child, job = None, None
    try:
        while True:
            record = manager.read()
            application = record["current"]
            manager._verify(application)
            manager._verify_stores(application)
            if windows.listener_pids(application["port"]):
                raise InstallationError("UNKNOWN_RESIDUE")
            mode = application_write_mode(application)
            pending = record["pending"]
            if (record["guard"]["mode"] == "RECOVERY_REQUIRED"
                    or pending and pending["kind"] not in ("start", "transfer")):
                raise InstallationError("RUNTIME_NOT_SELECTED_OR_FENCED")
            if record["guard"]["mode"] == "WRITE_BLOCKED":
                if not pending:
                    raise InstallationError("EXPLICIT_START_OPERATION_REQUIRED")
                # Suppress the fixed legacy restart surfaces, capture identities once.
                for name in ("EMH-Console-Autostart", "EMH-Console-Watchdog"):
                    observation = manager.suppress_task(name)
                    if observation.get("instances") or observation.get("state") in (2, 4):
                        raise InstallationError("LEGACY_WRITER_RETIREMENT_REQUIRED")
                with manager.locked():
                    fresh = manager.read()
                    if fresh != record:
                        raise InstallationError("CONTROL_CHANGED_BEFORE_CHILD_LAUNCH")
                    with manager.store_exclusive(record) as store_lock:
                        if mode == "LEGACY_ACTIVE":
                            from . import candidate_store_maintenance as maintenance
                            path = Path(record["guard"]["production"]["path"])
                            before = maintenance.observe_store(path)
                            payload = maintenance.flatten_bytes(path.read_bytes())
                            operation = {"id": pending["id"], "before": before,
                                "expected_after_sha256": artifacts.digest_bytes(payload),
                                "expected_physical_class": maintenance.PURE_LEGACY}
                            record["guard"]["operation"] = operation
                            manager.save(record)
                            if manager.read()["guard"]["operation"] != operation:
                                raise InstallationError("DURABLE_OPERATION_BINDING_REQUIRED")
                            maintenance.replace_flattened(path, before=before, payload=payload,
                                operation=operation, retained_lock=store_lock)
                            record["guard"]["operation"] = None
                        record["guard"]["mode"] = mode
                        record["guard"]["revision"] += 1
                        manager.save(record)
            if record["guard"]["mode"] != mode:
                raise InstallationError("APPLICATION_WRITE_MODE_CONFLICT")
            incarnation = uuid.uuid4().hex
            argv = child_launch_spec(application, manager.root, incarnation)
            with manager.locked():
                if (manager.read() != record or not pending
                        or pending["kind"] not in ("start", "transfer")
                        or pending["target"] != application
                        or read_record(manager.root / LAUNCH_INTENT) is not None):
                    raise InstallationError("EXACT_LAUNCH_OPERATION_REQUIRED")
                intent = {"operation_id": pending["id"], "selection_id": application["selection_id"],
                    "application_artifact": application["artifact"], "launch_incarnation": incarnation,
                    "expected_child_spec": argv, "controller_identity": manager._controller_identity,
                    "control_revision": record["guard"]["revision"], "status": "LAUNCH_PENDING"}
                atomic_record(manager.root / LAUNCH_INTENT, intent)
                if read_record(manager.root / LAUNCH_INTENT) != intent:
                    raise InstallationError("DURABLE_LAUNCH_INTENT_REQUIRED")
            launch_checkpoint("CRASH_BEFORE_SPAWN")
            job = windows.ChildJob()
            child = windows.SuspendedApplicationChild(argv, child_environment(application, manager.root),
                                                       _roots(application).install_root, job=job)
            launch_checkpoint("CRASH_AFTER_SPAWN_BEFORE_RUNTIME_RECORD")
            identity = {"version": VERSION, "selection_id": application["selection_id"],
                        "incarnation": incarnation, "process": child.observer.identity()}
            validate_runtime(identity)
            runtime = {"version": VERSION_V2, "controller": manager._controller_identity,
                "application": identity["process"], "incarnation": incarnation,
                "selection_id": application["selection_id"], "control_root": str(manager.root),
                "launch_control_revision": record["guard"]["revision"],
                "controller_artifact": controller["artifact"], "application_artifact": application["artifact"]}
            atomic_record(manager.root / RUNTIME_RECORD, identity)
            atomic_record(manager.root / RUNTIME_RECORD_V2, runtime)
            launch_checkpoint("CRASH_AFTER_RUNTIME_RECORD_BEFORE_RESUME")
            if manager.read() != record:
                raise InstallationError("CONTROL_CHANGED_BEFORE_CHILD_LAUNCH")
            child.resume(identity)
            launch_checkpoint("CRASH_AFTER_RESUME_BEFORE_READY")
            if not _wait(lambda: manager.observe_v2(manager.read(), launch_readiness=True)["status"] == "RUNNING", 30):
                raise InstallationError("CHILD_READINESS_NOT_PROVEN")
            with manager.locked():
                if manager.read() != record:
                    raise InstallationError("CONTROL_CHANGED_AT_READINESS")
                record["pending"] = None
                intent["status"] = "LAUNCH_COMPLETE"
                atomic_record(manager.root / LAUNCH_INTENT, intent)
                manager.save(record)
            while not child.observer.exited(100):
                fresh = manager.read()
                pending = fresh["pending"]
                if pending:
                    break
            else:
                raise InstallationError("UNEXPECTED_CHILD_EXIT_NO_RESTART")
            if pending["kind"] not in ("stop", "uninstall", "transfer"):
                raise InstallationError("CONTROLLER_OPERATION_CONFLICT")
            manager._retained_owner(manager._runtime_owner, manager._controller_identity)
            if manager.observe_v2(fresh)["status"] != "RUNNING":
                raise InstallationError("CHILD_OWNERSHIP_NOT_PROVEN")
            manager.block_writes()
            request = {**identity, "operation_id": pending["id"], "request": "GRACEFUL_STOP"}
            validate_stop_request(request)
            atomic_record(_roots(application).runtime_root / "gateway-stop.request", request)
            if not child.observer.exited(30000):
                raise InstallationError("GRACEFUL_STOP_TIMEOUT_ABORT_REQUIRED")
            if manager.observe_v2(manager.read())["status"] != "INSTALLED_STOPPED":
                raise InstallationError("CHILD_EXIT_NOT_CONFIRMED")
            child.close()
            child = None
            job.close()
            job = None
            windows.remove_matching_json(manager.root / RUNTIME_RECORD, lambda value: value == identity)
            windows.remove_matching_json(manager.root / RUNTIME_RECORD_V2, lambda value: value == runtime)
            if not windows.remove_matching_json(manager.root / LAUNCH_INTENT, lambda value: value == intent):
                raise InstallationError("LAUNCH_INTENT_CHANGED")
            if pending["kind"] != "transfer":
                return 0
            with manager.locked():
                fresh = manager.read()
                if fresh["pending"] != pending:
                    raise InstallationError("CONTROL_CHANGED_DURING_RETIREMENT")
                fresh["current"] = copy.deepcopy(pending["target"])
                fresh["pending"]["stage"] = "selected"
                fresh["guard"]["revision"] += 1
                manager.save(fresh)
            # Exactly one next child for this explicit operation, never failure restart.
    except Exception as exc:
        with manager.locked():
            failed = manager.read()
            failed["guard"]["mode"] = "RECOVERY_REQUIRED"
            failed["guard"]["revision"] += 1
            manager.save(failed)
            if manager.read() != failed:
                raise InstallationError("DURABLE_RECOVERY_STATE_NOT_PROVEN") from exc
        if isinstance(exc, InstallationError) and exc.code == "GRACEFUL_STOP_TIMEOUT_ABORT_REQUIRED":
            job.close()
            job = None
            try:
                terminated = child.observer.exited(5000)
            except Exception:
                terminated = False
            outcome = "TERMINATED_BY_ABORT_CLEANUP" if terminated else "STILL_ALIVE_OR_UNKNOWN"
            raise InstallationError("GRACEFUL_STOP_TIMEOUT_" + outcome) from exc
        raise
    finally:
        if job is not None:
            job.close()
        if child is not None:
            child.close()


def run_selected(control_root, selection_id):
    installation = Installation(control_root)
    with windows.path_guard(installation.root):
        lock = WriterLock(str(installation.root / "runtime-owner"))
        lock.acquire()
        try:
            record = installation.read()
            selection = record and record["current"]
            pending = record and record["pending"]
            if record and record["version"] == VERSION_V2:
                controller = record["guard"]["controller"]
                if controller["selection_id"] != selection_id:
                    raise InstallationError("RUNTIME_NOT_SELECTED_OR_FENCED")
                installation._runtime_owner = lock
                with windows.ProcessHandle(os.getpid()) as process:
                    installation._controller_identity = process.identity()
                return run_controller(installation, record)
            if (not selection or selection["selection_id"] != selection_id
                    or pending and (pending["kind"] in ("stop", "uninstall")
                                    or pending["kind"] == "transfer" and pending["stage"] != "selected")):
                raise InstallationError("RUNTIME_NOT_SELECTED_OR_FENCED")
            roots = _roots(selection)
            if windows.path_key(sys.executable) != windows.path_key(roots.install_root / "pythonw.exe"):
                raise InstallationError("PRIVATE_RUNTIME_EXECUTABLE_MISMATCH")
            task = installation.scheduler.observe(selection["task_name"])
            if not task or task["identity"] != selection["task_identity"] or not task["enabled"]:
                raise InstallationError("TASK_OWNERSHIP_CONFLICT")
            def own_task_instance():
                observed = installation.scheduler.observe(selection["task_name"])
                return bool(observed and observed["identity"] == selection["task_identity"]
                    and observed["enabled"] and len(observed["instances"]) == 1
                    and observed["instances"][0]["engine_pid"] == os.getpid())
            if not _wait(own_task_instance, 5):
                raise InstallationError("RUNTIME_NOT_OWNED_BY_SELECTED_TASK")
            with windows.path_guard(roots.install_root):
                installation._verify(selection)
                installation._verify_stores(selection)
                with windows.ProcessHandle(os.getpid()) as process:
                    runtime = {"version": VERSION, "selection_id": selection_id,
                               "incarnation": uuid.uuid4().hex, "process": process.identity()}
                atomic_record(installation.root / RUNTIME_RECORD, runtime)
                from .gateway_lifecycle import run
                return run(roots=roots, port=selection["port"], storage_layout=selection["layout"],
                           delegation_mode=selection["delegation_mode"],
                           stop_identity={**runtime, "control_root": str(installation.root)},
                           projection_restore=selection["projection_restore"],
                           locator_path=Path(selection["locator_path"]))
        finally:
            lock.release()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="emh-installation")
    parser.add_argument("action", choices=("status", "plan", "plan-transfer", "select", "resume", "abort", "start", "stop", "uninstall", "run", "recognize-legacy"))
    parser.add_argument("--control-root", default=None)
    parser.add_argument("--selection-id")
    parser.add_argument("--operation-id", help="Expected existing pending operation for resume")
    parser.add_argument("--expected-current", help="Optional proposed source fingerprint; compare only, never authorization")
    parser.add_argument("--archive")
    parser.add_argument("--archive-sha256")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--replaces")
    parser.add_argument("--release-order", type=int)
    parser.add_argument("--layout", choices=("legacy", "split_setup"))
    parser.add_argument("--data-root")
    parser.add_argument("--run-root")
    parser.add_argument("--config-root")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--projection-restore", action="store_true")
    parser.add_argument("--legacy-maintenance-approval", help="Explicit observed-owner and authorization_ref JSON; never graceful")
    args = parser.parse_args(argv)
    try:
        if args.action == "run":
            run_selected(args.control_root, args.selection_id)
            return 0
        installation = Installation(args.control_root)
        if args.action in ("select", "plan-transfer"):
            if args.operation_id or args.selection_id:
                raise InstallationError('PROPOSED_AND_EXISTING_OPERATION_INPUT_CONFLICT')
            entry = installation.select if args.action == 'select' else installation.plan_transfer
            result = entry(archive=args.archive, archive_sha256=args.archive_sha256,
                manifest_sha256=args.manifest_sha256, replaces=args.replaces,
                release_order=args.release_order, layout=args.layout, data_root=args.data_root,
                run_root=args.run_root, config_root=args.config_root, port=args.port,
                projection_restore=args.projection_restore,
                expected_current=args.expected_current,
                legacy_maintenance=(read_record(args.legacy_maintenance_approval)
                    if args.legacy_maintenance_approval else None))
        elif args.action == "recognize-legacy":
            result = {"status": "LEGACY_OWNER_OBSERVED_NOT_AUTHORIZED",
                "observed_owner": installation.recognize_legacy(task_name=TASK,
                    data_root=args.data_root, port=args.port)}
        elif args.action in ("start", "stop", "uninstall"):
            result = installation.request(args.action)
        elif args.action == "resume":
            result = installation.resume(expected_operation_id=args.operation_id)
        elif args.action == 'plan':
            if any(value is not None for value in (args.archive, args.archive_sha256,
                    args.manifest_sha256, args.replaces, args.release_order, args.expected_current)):
                raise InstallationError('USE_PLAN_TRANSFER_FOR_PROPOSED_TARGET')
            result = installation.plan(expected_operation_id=args.operation_id)
        else:
            result = getattr(installation, args.action)()
        print(json.dumps(result, ensure_ascii=True))
        return 0 if result["status"] not in ("OWNERSHIP_CONFLICT", "BLOCKED") else 2
    except (InstallationError, artifacts.ArtifactVerificationError,
            windows.WindowsInstallationError) as exc:
        result = {"status": "BLOCKED", "reason_code": exc.code}
        if getattr(exc, "security_side_effect", None):
            result.update(activation_allowed=False, security_side_effect=exc.security_side_effect,
                          automatic_restore_descriptor=False)
        print(json.dumps(result))
        return 2
    except Exception as exc:
        print(json.dumps({"status": "BLOCKED", "reason_code": "PLATFORM_OR_IO_FAILURE",
                          "error_type": type(exc).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
