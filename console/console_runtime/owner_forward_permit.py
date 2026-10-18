"""V2 forward-permit evidence validation; no issuer, writer or production authority.

LAB trust and observations are explicit test adapters. Production admission stays
closed until a separately qualified Owner producer and execution carrier exist.
"""
import copy
import json
import re
import os
import hashlib
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from runtime.jcs import jcs_sha256_hex

PERMIT_SCHEMA = "EMH_V2_OWNER_FORWARD_PERMIT_V1"
REQUEST_SCHEMA = "EMH_V2_OWNER_FORWARD_REQUEST_V1"
LAB_QUALIFIED = "LAB_QUALIFIED"
PRODUCTION_QUALIFIED = "PRODUCTION_QUALIFIED"
OPERATION_KIND = "NEW_V2_OWNER_FORWARD_DISPOSITION"
LOST_PREDECESSOR = "OLD_OPERATION_UNRECOVERABLE"
EFFECTS = frozenset(("PUBLISH_FORWARD_CONTROL", "RETIRE_SOURCE_ROLES",
                    "BIND_TARGET", "MANAGE_TARGET_TASKS",
                    "ADMIT_NEW_FIRST_WRITE", "FINALIZE_UPGRADE"))
_FIELDS = frozenset(("schema", "qualification", "issuer_ref", "grant_id", "owner",
                     "installation", "source", "target", "operation", "effects", "validity"))
_BINDINGS = ("owner", "installation", "source", "target", "operation", "effects")
_WITNESS = frozenset(("source_ref", "qualification", "grant_id", "grant_digest",
                     "owner_identity", "approval_ref", "validity", "state",
                     "consumed_operation_id", "observed_at", "source_epoch"))
_ID = re.compile(r"^[a-f0-9]{32}$")
_SHA = re.compile(r"^[a-f0-9]{64}$")


class OwnerPermitError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _fail(code):
    raise OwnerPermitError(code)


def _exact(value, fields, code="V2_OWNER_PERMIT_INVALID"):
    if not isinstance(value, dict) or set(value) != set(fields):
        _fail(code)


def _text(value):
    return isinstance(value, str) and bool(value) and len(value) <= 4096


def _identity(value):
    _exact(value, ("device", "file_id"))
    if any(not isinstance(v, str) or not v.isdecimal() for v in value.values()):
        _fail("V2_OWNER_PERMIT_PHYSICAL_IDENTITY_INVALID")


def _artifact(value):
    _exact(value, ("archive_sha256", "manifest_sha256", "release_order"))
    if (any(not isinstance(value[k], str) or not _SHA.fullmatch(value[k])
            for k in ("archive_sha256", "manifest_sha256"))
            or type(value["release_order"]) is not int or value["release_order"] < 0):
        _fail("V2_OWNER_PERMIT_ARTIFACT_INVALID")


