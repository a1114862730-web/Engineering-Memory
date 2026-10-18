"""Personal-local delegated tasks, scoped to the MCA03 isolated installation.

The OS-authenticated account is the principal. No claim of a fresh human click
or protection from an adversary controlling that account is made. This module
never publishes installation control; the original Installation.save does.
"""
import copy
import hashlib
import json
import os
import sqlite3
import sys
import time
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path

from runtime.writer_lock import WriterLock, WriterAlreadyActiveError
from . import windows_installation as host

ROOT = Path("C:/Users/Administrator/EMH-G14-Qualified-20261007/MCA03/carrier-fix/runs")
POLICY = "EMH_PERSONAL_LOCAL_INSTALLATION_POLICY_V1"
TASK = "EMH_PERSONAL_LOCAL_TASK_AUTHORIZATION_V1"
REQUEST = "EMH_PERSONAL_LOCAL_TASK_REQUEST_V1"
EFFECTS = frozenset(("RESERVE_SOURCE", "BIND_TARGET"))
_ACTIVE = ContextVar("personal_local_effect", default=None)
_MANAGEMENT = ContextVar("qualified_personal_management", default=None)
_NO_SCHEDULER = object()


def fail(code):
    from .installation import InstallationError
    raise InstallationError(code)


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def raw_digest(value):
    return hashlib.sha256(value).hexdigest()


def checked_root(root):
    from .installation import _plain_path
    if root is None:
        fail("PERSONAL_EXPLICIT_ROOT_REQUIRED")
    root = Path(root)
    # Reject outside/UNC/traversal inputs lexically before any filesystem probe.
    # Even metadata lookup of an untrusted UNC could trigger authentication.
    if (not root.is_absolute() or root.drive.startswith("\\\\")
            or ".." in root.parts or root == ROOT):
        fail("PERSONAL_ISOLATED_INSTALLATION_REQUIRED")
    if _MANAGEMENT.get() is not None:
        require_management_root(root)
        _plain_path(root)
        return root.resolve()
    from . import owner_forward_permit as permits
    laboratory = permits.source_lab_environment()
    if laboratory is not None:
        # Explicit source-only scratch configuration. This does not populate
        # _MANAGEMENT or confer private carrier/production qualification.
        if root == laboratory.root or not root.is_relative_to(laboratory.root):
            fail("PERSONAL_QUALIFIED_MANAGEMENT_REQUIRED")
        return laboratory.validate(root, module_file=__file__)
    if not root.is_relative_to(ROOT):
        fail("PERSONAL_QUALIFIED_MANAGEMENT_REQUIRED")
    _plain_path(root)
    root = root.resolve()
    if root == ROOT.resolve() or not root.is_relative_to(ROOT.resolve()):
        fail("PERSONAL_ISOLATED_INSTALLATION_REQUIRED")
    if Path(__file__).resolve() != ROOT.parent / "candidate/console/console_runtime/normal_owner_authority.py":
        fail("PERSONAL_MODULE_ORIGIN_CHANGED")
    return root


def require_management_root(root):
    from . import installation as i
    bound = _MANAGEMENT.get()
    if (bound is None or Path(root).resolve() != bound["manager"].root.resolve()
            or bound["execution"] != i._execution_identity()
            or physical(Path(root)) != bound["physical"]):
        fail("PERSONAL_MANAGEMENT_CONTEXT_CHANGED")
    return bound


@contextmanager
def management_scope(manager, card):
    """Retain the existing image pins and final-write hook for the operation."""
    from . import normal_target_handoff as h, installation as i, rollout_handoff as handoff
    from .management_system_images import Admission
    card = copy.deepcopy(card)
    verified = h.qualify_personal_management(manager, card, child=True)
    carrier = card["management_carrier"]
    root = manager.root / "artifacts" / carrier["archive_sha256"]
    # Like committed_upgrade.child_action, qualification's temporary Admission
    # is followed by operation-lifetime pins and the original pre-write check.
    with Admission(root, carrier["manifest_sha256"]) as admission:
        admission.check()
        images = handoff._IMAGES.set(admission)
        try:
            token = _MANAGEMENT.set({"manager": manager, "card": card,
                "proof": verified, "execution": i._execution_identity(), "physical": physical(manager.root)})
            try:
                yield verified
            finally:
                _MANAGEMENT.reset(token)
        finally:
            handoff._IMAGES.reset(images)