def validate_permit(permit):
    """Check a closed evidence envelope; structure alone confers no permission."""
    _exact(permit, _FIELDS)
    if (permit["schema"] != PERMIT_SCHEMA
            or permit["qualification"] not in (LAB_QUALIFIED, PRODUCTION_QUALIFIED)
            or not _text(permit["issuer_ref"])
            or not isinstance(permit["grant_id"], str) or not _ID.fullmatch(permit["grant_id"])):
        _fail("V2_OWNER_PERMIT_INVALID")
    _exact(permit["owner"], ("identity", "approval_ref"))
    if not all(_text(v) for v in permit["owner"].values()):
        _fail("V2_OWNER_PERMIT_OWNER_INVALID")
    _exact(permit["installation"], ("control_root", "physical_identity"))
    if (not _text(permit["installation"]["control_root"])
            or not Path(permit["installation"]["control_root"]).is_absolute()):
        _fail("V2_OWNER_PERMIT_INSTALLATION_INVALID")
    _identity(permit["installation"]["physical_identity"])
    _exact(permit["source"], ("control_sha256", "artifact", "data_root", "data_identity",
                             "business_sha256", "journal_sha256", "checkpoint_sha256"))
    for k in ("control_sha256", "business_sha256", "journal_sha256", "checkpoint_sha256"):
        if not isinstance(permit["source"][k], str) or not _SHA.fullmatch(permit["source"][k]):
            _fail("V2_OWNER_PERMIT_SOURCE_INVALID")
    if (not _text(permit["source"]["data_root"])
            or not Path(permit["source"]["data_root"]).is_absolute()):
        _fail("V2_OWNER_PERMIT_SOURCE_INVALID")
    _identity(permit["source"]["data_identity"])
    _artifact(permit["source"]["artifact"])
    _artifact(permit["target"])
    if permit["target"]["release_order"] <= permit["source"]["artifact"]["release_order"]:
        _fail("V2_OWNER_PERMIT_RELEASE_NOT_FORWARD")
    _exact(permit["operation"], ("id", "kind", "predecessor"))
    if (not isinstance(permit["operation"]["id"], str)
            or not _ID.fullmatch(permit["operation"]["id"])
            or permit["operation"]["kind"] != OPERATION_KIND
            or permit["operation"]["predecessor"] != LOST_PREDECESSOR):
        _fail("V2_OWNER_PERMIT_NEW_OPERATION_REQUIRED")
    effects = permit["effects"]
    if (not isinstance(effects, list) or not effects or any(not isinstance(v, str) for v in effects)
            or effects != sorted(set(effects)) or not set(effects) <= EFFECTS):
        _fail("V2_OWNER_PERMIT_EFFECTS_INVALID")
    _exact(permit["validity"], ("not_before", "expires_at"))
    if (any(type(v) is not int for v in permit["validity"].values())
            or permit["validity"]["expires_at"] <= permit["validity"]["not_before"]
            or permit["validity"]["expires_at"] - permit["validity"]["not_before"] > 3600):
        _fail("V2_OWNER_PERMIT_VALIDITY_INVALID")
    try:
        encoded = json.dumps(permit, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise OwnerPermitError("V2_OWNER_PERMIT_INVALID") from exc
    if len(encoded.encode("utf-8")) > 16384:
        _fail("V2_OWNER_PERMIT_TOO_LARGE")
    return permit


def _verify_issuer_evidence(permit, evidence, purpose):
    """Consume independent issuer evidence, including current validity and usage."""
    _exact(evidence, _WITNESS, "V2_OWNER_PERMIT_ISSUER_NOT_PROVEN")
    if (evidence["source_ref"] != permit["issuer_ref"]
            or evidence["qualification"] != LAB_QUALIFIED
            or evidence["grant_id"] != permit["grant_id"]
            or evidence["grant_digest"] != jcs_sha256_hex(permit)
            or evidence["owner_identity"] != permit["owner"]["identity"]
            or evidence["approval_ref"] != permit["owner"]["approval_ref"]
            or evidence["validity"] != permit["validity"]):
        _fail("V2_OWNER_PERMIT_ISSUER_BINDING_CHANGED")
    now = evidence["observed_at"]
    if type(now) is not int or not permit["validity"]["not_before"] <= now < permit["validity"]["expires_at"]:
        _fail("V2_OWNER_PERMIT_EXPIRED_OR_NOT_YET_VALID")
    if type(evidence["source_epoch"]) is not int or evidence["source_epoch"] < 0:
        _fail("V2_OWNER_PERMIT_ISSUER_NOT_PROVEN")
    if evidence["state"] == "REVOKED":
        _fail("V2_OWNER_PERMIT_REVOKED")
    if evidence["state"] == "CONSUMED":
        if evidence["consumed_operation_id"] != permit["operation"]["id"]:
            _fail("V2_OWNER_PERMIT_CONSUMED_BY_OTHER_OPERATION")
        if purpose == "FIRST_EFFECT":
            _fail("V2_OWNER_PERMIT_ALREADY_CONSUMED")
    elif evidence["state"] != "ISSUED" or evidence["consumed_operation_id"] is not None:
        _fail("V2_OWNER_PERMIT_USAGE_UNKNOWN")


def _verify_current_bindings(permit, observed):
    _exact(observed, (*_BINDINGS, "safety", "forbidden_operation_ids"),
           "V2_OWNER_PERMIT_OBSERVATION_INVALID")
    for k in _BINDINGS:
        if permit[k] != observed[k]:
            _fail("V2_OWNER_PERMIT_" + k.upper() + "_CHANGED")
    forbidden = observed["forbidden_operation_ids"]
    if not isinstance(forbidden, list) or not all(isinstance(v, str) for v in forbidden):
        _fail("V2_OWNER_PERMIT_OBSERVATION_INVALID")
    if permit["operation"]["id"] in forbidden:
        _fail("V2_OWNER_PERMIT_OLD_OPERATION_REUSE")
    s = observed["safety"]
    _exact(s, ("old_readers_retired", "old_writers_retired", "history_intact",
               "blocked_source", "pending_clear", "effects_state", "revoked_or_contained"),
           "V2_OWNER_PERMIT_OBSERVATION_INVALID")
    if any(type(s[k]) is not bool for k in s if k != "effects_state"):
        _fail("V2_OWNER_PERMIT_OBSERVATION_INVALID")
    if s["revoked_or_contained"]:
        _fail("V2_OWNER_PERMIT_SOURCE_REVOKED_OR_CONTAINED")
    if not s["blocked_source"] or not s["pending_clear"] or not s["history_intact"]:
        _fail("V2_OWNER_PERMIT_SOURCE_NOT_ELIGIBLE")
    if not s["old_readers_retired"] or not s["old_writers_retired"]:
        _fail("V2_OWNER_PERMIT_OLD_COHORT_NOT_RETIRED")
    if s["effects_state"] != "NO_EFFECT_PROVEN":
        _fail("V2_OWNER_PERMIT_EFFECTS_NOT_PROVEN")


def verify_lab_permit(permit, verifier, observer, *, purpose="FIRST_EFFECT"):
    """Read-only LAB qualification. Never issues a grant or authorizes production.

    verifier must independently resolve a test issuance/confirmation witness;
    observer must independently read current bindings and source safety facts.
    No adapter is configured or trusted by a formal production entry.
    """
    permit = copy.deepcopy(validate_permit(permit))
    if permit["qualification"] != LAB_QUALIFIED:
        _fail("V2_OWNER_ISSUER_NOT_QUALIFIED")
    if purpose not in ("FIRST_EFFECT", "INSPECT"):
        _fail("V2_OWNER_PERMIT_PURPOSE_INVALID")
    try:
        before = verifier.inspect(permit)
    except OwnerPermitError:
        raise
    except Exception as exc:
        raise OwnerPermitError("V2_OWNER_PERMIT_VERIFICATION_UNKNOWN") from exc
    _verify_issuer_evidence(permit, before, purpose)
    try:
        observed = observer.snapshot()
    except Exception as exc:
        raise OwnerPermitError("V2_OWNER_PERMIT_OBSERVATION_UNKNOWN") from exc
    _verify_current_bindings(permit, observed)
    try:
        after = verifier.inspect(permit)
    except OwnerPermitError:
        raise
    except Exception as exc:
        raise OwnerPermitError("V2_OWNER_PERMIT_VERIFICATION_UNKNOWN") from exc
    _verify_issuer_evidence(permit, after, purpose)
    if (before["source_epoch"] != after["source_epoch"]
            or any(before[k] != after[k] for k in _WITNESS if k != "observed_at")):
        _fail("V2_OWNER_PERMIT_CHANGED_DURING_OBSERVATION")
    return {"status": "LAB_PERMIT_VERIFIED", "qualification": LAB_QUALIFIED,
            "issuer_ref": permit["issuer_ref"], "grant_id": permit["grant_id"],
            "operation_id": permit["operation"]["id"], "grant_digest": jcs_sha256_hex(permit),
            "effects": copy.deepcopy(permit["effects"]), "use_status": after["state"],
            "source_epoch": after["source_epoch"],
            "eligible_for_lab_consumption": purpose == "FIRST_EFFECT" and after["state"] == "ISSUED",
            "production_execution_authorized": False, "authority_issued": False,
            "effect_performed": False}


# MCA02: this ledger is an isolated integration mechanism, not a registered
# production issuer. A use row is evidence of consumption, NOT of control commit.
_SOURCE_LAB = ContextVar("explicit_source_only_lab_environment", default=None)
_SOURCE_LAB_FACTORY = object()


def _source_os_sid():
    """Actual process principal; independent of synthetic OS fixture adapters."""
    import win32api
    import win32security as security
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), security.TOKEN_QUERY)
    try:
        return security.ConvertSidToStringSid(security.GetTokenInformation(token, security.TokenUser)[0])
    finally:
        token.Close()


def _source_security(path):
    import win32security as security
    return security.ConvertSecurityDescriptorToStringSecurityDescriptor(
        security.GetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT, 7), 1, 7)


class _SourceLabEnvironment:
    """Source/root configuration for a newly allocated scratch tree, never authority.

    No production entry consults this object. It neither issues a permit nor
    constructs the qualified private-management context. Existing consumers keep
    their issuer, lock, CAS, unique-writer and operation checks.
    """
    def __init__(self, factory, parent, source_manifest, manifest_sha256):
        from . import windows_installation as windows
        from .installation import _plain_path
        if factory is not _SOURCE_LAB_FACTORY:
            _fail("SOURCE_LAB_FACTORY_REQUIRED")
        self.source = Path(__file__).resolve().parents[2]
        self.manifest = Path(source_manifest)
        parent = Path(parent)
        for path in (parent, self.manifest):
            if not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts:
                _fail("SOURCE_LAB_ABSOLUTE_LOCAL_INPUT_REQUIRED")
            _plain_path(path)
        raw = self.manifest.read_bytes()
        if (not isinstance(manifest_sha256, str) or not _SHA.fullmatch(manifest_sha256)
                or hashlib.sha256(raw).hexdigest() != manifest_sha256):
            _fail("SOURCE_LAB_MANIFEST_CHANGED")
        rows = json.loads(raw)
        if not isinstance(rows, list) or not rows:
            _fail("SOURCE_LAB_MANIFEST_INVALID")
        self._rows = {}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"path", "bytes", "sha256"}:
                _fail("SOURCE_LAB_MANIFEST_INVALID")
            name = row["path"]
            if (not isinstance(name, str) or name in self._rows or "\\" in name
                    or Path(name).is_absolute() or ".." in Path(name).parts or ".git" in Path(name).parts):
                _fail("SOURCE_LAB_MANIFEST_INVALID")
            file = self.source / name
            _plain_path(file)
            if type(row["bytes"]) is not int or file.stat().st_size != row["bytes"] or hashlib.sha256(file.read_bytes()).hexdigest() != row["sha256"]:
                _fail("SOURCE_LAB_SOURCE_CHANGED")
            self._rows[name] = row
        self._critical = tuple("console/console_runtime/" + name + ".py" for name in
            ("owner_forward_permit", "normal_owner_authority", "normal_target_handoff", "installation", "committed_upgrade"))
        if not set(self._critical) <= set(self._rows):
            _fail("SOURCE_LAB_MANIFEST_INCOMPLETE")
        self._manifest_sha256 = manifest_sha256
        self._pid, self._sid = os.getpid(), _source_os_sid()
        # Only create a fresh leaf. Never adopt an existing installation or repair
        # its ACL. The test supplier owns the parent and exact writable boundary.
        self._allocation_collisions = []
        for _attempt in range(32):
            self.root = parent / secrets.token_hex(2)
            if self.root.exists():
                self._allocation_collisions.append(self.root.name)
                continue
            if self.source.is_relative_to(self.root) or self.root.is_relative_to(self.source):
                _fail("SOURCE_LAB_ROOT_NOT_NEW")
            break
        else:
            _fail("SOURCE_LAB_ROOT_NOT_NEW")
        windows.protect_new_directory(self.root)
        self._identity = (self.root.stat().st_dev, self.root.stat().st_ino)
        self._security = _source_security(self.root)

    def validate(self, root, *, module_file=None):
        from .installation import _plain_path
        root = Path(root)
        if not root.is_absolute() or root.drive.startswith("\\\\") or ".." in root.parts:
            _fail("SOURCE_LAB_ROOT_OUTSIDE_BINDING")
        if root == self.root or not root.is_relative_to(self.root):
            _fail("SOURCE_LAB_ROOT_OUTSIDE_BINDING")
        _plain_path(root)
        actual = root.resolve()
        if actual == self.root or not actual.is_relative_to(self.root):
            _fail("SOURCE_LAB_ROOT_OUTSIDE_BINDING")
        if (os.getpid() != self._pid or _source_os_sid() != self._sid
                or (self.root.stat().st_dev, self.root.stat().st_ino) != self._identity
                or _source_security(self.root) != self._security):
            _fail("SOURCE_LAB_PHYSICAL_BINDING_CHANGED")
        if hashlib.sha256(self.manifest.read_bytes()).hexdigest() != self._manifest_sha256:
            _fail("SOURCE_LAB_MANIFEST_CHANGED")
        if module_file is not None and Path(module_file).resolve().parent != self.source / "console/console_runtime":
            _fail("SOURCE_LAB_CALLER_SOURCE_CHANGED")
        for name in self._critical:
            file = self.source / name
            _plain_path(file)
            row = self._rows[name]
            if file.stat().st_size != row["bytes"] or hashlib.sha256(file.read_bytes()).hexdigest() != row["sha256"]:
                _fail("SOURCE_LAB_SOURCE_CHANGED")
        return actual

    @contextmanager
    def activate(self):
        token = _SOURCE_LAB.set(self)
        try:
            yield self
        finally:
            _SOURCE_LAB.reset(token)