def require_management_card(manager, card, *, exact=True):
    bound = require_management_root(manager.root)
    expected = bound["card"]
    if bound["manager"] is not manager or any(expected[k] != card[k] for k in
            ("management_carrier", "target_artifact", "owner_sid", "control_root")):
        fail("PERSONAL_MANAGEMENT_CARD_CHANGED")
    if exact and expected != card:
        fail("PERSONAL_MANAGEMENT_CARD_CHANGED")
    return bound


def _deployment(root):
    if _MANAGEMENT.get() is not None:
        require_management_root(root)
        return "PERSONAL_PRIVATE_MANAGEMENT_V1"
    return "MCA03_ISOLATED_DEVELOPMENT_ONLY"


def physical(root):
    st = root.stat()
    return {"device": str(st.st_dev), "file_id": str(st.st_ino)}


_STORE_SQL = {
    "tasks": "id TEXT PRIMARY KEY, body TEXT NOT NULL, digest TEXT NOT NULL, revoked INTEGER NOT NULL",
    "uses": "task_id TEXT, effect TEXT, body TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(task_id,effect)",
    "starts": "task_id TEXT, effect TEXT, before_sha TEXT NOT NULL, PRIMARY KEY(task_id,effect)",
    "owner_initialization": "id INTEGER PRIMARY KEY CHECK(id=1), policy_digest TEXT NOT NULL",
}
_STORE_COLUMNS = {
    "tasks": [("id", "TEXT", 0, 1), ("body", "TEXT", 1, 0), ("digest", "TEXT", 1, 0), ("revoked", "INTEGER", 1, 0)],
    "uses": [("task_id", "TEXT", 0, 1), ("effect", "TEXT", 0, 2), ("body", "TEXT", 1, 0), ("digest", "TEXT", 1, 0)],
    "starts": [("task_id", "TEXT", 0, 1), ("effect", "TEXT", 0, 2), ("before_sha", "TEXT", 1, 0)],
    "owner_initialization": [("id", "INTEGER", 0, 1), ("policy_digest", "TEXT", 1, 0)],
}


def _store_ready(db, policy, *, preparing=False):
    """Validate, never reset, a prepared or previously published store."""
    try:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            fail("PERSONAL_OWNER_STORE_CORRUPT")
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if tables - set(_STORE_SQL) or (not preparing and not {"tasks", "uses", "starts"} <= tables):
            fail("PERSONAL_OWNER_STORE_SCHEMA_INVALID")
        for table in tables:
            columns = [(r[1], r[2], r[3], r[5]) for r in db.execute("PRAGMA table_info(" + table + ")")]
            if columns != _STORE_COLUMNS[table]:
                fail("PERSONAL_OWNER_STORE_SCHEMA_INVALID")
        if "owner_initialization" in tables:
            rows = db.execute("SELECT id,policy_digest FROM owner_initialization").fetchall()
            if rows != [(1, digest(policy))]:
                fail("PERSONAL_INITIALIZATION_BINDING_CHANGED")
        elif not preparing:
            # Original MCA03 stores have three tables and a published policy.
            # They remain readable without adding metadata or rewriting history.
            return tables
        return tables
    except sqlite3.Error:
        fail("PERSONAL_OWNER_STORE_CORRUPT")


def _empty_preparation(db, policy):
    tables = _store_ready(db, policy, preparing=True)
    if any(db.execute("SELECT 1 FROM " + t + " LIMIT 1").fetchone()
           for t in ("tasks", "uses", "starts") if t in tables):
        fail("PERSONAL_UNPUBLISHED_STORE_HAS_HISTORY")
    return tables