def create_source_lab_environment(parent, source_manifest, manifest_sha256):
    """Allocate a new private source-test root; returns no Owner/production grant."""
    return _SourceLabEnvironment(_SOURCE_LAB_FACTORY, parent, source_manifest, manifest_sha256)


def source_lab_environment():
    return _SOURCE_LAB.get()


class NormalLabOperationLedger:
    def __init__(self, control_root, *, read_only=False, lab_environment=None):
        import sqlite3
        from .installation import _plain_path
        _plain_path(Path(control_root))
        self.root = Path(control_root).resolve()
        self.lab_environment = lab_environment or source_lab_environment()
        if self.lab_environment is not None:
            if type(self.lab_environment) is not _SourceLabEnvironment:
                _fail("SOURCE_LAB_FACTORY_REQUIRED")
            self.lab_environment.validate(self.root, module_file=__file__)
        else:
            lab = Path("C:/Users/Administrator/EMH-G14-Qualified-20261007/MCA03/repair/runs").resolve()
            if self.root == lab or not self.root.is_relative_to(lab):
                _fail("NORMAL_OWNER_LAB_ROOT_REQUIRED")
        _plain_path(self.root)
        self.path = self.root / "normal-owner-use.sqlite"
        if self.path.exists():
            _plain_path(self.path)
        self.read_only = read_only
        self.db = sqlite3.connect(self.path.as_uri() + "?mode=ro" if read_only else str(self.path),
                                  uri=read_only, isolation_level=None, timeout=5)
        if not read_only:
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("CREATE TABLE IF NOT EXISTS uses "
                            "(grant_id TEXT PRIMARY KEY, operation_id TEXT UNIQUE NOT NULL, binding TEXT NOT NULL)")

    def close(self):
        self.db.close()

    def _identity(self):
        from .installation import _plain_path
        _plain_path(self.root)
        if self.lab_environment is not None:
            self.lab_environment.validate(self.root, module_file=__file__)
        s = self.root.stat()
        return {"device": str(s.st_dev), "file_id": str(s.st_ino)}

    def _request(self, request):
        from .installation import _plain_path
        value = validate_normal_production_intent(request)
        if value["qualification"] != LAB_QUALIFIED:
            _fail("V2_OWNER_ISSUER_NOT_QUALIFIED")
        _plain_path(Path(value["installation"]["control_root"]))
        if (Path(value["installation"]["control_root"]).resolve() != self.root
                or value["installation"]["physical_identity"] != self._identity()):
            _fail("NORMAL_OWNER_INSTALLATION_CHANGED")
        if "RESERVE_SOURCE" not in value["effects"]:
            _fail("NORMAL_OWNER_RESERVE_NOT_GRANTED")
        return value

    def prepare(self, request, verifier, observer, *, before_sha, after_bytes, card_digest):
        """Durably consume once, before the sole writer commits its own image.

        This does not publish control. On any later failure the use stays burned;
        only readback can classify the control effect. There is no write retry API.
        """
        import hashlib
        if self.read_only:
            _fail("NORMAL_OWNER_INSPECT_ONLY")
        request = self._request(request)
        if before_sha != request["source"]["control_sha256"]:
            _fail("NORMAL_OWNER_CONTROL_RAW_CHANGED")
        if not isinstance(card_digest, str) or not _SHA.fullmatch(card_digest):
            _fail("NORMAL_OWNER_CARD_DIGEST_INVALID")
        after = json.loads(after_bytes)
        if ((after.get("pending") or {}).get("id") != request["operation"]["id"]
                or (after.get("pending") or {}).get("kind") != "stop"
                or (after.get("guard") or {}).get("mode") != "WRITE_BLOCKED"):
            _fail("NORMAL_OWNER_RESERVATION_IMAGE_INVALID")
        binding = {"request": request, "grant_digest": jcs_sha256_hex(request),
                   "card_digest": card_digest, "before_sha256": before_sha,
                   "after_sha256": hashlib.sha256(after_bytes).hexdigest(),
                   "intent": "V2_NORMAL_UPGRADE_RESERVE"}
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.db.execute("SELECT 1 FROM uses WHERE grant_id=? OR operation_id=?",
                               (request["grant_id"], request["operation"]["id"])).fetchone():
                _fail("NORMAL_OWNER_USE_ALREADY_REGISTERED_INSPECT_ONLY")
            result = verify_normal_lab_admission(request, verifier, observer)
            if not result["eligible_for_lab_consumption"]:
                _fail("NORMAL_OWNER_NOT_ELIGIBLE")
            self.db.execute("INSERT INTO uses VALUES (?,?,?)", (request["grant_id"],
                request["operation"]["id"], json.dumps(binding, sort_keys=True, separators=(",", ":"))))
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        return binding

    def inspect(self, request, observe_raw):
        """Read-only classification; observe_raw must be the held-lock control reader.

        Interface tests can supply synthetic bytes, which is not product evidence.
        Missing/changed/ambiguous observations never give retry authority.
        """
        import hashlib
        request = self._request(request)
        row = self.db.execute("SELECT binding FROM uses WHERE grant_id=? OR operation_id=?",
                              (request["grant_id"], request["operation"]["id"])).fetchall()
        status = "UNKNOWN"
        registered = bool(row)
        try:
            first, second = observe_raw(), observe_raw()
            if not isinstance(first, bytes) or first != second:
                raise ValueError("UNSTABLE_CONTROL_OBSERVATION")
            digest = hashlib.sha256(first).hexdigest()
            if not row and digest == request["source"]["control_sha256"]:
                status = "NO_EFFECT_PROVEN"
            elif len(row) == 1:
                binding = json.loads(row[0][0])
                if binding["request"] != request or binding["grant_digest"] != jcs_sha256_hex(request):
                    raise ValueError("USE_BINDING_CHANGED")
                if digest == binding["before_sha256"]:
                    status = "NO_EFFECT_PROVEN"
                elif digest == binding["after_sha256"]:
                    status = "KNOWN_COMMITTED"
        except (ValueError, KeyError, TypeError, OSError):
            status = "UNKNOWN"
        return {"effect_status": status, "use_registered": registered,
                "operation_id": request["operation"]["id"], "retry_write_authorized": False,
                "production_execution_authorized": False, "authority_issued": False,
                "effect_performed": False}


def reject_production_request(request):
    """Fail before private-carrier launch, control publication or external effects."""
    _exact(request, ("schema", "permit"), "V2_OWNER_FORWARD_REQUEST_INVALID")
    if request["schema"] != REQUEST_SCHEMA:
        _fail("V2_OWNER_FORWARD_REQUEST_INVALID")
    permit = validate_permit(request["permit"])
    if permit["qualification"] == LAB_QUALIFIED:
        _fail("LAB_QUALIFIED_PERMIT_NOT_PRODUCTION_AUTHORITY")
    # No production producer/profile has been admitted by this package.
    _fail("V2_OWNER_ISSUER_NOT_QUALIFIED")


# A NORMAL source is not the lost-operation A2 recovery domain above. These
# interfaces describe a proposed production request, never an issued grant.
NORMAL_REQUEST_SCHEMA = "EMH_NORMAL_E821_OWNER_REQUEST_V1"
NORMAL_OPERATION_KIND = "NORMAL_E821_MANAGEMENT_HANDOFF"
NORMAL_EFFECTS = frozenset(("RESERVE_SOURCE", "RETIRE_SOURCE_ROLES", "BIND_TARGET",
                            "MANAGE_TARGET_TASKS", "ADMIT_NEW_FIRST_WRITE", "FINALIZE_UPGRADE"))