def initialize_policy(manager, mode):
    """Prepare SQLite first; the atomic policy publication is the ready boundary."""
    from . import installation as i
    root = checked_root(manager.root)
    if mode not in ("PERSONAL_LOCAL", "ENTERPRISE"):
        fail("OWNER_MODE_INVALID")
    with host.path_guard(root):
        account = host.current_sid()
        if manager.read()["owner_sid"] != account:
            fail("PERSONAL_OS_OWNER_MISMATCH")
        folder = root / "personal-owner"
        if not folder.exists():
            folder.mkdir()
        with host.path_guard(folder):
            lock = WriterLock(str(folder))
            try:
                lock.acquire()
            except WriterAlreadyActiveError:
                fail("PERSONAL_AUTHORITY_BUSY_NO_EFFECT")
            try:
                path = folder / "policy.json"
                store = folder / "tasks.sqlite"
                policy = {"schema": POLICY, "mode": mode, "owner_sid": account,
                          "installation": str(root), "physical_identity": physical(root),
                          "deployment": _deployment(root)}
                if path.exists():
                    with host.path_guard(path):
                        if json.loads(path.read_bytes()) != policy:
                            fail("OWNER_MODE_ALREADY_CONFIGURED")
                    if not store.is_file():
                        fail("PERSONAL_OWNER_STORE_MISSING_DIAGNOSTIC_REQUIRED")
                    with host.path_guard(store), closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
                        _store_ready(db, policy)
                    return {"status": "ISOLATED_INSTALLATION_POLICY_READY", "policy": policy,
                            "production_execution_authorized": False}
                # The filename commits the unfinished setup to this exact choice.
                # No ready policy exists until all tables and binding are durable.
                stage = folder / ("tasks." + digest(policy) + ".preparing.sqlite")
                if any(p != stage for p in folder.glob("tasks.*.preparing.sqlite")):
                    fail("PERSONAL_INITIALIZATION_BINDING_CHANGED")
                if store.exists():
                    if stage.exists():
                        fail("PERSONAL_INITIALIZATION_AMBIGUOUS_STORE")
                    with host.path_guard(store), closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
                        tables = _empty_preparation(db, policy)
                        if "owner_initialization" not in tables or tables != set(_STORE_SQL):
                            fail("PERSONAL_OWNER_STORE_WITHOUT_POLICY")
                else:
                    if not stage.exists():
                        with stage.open("xb") as out:
                            out.flush()
                            os.fsync(out.fileno())
                    with host.path_guard(stage):
                        db = sqlite3.connect(stage, isolation_level=None)
                        try:
                            db.execute("PRAGMA synchronous=FULL")
                            db.execute("BEGIN IMMEDIATE")
                            tables = _empty_preparation(db, policy)
                            for table, sql in _STORE_SQL.items():
                                db.execute("CREATE TABLE IF NOT EXISTS " + table + " (" + sql + ")")
                            if "owner_initialization" not in tables:
                                db.execute("INSERT INTO owner_initialization VALUES (1,?)", (digest(policy),))
                            db.execute("COMMIT")
                            _store_ready(db, policy)
                        except sqlite3.Error:
                            fail("PERSONAL_OWNER_STORE_CORRUPT")
                        finally:
                            db.close()
                    if os.name == "nt":
                        import win32file
                        win32file.MoveFileEx(str(stage), str(store), 8)
                    else:
                        os.rename(stage, store)
                # Reuse existing fsync/atomic WRITE_THROUGH JSON publication.
                i.atomic_record(path, policy)
                i._plain_path(path)
                host.assert_acl(path)
                return {"status": "ISOLATED_INSTALLATION_POLICY_CREATED",
                        "policy": policy, "production_execution_authorized": False}
            finally:
                lock.release()