def validate_normal_production_intent(request):
    """Pure envelope validation. Returns a copy, not authority or eligibility."""
    _exact(request, ("schema", "qualification", "issuer_ref", "grant_id", "owner",
                     "installation", "source", "target", "management", "operation",
                     "effects", "validity", "first_request"), "NORMAL_OWNER_REQUEST_INVALID")
    if (request["schema"] != NORMAL_REQUEST_SCHEMA
            or request["qualification"] not in (LAB_QUALIFIED, PRODUCTION_QUALIFIED)
            or not _text(request["issuer_ref"])
            or not isinstance(request["grant_id"], str) or not _ID.fullmatch(request["grant_id"])):
        _fail("NORMAL_OWNER_REQUEST_INVALID")
    _exact(request["owner"], ("identity", "approval_ref"))
    if not all(_text(v) for v in request["owner"].values()):
        _fail("V2_OWNER_PERMIT_OWNER_INVALID")
    inst = request["installation"]
    _exact(inst, ("control_root", "physical_identity"))
    if not _text(inst["control_root"]) or not Path(inst["control_root"]).is_absolute():
        _fail("V2_OWNER_PERMIT_INSTALLATION_INVALID")
    _identity(inst["physical_identity"])
    source = request["source"]
    _exact(source, ("control_sha256", "artifact", "mode", "pending", "operation_id"))
    if (not isinstance(source["control_sha256"], str) or not _SHA.fullmatch(source["control_sha256"])
            or source["mode"] != "V2_WRITABLE" or source["pending"] is not None
            or source["operation_id"] is not None):
        _fail("NORMAL_OWNER_SOURCE_NOT_SUPPORTED")
    _artifact(source["artifact"])
    _artifact(request["target"])
    # Binding a proposal to the fixed target does not establish carrier trust.
    from .normal_target_handoff import TARGET
    if (any(request["target"][k] != TARGET[k] for k in ("archive_sha256", "manifest_sha256"))
            or request["target"]["release_order"] != 6
            or source["artifact"]["release_order"] >= request["target"]["release_order"]):
        _fail("NORMAL_OWNER_FIXED_TARGET_CHANGED")
    m = request["management"]
    _exact(m, ("archive_sha256", "manifest_sha256", "descriptor_sha256",
               "source_commit", "source_tree", "qualification_ref", "verifier_ref"))
    for k in ("archive_sha256", "manifest_sha256", "descriptor_sha256"):
        if not isinstance(m[k], str) or not _SHA.fullmatch(m[k]):
            _fail("NORMAL_OWNER_MANAGEMENT_INVALID")
    if (any(not isinstance(m[k], str) or not re.fullmatch(r"[a-f0-9]{40}", m[k])
            for k in ("source_commit", "source_tree"))
            or not _text(m["qualification_ref"]) or not _text(m["verifier_ref"])
            or m["archive_sha256"] == request["target"]["archive_sha256"]):
        _fail("NORMAL_OWNER_MANAGEMENT_INVALID")
    op = request["operation"]
    _exact(op, ("id", "kind"))
    if (not isinstance(op["id"], str) or not _ID.fullmatch(op["id"])
            or op["kind"] != NORMAL_OPERATION_KIND):
        _fail("NORMAL_OWNER_NEW_OPERATION_REQUIRED")
    effects = request["effects"]
    if (not isinstance(effects, list) or not effects
            or any(not isinstance(v, str) for v in effects)
            or effects != sorted(set(effects)) or not set(effects) <= NORMAL_EFFECTS):
        _fail("V2_OWNER_PERMIT_EFFECTS_INVALID")
    v = request["validity"]
    _exact(v, ("not_before", "expires_at"))
    if (any(type(x) is not int for x in v.values())
            or not 0 < v["expires_at"] - v["not_before"] <= 3600):
        _fail("V2_OWNER_PERMIT_VALIDITY_INVALID")
    first = request["first_request"]
    _exact(first, ("receipt_id", "request_fingerprint"))
    if (not _text(first["receipt_id"]) or not first["receipt_id"].startswith("EFR-")
            or not isinstance(first["request_fingerprint"], str)
            or not _SHA.fullmatch(first["request_fingerprint"])):
        _fail("NORMAL_OWNER_FIRST_REQUEST_INVALID")
    if len(json.dumps(request, allow_nan=False).encode("utf-8")) > 16384:
        _fail("V2_OWNER_PERMIT_TOO_LARGE")
    return copy.deepcopy(request)


def verify_production_permit(request, *, manager=None):
    """No trusted producer/backend is installed. Never trust caller witnesses."""
    if isinstance(request, dict) and request.get("schema") == "EMH_PERSONAL_LOCAL_TASK_REQUEST_V1":
        if manager is None:
            _fail("V2_OWNER_ISSUER_NOT_QUALIFIED")
        from . import normal_owner_authority as personal
        return personal.request(manager, request, "verify")
    request = validate_normal_production_intent(request)
    if request["qualification"] == LAB_QUALIFIED:
        _fail("LAB_QUALIFIED_PERMIT_NOT_PRODUCTION_AUTHORITY")
    _fail("V2_OWNER_ISSUER_NOT_QUALIFIED")


def issue_production_permit(request):
    """No local flags, callbacks or claimed Owner can issue a production grant."""
    return verify_production_permit(request)


def consume_production_permit(request, *, manager=None):
    """Closed before any use registration or control write; no in-memory ticket."""
    if isinstance(request, dict) and request.get("schema") == "EMH_PERSONAL_LOCAL_TASK_REQUEST_V1" and manager is not None:
        from . import normal_owner_authority as personal
        return personal.request(manager, request, "consume")
    return verify_production_permit(request, manager=manager)


def inspect_production_permit(request, *, manager=None):
    """Personal local inspection reads the durable task; general production stays closed."""
    if isinstance(request, dict) and request.get("schema") == "EMH_PERSONAL_LOCAL_TASK_REQUEST_V1" and manager is not None:
        from . import normal_owner_authority as personal
        return personal.request(manager, request, "inspect")
    return verify_production_permit(request, manager=manager)