class LocalAuthority:
    def __init__(self, manager):
        from .installation import _plain_path
        self.manager = manager
        self.root = checked_root(manager.root)
        self.folder = self.root / "personal-owner"
        _plain_path(self.folder)
        self.policy_path = self.folder / "policy.json"
        self.db_path = self.folder / "tasks.sqlite"
        _plain_path(self.policy_path)
        _plain_path(self.db_path)
        self.held = False
        self.db = None

    def policy(self):
        from .installation import _plain_path
        _plain_path(self.policy_path)
        value = json.loads(self.policy_path.read_bytes())
        if (not isinstance(value, dict) or set(value) !=
                {"schema", "mode", "owner_sid", "installation", "physical_identity", "deployment"}
                or value["schema"] != POLICY
                or value["deployment"] != _deployment(self.root)
                or value["installation"] != str(self.root)
                or value["physical_identity"] != physical(self.root)
                or value["owner_sid"] != host.current_sid()
                or self.manager.read()["owner_sid"] != host.current_sid()):
            fail("PERSONAL_INSTALLATION_POLICY_CHANGED")
        if value["mode"] == "ENTERPRISE":
            fail("ENTERPRISE_OWNER_AUTHORITY_NOT_IMPLEMENTED")
        if value["mode"] != "PERSONAL_LOCAL":
            fail("OWNER_MODE_INVALID")
        return value

    @contextmanager
    def locked(self):
        """Order: authority fence -> existing Installation lock. No takeover."""
        if self.held:
            fail("PERSONAL_AUTHORITY_NOT_REENTRANT")
        with host.path_guard(self.root), host.path_guard(self.folder), host.path_guard(self.policy_path), host.path_guard(self.db_path):
            lock = WriterLock(str(self.folder))
            try:
                lock.acquire()
            except WriterAlreadyActiveError:
                fail("PERSONAL_AUTHORITY_BUSY_NO_EFFECT")
            try:
                self.policy()
                self.db = sqlite3.connect(self.db_path, isolation_level=None, timeout=5)
                self.db.execute("PRAGMA synchronous=FULL")
                _store_ready(self.db, self.policy())
                self.held = True
                yield self
            finally:
                self.held = False
                if self.db is not None:
                    self.db.close()
                    self.db = None
                lock.release()

    def task(self, task_id, *, allow_revoked=False):
        if not self.held:
            fail("PERSONAL_AUTHORITY_FENCE_REQUIRED")
        row = self.db.execute("SELECT body,digest,revoked FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            fail("PERSONAL_TASK_NOT_FOUND")
        value = json.loads(row[0])
        if (digest(value) != row[1] or value.get("task_id") != task_id
                or value.get("schema") != TASK
                or value.get("policy_digest") != digest(self.policy())
                or value.get("owner_sid") != host.current_sid()):
            fail("PERSONAL_TASK_BINDING_CHANGED")
        if row[2] and not allow_revoked:
            fail("PERSONAL_TASK_REVOKED")
        from . import normal_target_handoff as h
        if (value.get("card") or {}).get("schema") == h.MANAGED_PERSONAL_SCHEMA:
            require_management_card(self.manager, value["card"], exact=False)
        return value

    def approve(self, card, effects, *, first_use_seconds=3600, allow_forward=False, parent=None):
        from . import normal_target_handoff as h, installation as i
        card = h.verify_personal_card(self.manager, card)
        if (type(first_use_seconds) is not int or not 1 <= first_use_seconds <= 3600
                or not isinstance(effects, list) or not effects
                or effects != sorted(set(effects)) or not set(effects) <= EFFECTS):
            fail("PERSONAL_TASK_SCOPE_INVALID")
        if (self.manager.read() != card["source_record"]
                or i.artifacts.digest_file(self.root / i.RECORD) != card["source_control_sha256"]):
            fail("PERSONAL_TASK_SOURCE_CHANGED")
        if card["owner_sid"] != host.current_sid():
            fail("PERSONAL_OS_OWNER_MISMATCH")
        # Card and effects are the explicit delegated task, not an Owner string.
        identity = digest({"card_digest": h.u.control_digest(card),
                           "policy": digest(self.policy()), "effects": effects, "parent": parent})[:32]
        if self.db.execute("SELECT 1 FROM tasks WHERE id=?", (identity,)).fetchone():
            return self.task(identity)
        now = int(time.time())
        body = {"schema": TASK, "task_id": identity, "owner_sid": host.current_sid(),
                "policy_digest": digest(self.policy()), "card": card,
                "card_digest": h.u.control_digest(card), "effects": effects,
                "operation_id": h.operation(card),
                "issued_at": now, "first_use_expires_at": now + first_use_seconds,
                "continuation": "SAME_DURABLE_OPERATION_UNTIL_HANDOFF_OR_REVOCATION",
                "allow_no_effect_forward": bool(allow_forward), "parent_task_id": parent,
                "issuer": {"kind": "OS_ACCOUNT_DELEGATED_LOCAL_EXECUTOR",
                           "executable": sys.executable, "pid": os.getpid(),
                           "fresh_human_click_claimed": False},
                "production_execution_authorized": False}
        self.db.execute("INSERT INTO tasks VALUES (?,?,?,0)",
                        (identity, json.dumps(body, ensure_ascii=False), digest(body)))
        return body

    def use(self, task_id, effect):
        row = self.db.execute("SELECT body,digest FROM uses WHERE task_id=? AND effect=?",
                              (task_id, effect)).fetchone()
        if row is None:
            return None
        value = json.loads(row[0])
        if (digest(value) != row[1] or value.get("task_id") != task_id or value.get("effect") != effect):
            fail("PERSONAL_USE_BINDING_CHANGED")
        return value

    def inspect(self, task_id, effect="RESERVE_SOURCE"):
        from . import installation as i
        task = self.task(task_id, allow_revoked=True)
        if effect not in EFFECTS:
            fail("PERSONAL_EFFECT_NOT_SUPPORTED")
        use = self.use(task_id, effect)
        with self.manager.locked(timeout=10):
            a = (self.root / i.RECORD).read_bytes()
            b = (self.root / i.RECORD).read_bytes()
            self.manager.read()
        status = "UNKNOWN"
        if a == b:
            raw = raw_digest(a)
            if use:
                if use["card_digest"] != task["card_digest"] or use["operation_id"] != task["operation_id"]:
                    fail("PERSONAL_USE_BINDING_CHANGED")
                if raw == use["after_sha256"]:
                    status = "KNOWN_COMMITTED"
                elif raw == use["before_sha256"] and effect == "RESERVE_SOURCE":
                    status = "NO_EFFECT_PROVEN"
            elif effect == "RESERVE_SOURCE" and raw == task["card"]["source_control_sha256"]:
                status = "NO_EFFECT_PROVEN"
        return {"status": "PERSONAL_TASK_INSPECTED", "task_id": task_id,
                "operation_id": task["operation_id"], "effect": effect,
                "effect_status": status, "use_registered": use is not None,
                "control_sha256": raw_digest(a), "retry_write_authorized": False,
                "production_execution_authorized": False, "completion_verified": False}

    def revoke(self, task_id):
        self.task(task_id, allow_revoked=True)
        # Same authority fence serializes revoke against an entire admitted effect.
        self.db.execute("UPDATE tasks SET revoked=1 WHERE id=?", (task_id,))
        return {"status": "PERSONAL_TASK_REVOKED", "task_id": task_id,
                "already_committed_effects_undone": False}

    def run(self, task_id, effect):
        from . import normal_target_handoff as h
        task = self.task(task_id)
        if task["card"].get("schema") == h.MANAGED_PERSONAL_SCHEMA:
            require_management_card(self.manager, task["card"])
        if effect not in task["effects"]:
            fail("PERSONAL_EFFECT_NOT_GRANTED")
        use = self.use(task_id, effect)
        if use:
            observed = self.inspect(task_id, effect)
            if observed["effect_status"] == "KNOWN_COMMITTED":
                return {**observed, "mutation_performed": False, "approval_repeated": False}
            fail("PERSONAL_CONSUMED_USE_INSPECT_ONLY")
        if effect == "RESERVE_SOURCE":
            if int(time.time()) > task["first_use_expires_at"]:
                fail("PERSONAL_FIRST_USE_EXPIRED")
        else:
            # A later permitted effect uses the durable operation, not an expired
            # issuance window or a previous process's ContextVar.
            if self.inspect(task_id)["effect_status"] != "KNOWN_COMMITTED":
                fail("PERSONAL_RESERVATION_NOT_PROVEN")
            if self.db.execute("SELECT 1 FROM starts WHERE task_id=? AND effect=?",
                               (task_id, effect)).fetchone():
                fail("PERSONAL_PRIOR_EFFECT_UNKNOWN_INSPECT_ONLY")
        h.verify_personal_card(self.manager, task["card"])
        from . import installation as i
        before = i.artifacts.digest_file(self.root / i.RECORD)
        self.db.execute("INSERT OR IGNORE INTO starts VALUES (?,?,?)", (task_id, effect, before))
        execution = i._execution_identity()
        token = _ACTIVE.set((self, task, effect, execution))
        try:
            if self.manager.scheduler is _NO_SCHEDULER:
                if task["card"]["schema"] != h.MANAGED_PERSONAL_SCHEMA:
                    fail("PERSONAL_ISOLATED_EFFECT_SCHEDULER_REQUIRED")
                # This is an explicit admitted effect, never inspect/approve/init.
                # Host/cache effects still require the deployment's own scope.
                host.ensure_cache_context(control_root=self.root)
                self.manager.scheduler = host.Scheduler()
            result = (h.lab_reserve(self.manager, task["card"]) if effect == "RESERVE_SOURCE"
                      else h.lab_bind(self.manager, task["card"]))
            observed = self.inspect(task_id, effect)
            if observed["effect_status"] != "KNOWN_COMMITTED":
                fail("PERSONAL_CONTROL_COMMIT_NOT_PROVEN")
            return {**observed, "mutation_performed": True, "approval_repeated": False}
        finally:
            _ACTIVE.reset(token)

    def forward(self, old_id, new_card):
        """Explicit within-delegation forward authorization, never automatic."""
        from . import normal_target_handoff as h
        old = self.task(old_id)
        if not old["allow_no_effect_forward"]:
            fail("PERSONAL_FORWARD_NOT_DELEGATED")
        observed = self.inspect(old_id)
        if observed["effect_status"] != "NO_EFFECT_PROVEN" or not observed["use_registered"]:
            fail("PERSONAL_FORWARD_EFFECT_NOT_PROVEN")
        if self.use(old_id, "BIND_TARGET") or self.db.execute(
                "SELECT 1 FROM starts WHERE task_id=? AND effect='BIND_TARGET'", (old_id,)).fetchone():
            fail("PERSONAL_FORWARD_EFFECT_NOT_PROVEN")
        new_card = h.verify_personal_card(self.manager, new_card)
        previous, current = copy.deepcopy(old["card"]), copy.deepcopy(new_card)
        previous.pop("nonce"); current.pop("nonce")
        if previous != current or h.operation(old["card"]) == h.operation(new_card):
            fail("PERSONAL_FORWARD_SCOPE_CHANGED")
        # Both task rows change in one local transaction. The burned use remains.
        self.db.execute("BEGIN IMMEDIATE")
        try:
            result = self.approve(new_card, old["effects"], allow_forward=True, parent=old_id)
            self.db.execute("UPDATE tasks SET revoked=1 WHERE id=?", (old_id,))
            self.db.execute("COMMIT")
            return result
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise


def require_context(manager, card):
    from . import installation as i, normal_target_handoff as h
    bound = _ACTIVE.get()
    if bound is None:
        fail("PERSONAL_DURABLE_TASK_CONTEXT_REQUIRED")
    store, task, effect, execution = bound
    if (store.manager is not manager or not store.held
            or execution != i._execution_identity()
            or h.u.control_digest(card) != task["card_digest"]):
        fail("PERSONAL_TASK_CONTEXT_CHANGED")
    fresh = store.task(task["task_id"])
    if fresh != task or effect not in fresh["effects"]:
        fail("PERSONAL_TASK_BINDING_CHANGED")
    if card.get("schema") == h.MANAGED_PERSONAL_SCHEMA:
        require_management_card(manager, card)
    return bound


def qualify_management_projection(manager, projected, *, child):
    """Narrow NORMAL writer routing, not a caller-selectable qualification flag."""
    from . import normal_target_handoff as h
    bound = _ACTIVE.get()
    if bound is None or bound[1]["card"].get("schema") != h.MANAGED_PERSONAL_SCHEMA:
        return None
    full = bound[1]["card"]
    require_context(manager, full)
    if h.normal_projection(full) != projected:
        fail("PERSONAL_MANAGEMENT_PROJECTION_CHANGED")
    return h.qualify_personal_management(manager, full, child=child)


def prepare_control_commit(manager, intent, before_sha, intended):
    from . import installation as i, normal_target_handoff as h
    if _ACTIVE.get() is None:
        name = intent.name if isinstance(intent, i.WriteIntent) else intent
        if (name in ("V2_NORMAL_UPGRADE_RESERVE", "V2_NORMAL_COMPAT_BIND")
                and (manager.root / "personal-owner/policy.json").exists()):
            fail("PERSONAL_DURABLE_TASK_CONTEXT_REQUIRED")
        return
    store, task, effect, execution = require_context(manager, _ACTIVE.get()[1]["card"])
    name = intent.name if isinstance(intent, i.WriteIntent) else intent
    expected = "V2_NORMAL_UPGRADE_RESERVE" if effect == "RESERVE_SOURCE" else "V2_NORMAL_COMPAT_BIND"
    if name != expected or i._owned_control_lock(manager.root) is None:
        fail("PERSONAL_UNEXPECTED_CONTROL_EFFECT")
    if store.use(task["task_id"], effect) is not None:
        fail("PERSONAL_USE_ALREADY_CONSUMED")
    if effect == "RESERVE_SOURCE" and int(time.time()) > task["first_use_expires_at"]:
        fail("PERSONAL_FIRST_USE_EXPIRED")
    if i.artifacts.digest_file(manager.root / i.RECORD) != before_sha:
        fail("PERSONAL_CONTROL_RAW_CHANGED")
    value = json.loads(intended)
    if (value.get("pending") or {}).get("id") != task["operation_id"]:
        fail("PERSONAL_OPERATION_CHANGED")
    binding = {"task_id": task["task_id"], "effect": effect, "operation_id": task["operation_id"],
               "card_digest": task["card_digest"], "before_sha256": before_sha,
               "after_sha256": raw_digest(intended)}
    # FULL synchronous insert is durable before control publication. The outer
    # native fence stays held through publication/readback, including after COMMIT.
    store.db.execute("PRAGMA synchronous=FULL")
    store.db.execute("INSERT INTO uses VALUES (?,?,?,?)",
                     (task["task_id"], effect, json.dumps(binding), digest(binding)))


def request(manager, value, action):
    """Closed local task reference; not a self-issued issuer witness."""
    if (not isinstance(value, dict) or set(value) != {"schema", "task_id", "effect"}
            or value["schema"] != REQUEST):
        fail("PERSONAL_TASK_REQUEST_INVALID")
    store = LocalAuthority(manager)
    with store.locked():
        if action == "consume":
            return store.run(value["task_id"], value["effect"])
        if action == "inspect":
            return store.inspect(value["task_id"], value["effect"])
        task = store.task(value["task_id"])
        if value["effect"] not in task["effects"]:
            fail("PERSONAL_EFFECT_NOT_GRANTED")
        return {"status": "PERSONAL_DURABLE_TASK_VERIFIED", "task_id": task["task_id"],
                "production_execution_authorized": False}


def cli(args):
    """Real installation CLI; policy/Owner/source are derived, never callbacks."""
    from . import installation as i
    if args.control_root is None:
        fail("PERSONAL_EXPLICIT_ROOT_REQUIRED")
    root = Path(args.control_root)
    if not root.is_absolute() or root.drive.startswith("\\\\") or ".." in root.parts:
        fail("PERSONAL_ISOLATED_INSTALLATION_REQUIRED")
    from . import normal_target_handoff as h
    card = None
    if args.execution_card:
        path = Path(args.execution_card)
        if not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts:
            fail("PERSONAL_CARD_PATH_INVALID")
        i._plain_path(path)
        card = json.loads(path.read_bytes())
    managed = isinstance(card, dict) and card.get("schema") == h.MANAGED_PERSONAL_SCHEMA
    if not managed:
        root = checked_root(root)
    manager = i.Installation(root, scheduler=_NO_SCHEDULER)
    scope = management_scope(manager, card) if managed else nullcontext()
    with scope:
        return _cli_bound(args, manager, card)


def _cli_bound(args, manager, card):
    if args.action == "owner-policy-init":
        return initialize_policy(manager, args.owner_mode)
    store = LocalAuthority(manager)
    with store.locked():
        if args.action == "owner-task-approve":
            if not args.execution_card:
                fail("PERSONAL_CARD_REQUIRED")
            effects = sorted(args.owner_effect or ["RESERVE_SOURCE", "BIND_TARGET"])
            return store.approve(card, effects, first_use_seconds=args.first_use_seconds,
                                 allow_forward=args.allow_no_effect_forward)
        if not args.owner_task_id:
            fail("PERSONAL_TASK_ID_REQUIRED")
        if args.action == "owner-task-revoke":
            return store.revoke(args.owner_task_id)
        if args.action == "owner-task-forward":
            if not args.execution_card:
                fail("PERSONAL_CARD_REQUIRED")
            return store.forward(args.owner_task_id, card)
        if args.action == "owner-task-inspect":
            return store.inspect(args.owner_task_id, args.owner_phase)
        return store.run(args.owner_task_id, args.owner_phase)