def verify_normal_lab_admission(request, verifier, observer, *, purpose="FIRST_EFFECT"):
    """Exercise the NORMAL issuer/current-state interface without production trust.

    Adapters belong to an explicitly synthetic test environment. The consumer
    must hold its durable operation transaction while verifying and registering
    use. This observation is neither a durable ticket nor an effect authorization.
    Existing A2 issuer-witness rules are reused; its blocked-source rule is not.
    """
    request = validate_normal_production_intent(request)
    if request["qualification"] != LAB_QUALIFIED:
        _fail("V2_OWNER_ISSUER_NOT_QUALIFIED")
    if purpose not in ("FIRST_EFFECT", "INSPECT"):
        _fail("V2_OWNER_PERMIT_PURPOSE_INVALID")
    bindings = (*_BINDINGS, "management", "first_request")

    def observation():
        try:
            value = copy.deepcopy(observer.snapshot())
        except Exception as exc:
            raise OwnerPermitError("V2_OWNER_PERMIT_OBSERVATION_UNKNOWN") from exc
        _exact(value, (*bindings, "safety", "source_epoch"), "NORMAL_OWNER_OBSERVATION_INVALID")
        for key in bindings:
            if value[key] != request[key]:
                _fail("NORMAL_OWNER_" + key.upper() + "_CHANGED")
        safety = value["safety"]
        _exact(safety, ("history_intact", "old_writers_fenced", "revoked_or_contained",
                        "effects_state"), "NORMAL_OWNER_OBSERVATION_INVALID")
        if any(type(safety[k]) is not bool for k in safety if k != "effects_state"):
            _fail("NORMAL_OWNER_OBSERVATION_INVALID")
        if (type(value["source_epoch"]) is not int or value["source_epoch"] < 0
                or not safety["history_intact"] or not safety["old_writers_fenced"]
                or safety["revoked_or_contained"] or safety["effects_state"] != "NO_EFFECT_PROVEN"):
            _fail("NORMAL_OWNER_SOURCE_SAFETY_NOT_PROVEN")
        return value

    def witness():
        try:
            value = copy.deepcopy(verifier.inspect(request))
        except OwnerPermitError:
            raise
        except Exception as exc:
            raise OwnerPermitError("V2_OWNER_PERMIT_VERIFICATION_UNKNOWN") from exc
        _verify_issuer_evidence(request, value, purpose)
        return value

    before = witness()
    current = observation()
    after = witness()
    current_after = observation()
    if (current != current_after
            or any(before[k] != after[k] for k in _WITNESS if k != "observed_at")):
        _fail("V2_OWNER_PERMIT_CHANGED_DURING_OBSERVATION")
    return {"status": "NORMAL_LAB_ADMISSION_OBSERVED", "qualification": LAB_QUALIFIED,
            "grant_id": request["grant_id"], "grant_digest": jcs_sha256_hex(request),
            "operation_id": request["operation"]["id"], "source_epoch": after["source_epoch"],
            "use_status": after["state"],
            "eligible_for_lab_consumption": purpose == "FIRST_EFFECT" and after["state"] == "ISSUED",
            "production_execution_authorized": False, "authority_issued": False,
            "effect_performed": False}
