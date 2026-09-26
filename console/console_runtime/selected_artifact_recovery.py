"""Narrow, V1-only selected-artifact extra-closure recovery contracts.

The installation control record is the sole operation store.  The functions in
this module are pure unless explicitly named as an observation/action; callers
must not infer deletion authority from a plan or from a Candidate alone.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from runtime.jcs import canonical_json
from . import artifact_verification as artifacts
from . import windows_installation as windows


KIND = "SELECTED_ARTIFACT_EXTRA_CLOSURE_RECOVERY_V1"
PENDING_SCHEMA = "SELECTED_ARTIFACT_EXTRA_CLOSURE_RECOVERY_PENDING_V1"
PLAN_SCHEMA = "SELECTED_ARTIFACT_EXTRA_CLOSURE_RECOVERY_PLAN_V1"
EXTRA_SET_SCHEMA = "SELECTED_ARTIFACT_EXTRA_SET_V1"
APPROVAL_SCHEMA = "SELECTED_ARTIFACT_EXTRA_CLOSURE_RECOVERY_APPROVAL_V1"
APPROVAL_ACTION = "APPROVE_SELECTED_ARTIFACT_EXTRA_CLOSURE_RECOVERY_V1"
APPROVAL_EXECUTE_TTL_SECONDS = 3600
STATES = frozenset(("APPROVED", "EXECUTING", "VERIFYING",
                    "COMPLETED_AUDIT_PENDING", "BLOCKED"))
PROGRESS_STATES = frozenset(("NOT_STARTED", "DELETE_ARMED", "DELETED"))
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_DECIMAL = re.compile(r"(?:0|[1-9][0-9]*)\Z")
_SIGNED_DECIMAL = re.compile(r"(?:0|-[1-9][0-9]*|[1-9][0-9]*)\Z")


class RecoveryContractError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def canonical_bytes(value):
    return canonical_json(value).encode("utf-8")


def parse_canonical(raw):
    """Accept only the exact canonical JCS byte image and no duplicate keys."""
    if not isinstance(raw, bytes) or len(raw) > 128 * 1024:
        raise RecoveryContractError("RECOVERY_PLAN_INVALID")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise RecoveryContractError("RECOVERY_PLAN_DUPLICATE_KEY")
            result[key] = value
        return result
    try:
        value = json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=unique)
        if canonical_bytes(value) != raw:
            raise RecoveryContractError("RECOVERY_PLAN_NOT_CANONICAL")
    except (ValueError, UnicodeError, TypeError) as exc:
        if isinstance(exc, RecoveryContractError):
            raise
        raise RecoveryContractError("RECOVERY_PLAN_INVALID") from exc
    return value


def _valid_digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _require_digest(value):
    if not _valid_digest(value):
        raise RecoveryContractError("RECOVERY_DIGEST_INVALID")


def decimal_identity(raw):
    """Serialize Windows 64-bit IDs as canonical decimal strings, never JSON numbers."""
    if not isinstance(raw, dict) or set(raw) != {"volume", "file_index", "usn"}:
        raise RecoveryContractError("RECOVERY_PHYSICAL_IDENTITY_INVALID")
    if (any(type(raw[key]) is not int for key in raw)
            or raw["volume"] < 0 or raw["file_index"] < 0):
        raise RecoveryContractError("RECOVERY_PHYSICAL_IDENTITY_INVALID")
    return {key: str(raw[key]) for key in ("volume", "file_index", "usn")}


def validate_identity(value):
    if (not isinstance(value, dict) or set(value) != {"volume", "file_index", "usn"}
            or not all(type(value[key]) is str for key in value)
            or not _DECIMAL.fullmatch(value["volume"])
            or not _DECIMAL.fullmatch(value["file_index"])
            or not _SIGNED_DECIMAL.fullmatch(value["usn"])):
        raise RecoveryContractError("RECOVERY_PHYSICAL_IDENTITY_INVALID")
    return value


def canonical_extra_path(path):
    if not isinstance(path, str) or not path or "\x00" in path or ":" in path:
        raise RecoveryContractError("RECOVERY_EXTRA_PATH_INVALID")
    path = path.replace("\\", "/")
    if path.startswith("/") or PurePosixPath(path).is_absolute():
        raise RecoveryContractError("RECOVERY_EXTRA_PATH_INVALID")
    pieces = path.split("/")
    if (any(not part or part in (".", "..") or part.endswith((" ", "."))
            or any(ord(ch) < 32 or ch in '<>"|?*' for ch in part)
            for part in pieces) or len(pieces) < 2
            or "__pycache__" not in pieces[:-1]
            or not pieces[-1].endswith(".pyc")):
        raise RecoveryContractError("RECOVERY_EXTRA_PATH_INVALID")
    try:
        artifacts.member_name(path)
    except artifacts.ArtifactVerificationError as exc:
        raise RecoveryContractError("RECOVERY_EXTRA_PATH_INVALID") from exc
    normalized = "/".join(unicodedata.normalize("NFC", part) for part in pieces)
    if normalized != path:
        raise RecoveryContractError("RECOVERY_EXTRA_PATH_NONCANONICAL")
    return normalized


def validate_extra_set(value, *, allow_empty=False):
    if (not isinstance(value, dict) or set(value) != {"schema", "entries"}
            or value["schema"] != EXTRA_SET_SCHEMA
            or not isinstance(value["entries"], list)
            or (not allow_empty and not value["entries"])):
        raise RecoveryContractError("RECOVERY_EXTRA_SET_INVALID")
    previous = None
    aliases = set()
    for entry in value["entries"]:
        if (not isinstance(entry, dict)
                or set(entry) != {"path", "size", "sha256", "identity"}
                or type(entry["size"]) is not int or entry["size"] < 0):
            raise RecoveryContractError("RECOVERY_EXTRA_SET_INVALID")
        path = canonical_extra_path(entry["path"])
        _require_digest(entry["sha256"])
        validate_identity(entry["identity"])
        alias = path.casefold()
        key = alias.encode("utf-8")
        if alias in aliases or (previous is not None and key <= previous):
            raise RecoveryContractError("RECOVERY_EXTRA_SET_COLLISION_OR_ORDER")
        previous = key
        aliases.add(alias)
    return value


def extra_set_digest(value, *, allow_empty=False):
    validate_extra_set(value, allow_empty=allow_empty)
    return digest(canonical_bytes(value))


def legacy_evidence_digest(entries):
    raw = "".join("%s|%d|%s\n" % (row["path"], row["size"], row["sha256"])
                  for row in sorted(entries,
                                    key=lambda item: item["path"].encode("utf-8"))).encode("utf-8")
    return digest(raw)


def carrier_identity(carrier):
    """Path-free exact identity over archive, manifest, source and physical root."""
    return digest(canonical_bytes({key: carrier[key] for key in (
        "archive_sha256", "manifest_sha256", "source_commit", "source_tree",
        "root_identity")}))


def _exact(value, keys, code):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise RecoveryContractError(code)


def validate_plan(plan):
    _exact(plan, ("schema", "control_sha256", "selection_id", "selected",
                  "carrier", "gateway", "extra_set", "extra_set_digest",
                  "legacy_evidence_digest", "allowed_mutation"), "RECOVERY_PLAN_INVALID")
    if plan["schema"] != PLAN_SCHEMA or plan["allowed_mutation"] != "UNLISTED_PYC_ONLY":
        raise RecoveryContractError("RECOVERY_PLAN_INVALID")
    _require_digest(plan["control_sha256"])
    _require_digest(plan["extra_set_digest"])
    _require_digest(plan["legacy_evidence_digest"])
    if not isinstance(plan["selection_id"], str) or not plan["selection_id"]:
        raise RecoveryContractError("RECOVERY_PLAN_INVALID")
    _exact(plan["selected"], ("archive_sha256", "manifest_sha256",
                              "root_identity", "source_commit", "source_tree",
                              "manifest_good_digest", "listed_count"),
           "RECOVERY_SELECTED_BINDING_INVALID")
    for key in ("archive_sha256", "manifest_sha256", "manifest_good_digest"):
        _require_digest(plan["selected"][key])
    validate_identity(plan["selected"]["root_identity"])
    if (type(plan["selected"]["listed_count"]) is not int
            or plan["selected"]["listed_count"] < 1
            or not all(isinstance(plan["selected"][key], str)
                       and re.fullmatch(r"[0-9a-f]{40}", plan["selected"][key])
                       for key in ("source_commit", "source_tree"))):
        raise RecoveryContractError("RECOVERY_SELECTED_BINDING_INVALID")
    _exact(plan["carrier"], ("archive_sha256", "manifest_sha256",
                             "source_commit", "source_tree", "root_identity",
                             "exact_artifact_identity"), "RECOVERY_CARRIER_BINDING_INVALID")
    for key in ("archive_sha256", "manifest_sha256", "exact_artifact_identity"):
        _require_digest(plan["carrier"][key])
    validate_identity(plan["carrier"]["root_identity"])
    if not all(isinstance(plan["carrier"][key], str)
               and re.fullmatch(r"[0-9a-f]{40}", plan["carrier"][key])
               for key in ("source_commit", "source_tree")):
        raise RecoveryContractError("RECOVERY_CARRIER_BINDING_INVALID")
    if plan["carrier"]["exact_artifact_identity"] != carrier_identity(plan["carrier"]):
        raise RecoveryContractError("RECOVERY_CARRIER_BINDING_INVALID")
    _exact(plan["gateway"], ("pid", "creation_identity", "task_identity",
                             "executable_sha256", "incarnation"),
           "RECOVERY_GATEWAY_BINDING_INVALID")
    if (type(plan["gateway"]["pid"]) is not int or plan["gateway"]["pid"] < 1
            or not all(isinstance(plan["gateway"][key], str) and plan["gateway"][key]
                       for key in ("creation_identity", "task_identity", "incarnation"))
            or not _DECIMAL.fullmatch(plan["gateway"]["creation_identity"])):
        raise RecoveryContractError("RECOVERY_GATEWAY_BINDING_INVALID")
    _require_digest(plan["gateway"]["executable_sha256"])
    validate_extra_set(plan["extra_set"])
    if plan["extra_set_digest"] != extra_set_digest(plan["extra_set"]):
        raise RecoveryContractError("RECOVERY_EXTRA_SET_DIGEST_MISMATCH")
    if plan["legacy_evidence_digest"] != legacy_evidence_digest(
            plan["extra_set"]["entries"]):
        raise RecoveryContractError("RECOVERY_LEGACY_EVIDENCE_DIGEST_MISMATCH")
    return plan


def plan_digest(plan):
    validate_plan(plan)
    return digest(canonical_bytes(plan))


def approval_payload(plan, plan_sha256):
    validate_plan(plan)
    if plan_sha256 != plan_digest(plan):
        raise RecoveryContractError("RECOVERY_PLAN_DIGEST_MISMATCH")
    return {
        "schema": APPROVAL_SCHEMA, "operation_kind": APPROVAL_ACTION,
        "selected": {
            "selection_control_sha256": plan["control_sha256"],
            "artifact_archive_sha256": plan["selected"]["archive_sha256"],
            "manifest_sha256": plan["selected"]["manifest_sha256"],
            "artifact_physical_identity": {
                "volume_identity": plan["selected"]["root_identity"]["volume"],
                "file_or_directory_identity": plan["selected"]["root_identity"]["file_index"],
                "native_change_identity_if_supported": plan["selected"]["root_identity"]["usn"],
            },
        },
        "extras": {"exact_set_digest": plan["extra_set_digest"]},
        "carrier": {"exact_artifact_identity": plan["carrier"]["exact_artifact_identity"]},
        "plan_digest": plan_sha256,
    }


def validate_pending(pending, record):
    _exact(pending, ("kind", "schema_version", "id", "state", "prior_state",
                     "plan", "plan_digest", "approval", "progress", "closure",
                     "audit", "blocker"), "RECOVERY_PENDING_INVALID")
    if (pending["kind"] != KIND or pending["schema_version"] != PENDING_SCHEMA
            or record.get("version") != "EMH_INSTALLATION_SELECTION_V1"
            or not isinstance(record.get("current"), dict)
            or "migration" in record
            or not isinstance(pending["id"], str)
            or not re.fullmatch(r"[0-9a-f]{32}", pending["id"])
            or type(pending["state"]) is not str or pending["state"] not in STATES):
        raise RecoveryContractError("RECOVERY_PENDING_INVALID")
    validate_plan(pending["plan"])
    current_artifact = record["current"].get("artifact")
    if not isinstance(current_artifact, dict):
        raise RecoveryContractError("RECOVERY_PENDING_BINDING_INVALID")
    if (not _valid_digest(pending["plan_digest"])
            or pending["plan_digest"] != plan_digest(pending["plan"])
            or pending["plan"]["selection_id"]
            != record["current"].get("selection_id")
            or pending["plan"]["selected"]["archive_sha256"]
            != current_artifact.get("archive_sha256")
            or pending["plan"]["selected"]["manifest_sha256"]
            != current_artifact.get("manifest_sha256")):
        raise RecoveryContractError("RECOVERY_PENDING_BINDING_INVALID")
    _exact(pending["approval"], ("payload_digest", "candidate_id",
                                 "candidate_digest", "review_packet_digest",
                                 "canonical_revision", "approved_by"),
           "RECOVERY_APPROVAL_BINDING_INVALID")
    for key in ("payload_digest", "candidate_digest", "review_packet_digest"):
        _require_digest(pending["approval"][key])
    if (pending["approval"]["payload_digest"]
            != digest(canonical_bytes(approval_payload(
                pending["plan"], pending["plan_digest"])))
            or not all(isinstance(pending["approval"][key], str)
                       and pending["approval"][key]
                       for key in ("candidate_id", "canonical_revision", "approved_by"))
            or pending["approval"]["approved_by"] == "EMH_MACHINE_CONTRACT"):
        raise RecoveryContractError("RECOVERY_APPROVAL_BINDING_INVALID")
    progress = pending["progress"]
    if (not isinstance(progress, list)
            or len(progress) != len(pending["plan"]["extra_set"]["entries"])):
        raise RecoveryContractError("RECOVERY_PROGRESS_INVALID")
    for row in progress:
        _exact(row, ("state", "armed_control_sha256", "absent_control_sha256"),
               "RECOVERY_PROGRESS_INVALID")
        if row["state"] not in PROGRESS_STATES:
            raise RecoveryContractError("RECOVERY_PROGRESS_INVALID")
        if row["state"] == "NOT_STARTED" and (row["armed_control_sha256"] is not None
                                               or row["absent_control_sha256"] is not None):
            raise RecoveryContractError("RECOVERY_PROGRESS_INVALID")
        if row["state"] in ("DELETE_ARMED", "DELETED"):
            _require_digest(row["armed_control_sha256"])
        if row["state"] == "DELETE_ARMED" and row["absent_control_sha256"] is not None:
            raise RecoveryContractError("RECOVERY_PROGRESS_INVALID")
        if row["state"] == "DELETED":
            _require_digest(row["absent_control_sha256"])
    if pending["state"] == "APPROVED" and any(
            row["state"] != "NOT_STARTED" for row in progress):
        raise RecoveryContractError("RECOVERY_PROGRESS_INVALID")
    if pending["state"] in ("VERIFYING", "COMPLETED_AUDIT_PENDING") and any(
            row["state"] != "DELETED" for row in progress):
        raise RecoveryContractError("RECOVERY_PROGRESS_INVALID")
    if pending["state"] == "BLOCKED":
        if (pending["prior_state"] not in ("APPROVED", "EXECUTING", "VERIFYING")
                or not isinstance(pending["blocker"], str) or not pending["blocker"]):
            raise RecoveryContractError("RECOVERY_PENDING_INVALID")
    elif pending["prior_state"] is not None or pending["blocker"] is not None:
        raise RecoveryContractError("RECOVERY_PENDING_INVALID")
    closure = pending["closure"]
    if pending["state"] == "COMPLETED_AUDIT_PENDING":
        _exact(closure, ("result", "manifest_sha256", "control_sha256"),
               "RECOVERY_CLOSURE_PROOF_INVALID")
        if (closure["result"] != "PASS"
                or closure["manifest_sha256"] != pending["plan"]["selected"]["manifest_sha256"]):
            raise RecoveryContractError("RECOVERY_CLOSURE_PROOF_INVALID")
        _require_digest(closure["control_sha256"])
    elif closure is not None:
        raise RecoveryContractError("RECOVERY_CLOSURE_PROOF_INVALID")
    if pending["audit"] is not None:
        _exact(pending["audit"], ("receipt", "candidate", "canonical_revision"),
               "RECOVERY_AUDIT_PROOF_INVALID")
        if (pending["state"] != "COMPLETED_AUDIT_PENDING" or not all(
                isinstance(value, str) and value for value in pending["audit"].values())):
            raise RecoveryContractError("RECOVERY_AUDIT_PROOF_INVALID")
    return pending


def validate_transition(intent_name, before, after):
    """Deep /pending gate; the C4 field atom alone does not grant mutation."""
    name = intent_name.rsplit("_", 1)[-1]
    if name == "OPEN":
        if before is not None or after is None or after["state"] != "APPROVED":
            raise RecoveryContractError("RECOVERY_TRANSITION_INVALID")
        return
    if before is None or before.get("kind") != KIND:
        raise RecoveryContractError("RECOVERY_TRANSITION_INVALID")
    if name == "CLEAR":
        if (after is not None or before["state"] != "COMPLETED_AUDIT_PENDING"
                or before["audit"] is None):
            raise RecoveryContractError("RECOVERY_TRANSITION_INVALID")
        return
    if name != "ADVANCE" or after is None or after.get("kind") != KIND:
        raise RecoveryContractError("RECOVERY_TRANSITION_INVALID")
    immutable = ("kind", "schema_version", "id", "plan", "plan_digest", "approval")
    if any(before[key] != after[key] for key in immutable):
        raise RecoveryContractError("RECOVERY_OPERATION_BINDING_CHANGED")
    differences = [i for i, (left, right) in enumerate(zip(before["progress"],
                                                            after["progress"])) if left != right]
    if len(before["progress"]) != len(after["progress"]) or len(differences) > 1:
        raise RecoveryContractError("RECOVERY_PROGRESS_TRANSITION_INVALID")
    if differences:
        index = differences[0]
        left, right = before["progress"][index], after["progress"][index]
        if (before["state"] != "EXECUTING" or after["state"] != "EXECUTING"
                or (left["state"], right["state"]) not in (
                    ("NOT_STARTED", "DELETE_ARMED"), ("DELETE_ARMED", "DELETED"))
                or before["closure"] != after["closure"]
                or before["audit"] != after["audit"]
                or before["blocker"] != after["blocker"]
                or before["prior_state"] != after["prior_state"]):
            raise RecoveryContractError("RECOVERY_PROGRESS_TRANSITION_INVALID")
        if left["state"] == "NOT_STARTED":
            if (right["absent_control_sha256"] is not None
                    or right["armed_control_sha256"] is None):
                raise RecoveryContractError("RECOVERY_PROGRESS_TRANSITION_INVALID")
        elif (right["armed_control_sha256"] != left["armed_control_sha256"]
              or right["absent_control_sha256"] is None):
            raise RecoveryContractError("RECOVERY_PROGRESS_TRANSITION_INVALID")
        return
    old, new = before["state"], after["state"]
    if old == "APPROVED" and new == "EXECUTING":
        pass
    elif old == "EXECUTING" and new == "VERIFYING" and all(
            row["state"] == "DELETED" for row in after["progress"]):
        pass
    elif old == "VERIFYING" and new == "COMPLETED_AUDIT_PENDING" and after["closure"]:
        pass
    elif old in ("APPROVED", "EXECUTING", "VERIFYING") and new == "BLOCKED" \
            and after["prior_state"] == old:
        pass
    elif old == "BLOCKED" and new == before["prior_state"]:
        pass
    elif old == "COMPLETED_AUDIT_PENDING" and new == old \
            and before["audit"] is None and after["audit"] is not None:
        pass
    else:
        raise RecoveryContractError("RECOVERY_TRANSITION_INVALID")
    mutable = {"state", "prior_state", "closure", "audit", "blocker"}
    if any(before[key] != after[key] for key in before if key not in mutable | {"progress"}):
        raise RecoveryContractError("RECOVERY_TRANSITION_INVALID")
    if (old, new) != ("VERIFYING", "COMPLETED_AUDIT_PENDING") \
            and before["closure"] != after["closure"]:
        raise RecoveryContractError("RECOVERY_TRANSITION_INVALID")
    if (old, new) != ("COMPLETED_AUDIT_PENDING", "COMPLETED_AUDIT_PENDING") \
            and before["audit"] != after["audit"]:
        raise RecoveryContractError("RECOVERY_TRANSITION_INVALID")


def _inside(path, root):
    try:
        # zipimport reports virtual members such as python311.zip/os.py.  The
        # qualified zip itself is checked by the official artifact verifier.
        Path(path).resolve(strict=False).relative_to(Path(root).resolve(strict=True))
        return True
    except (ValueError, OSError):
        return False


def selected_root(installation, selection):
    """The caller's root string never chooses the selected mutation target."""
    archive = selection["artifact"]["archive_sha256"]
    _require_digest(archive)
    expected = installation.root / "artifacts" / archive
    if windows.path_key(expected) != windows.path_key(
            selection["roots"]["install_root"]):
        raise RecoveryContractError("RECOVERY_SELECTED_ROOT_BINDING_INVALID")
    return expected


def scan_selected(installation, record, *, allowed_empty_directories=()):
    """Read-only A/B/C inventory; all A bytes and B manifest are measured."""
    if (not isinstance(record, dict)
            or record.get("version") != "EMH_INSTALLATION_SELECTION_V1"
            or not isinstance(record.get("current"), dict)
            or "migration" in record):
        raise RecoveryContractError("RECOVERY_UNSUPPORTED_CONTROL")
    selection = record["current"]
    root = selected_root(installation, selection)
    with windows.path_guard(root):
        windows.assert_no_alternate_streams(root)
        raw_manifest = (root / "runtime-manifest.json").read_bytes()
        manifest, listed = artifacts.parse_manifest(
            raw_manifest, selection["artifact"]["manifest_sha256"])
        source = manifest.get("source") or {}
        if (not isinstance(source, dict)
                or not all(isinstance(source.get(key), str)
                           and re.fullmatch(r"[0-9a-f]{40}", source[key])
                           for key in ("commit", "tree"))):
            raise RecoveryContractError("RECOVERY_SELECTED_SOURCE_INVALID")
        actual_files = set()
        actual_dirs = set()
        aliases = set()
        for path in root.rglob("*"):
            windows.assert_regular(path)
            windows.assert_acl(path)
            windows.assert_no_alternate_streams(path)
            relative = path.relative_to(root).as_posix()
            alias = relative.casefold()
            if alias in aliases:
                raise RecoveryContractError("RECOVERY_PATH_ALIAS_COLLISION")
            aliases.add(alias)
            if path.is_dir():
                actual_dirs.add(relative)
            elif path.is_file():
                actual_files.add(relative)
            else:
                raise RecoveryContractError("RECOVERY_NONREGULAR_OBJECT")
        if not (set(listed) | {"runtime-manifest.json"}) <= actual_files:
            raise RecoveryContractError("ARTIFACT_MEMBER_CHANGED")
        lines = []
        for name, item in listed.items():
            path = root / name
            if (path.stat().st_size != item["size"]
                    or artifacts.digest_file(path) != item["sha256"]):
                raise RecoveryContractError("ARTIFACT_MEMBER_CHANGED")
            lines.append("%s|%d|%s\n" % (name, item["size"], item["sha256"]))
        has_identity = ("application_identity" in manifest
                        or "application_paths" in manifest)
        app_status = artifacts.verify_application_identity(
            manifest, lambda name: (root / name).read_bytes(),
            required=has_identity)
        if (not has_identity
                and app_status["status"] != "LEGACY_APPLICATION_IDENTITY_NOT_PRESENT"):
            raise RecoveryContractError("RECOVERY_SELECTED_IDENTITY_INVALID")
        extras = []
        for name in actual_files - set(listed) - {"runtime-manifest.json"}:
            canonical_extra_path(name)
            path = root / name
            with windows.path_guard(path.parent):
                observed = windows.recovery_extra_file(path)
            extras.append({"path": name, **observed})
        extras.sort(key=lambda row: row["path"].casefold().encode("utf-8"))
        extra_set = {"schema": EXTRA_SET_SCHEMA, "entries": extras}
        validate_extra_set(extra_set, allow_empty=True)
        allowed_directories = {str(PurePosixPath(name).parent)
                               for name in actual_files}
        allowed_directories |= {
            str(parent) for name in actual_files
            for parent in PurePosixPath(name).parents if str(parent) != "."}
        allowed_directories |= set(allowed_empty_directories)
        if actual_dirs - allowed_directories:
            raise RecoveryContractError("RECOVERY_UNPLANNED_DIRECTORY")
        return {
            "selected": {
                "archive_sha256": selection["artifact"]["archive_sha256"],
                "manifest_sha256": selection["artifact"]["manifest_sha256"],
                "root_identity": decimal_identity(
                    windows.monotonic_file_identity(root, directory=True)),
                "source_commit": source["commit"], "source_tree": source["tree"],
                "manifest_good_digest": digest("".join(sorted(
                    lines, key=lambda line: line.encode("utf-8"))).encode("utf-8")),
                "listed_count": len(listed),
            },
            "extra_set": extra_set,
            "extra_set_digest": extra_set_digest(extra_set, allow_empty=True),
            "legacy_evidence_digest": legacy_evidence_digest(extras),
            "application_identity_status": app_status["status"],
        }


def _clean_source(card, *, require_master=True):
    """Use the official builder's exact tracked/staged/untracked cleanliness rule."""
    source = Path(card["source_root"])
    def git(*args):
        result = subprocess.run(["git", "-C", str(source), *args], check=True,
                                capture_output=True, text=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.stdout.strip()
    try:
        if (require_master and git("branch", "--show-current") != "master"
                or git("rev-parse", "HEAD") != card["source_commit"]
                or git("rev-parse", "HEAD^{tree}") != card["source_tree"]
                or git("status", "--porcelain=v1", "--untracked-files=all")):
            raise RecoveryContractError("RECOVERY_SOURCE_CARRIER_DIRTY_OR_CHANGED")
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RecoveryContractError("RECOVERY_SOURCE_CARRIER_UNAVAILABLE") from exc
    return source


def _builder_pth(root, listed):
    paths = list(root.glob("python*._pth"))
    zips = list(root.glob("python*.zip"))
    if len(paths) != 1 or len(zips) != 1:
        raise RecoveryContractError("RECOVERY_PRIVATE_LOADER_INVALID")
    relative = paths[0].relative_to(root).as_posix()
    if relative not in listed:
        raise RecoveryContractError("RECOVERY_PRIVATE_LOADER_INVALID")
    expected = (zips[0].name + "\n.\nLib\nLib\\site-packages\nconsole\nimport site\n").encode("utf-8")
    raw = paths[0].read_bytes()
    if (raw != expected or len(raw) != listed[relative]["size"]
            or digest(raw) != listed[relative]["sha256"]):
        raise RecoveryContractError("RECOVERY_PRIVATE_LOADER_INVALID")
    for pth in (root / "Lib" / "site-packages").rglob("*.pth"):
        lines = pth.read_text("utf-8").splitlines()
        if any(line.lstrip().startswith("import ") or ":" in line
               or line.startswith(("/", "\\"))
               or ".." in Path(line).parts
               or not _inside(pth.parent / line, root)
               for line in lines if line.strip() and not line.lstrip().startswith("#")):
            raise RecoveryContractError("RECOVERY_PRIVATE_LOADER_HOOK_REJECTED")
    if any((root / "Lib" / "site-packages" / name).exists()
           for name in ("sitecustomize.py", "usercustomize.py")):
        raise RecoveryContractError("RECOVERY_PRIVATE_LOADER_HOOK_REJECTED")


def _loaded_origin_gate(root, selected, *, management_manifest=None):
    """Child-only check of interpreter, Python modules and Windows images."""
    if (sys.flags.isolated != 1 or not sys.flags.dont_write_bytecode
            or Path(sys.executable).resolve() != root / "python.exe"
            or _inside(Path.cwd(), selected) or _inside(Path.cwd(), root)
            or any(os.environ.get(key) for key in ("PYTHONPATH", "PYTHONHOME"))
            or "sitecustomize" in sys.modules or "usercustomize" in sys.modules):
        raise RecoveryContractError("RECOVERY_LOADER_ORIGIN_INVALID")
    for entry in sys.path:
        if not isinstance(entry, str) or not entry or not _inside(entry, root):
            raise RecoveryContractError("RECOVERY_LOADER_ORIGIN_INVALID")
    for module in tuple(sys.modules.values()):
        origin = getattr(module, "__file__", None)
        if origin and not _inside(origin, root):
            raise RecoveryContractError("RECOVERY_MODULE_ORIGIN_INVALID")
    if management_manifest is not None:
        from .management_system_images import Admission
        with Admission(root, management_manifest):
            return
    try:
        import win32api
        import win32process
        images = [Path(win32process.GetModuleFileNameEx(
            win32api.GetCurrentProcess(), handle))
            for handle in win32process.EnumProcessModules(win32api.GetCurrentProcess())]
    except Exception as exc:
        raise RecoveryContractError("RECOVERY_IMAGE_CENSUS_UNAVAILABLE") from exc
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer)):
        raise RecoveryContractError("RECOVERY_SYSTEM_DIRECTORY_UNAVAILABLE")
    system = Path(buffer.value)
    system_dlls = frozenset((
        "ntdll.dll", "kernel32.dll", "kernelbase.dll", "advapi32.dll",
        "ucrtbase.dll", "vcruntime140.dll", "vcruntime140_1.dll",
        "user32.dll", "gdi32.dll", "gdi32full.dll", "combase.dll",
        "ole32.dll", "oleaut32.dll", "rpcrt4.dll", "sechost.dll",
        "bcrypt.dll", "bcryptprimitives.dll", "crypt32.dll", "ws2_32.dll",
        "shell32.dll", "shlwapi.dll", "imm32.dll", "version.dll",
        "winmm.dll", "msvcrt.dll", "msvcp140.dll", "setupapi.dll",
        "cfgmgr32.dll", "ntmarta.dll", "profapi.dll", "powrprof.dll",
        "userenv.dll", "wintypes.dll", "normaliz.dll", "clbcatq.dll",
    ))
    for path in images:
        if _inside(path, root):
            continue
        if _inside(path, system) and path.name.lower() in system_dlls:
            continue
        raise RecoveryContractError("RECOVERY_IMAGE_ORIGIN_INVALID")


def qualify_carrier(installation, record, card, *, child=True, allow_registered_worktree=False,
                    management_images=False):
    """Externally pinned unselected carrier, strict application identity."""
    _exact(card, ("source_root", "source_commit", "source_tree", "archive_path",
                  "archive_sha256", "manifest_sha256", "descriptor_path",
                  "descriptor_sha256"), "RECOVERY_CARRIER_CARD_INVALID")
    for key in ("archive_sha256", "manifest_sha256", "descriptor_sha256"):
        _require_digest(card[key])
    for key in ("source_commit", "source_tree"):
        if not isinstance(card[key], str) or not re.fullmatch(r"[0-9a-f]{40}", card[key]):
            raise RecoveryContractError("RECOVERY_CARRIER_CARD_INVALID")
    source = _clean_source(card, require_master=not allow_registered_worktree)
    if child:
        root = Path(__file__).resolve().parents[2]
    else:
        root = installation.root / "artifacts" / card["archive_sha256"]
    if (root != installation.root / "artifacts" / card["archive_sha256"]
            or root == selected_root(installation, record["current"])
            or (child and (Path(__file__).resolve()
                           != root / "console" / "console_runtime" / "selected_artifact_recovery.py"
                           or Path(sys.executable).resolve() != root / "python.exe"))):
        raise RecoveryContractError("RECOVERY_UNSELECTED_CARRIER_REQUIRED")
    descriptor_path = Path(card["descriptor_path"])
    if digest(descriptor_path.read_bytes()) != card["descriptor_sha256"]:
        raise RecoveryContractError("RECOVERY_CARRIER_DESCRIPTOR_CHANGED")
    descriptor = json.loads(descriptor_path.read_bytes())
    if (descriptor.get("artifact_contract") != "EMH_PRIVATE_RUNTIME_ARTIFACT_V1"
            or descriptor.get("artifact_sha256") != card["archive_sha256"]
            or descriptor.get("runtime_manifest_sha256") != card["manifest_sha256"]
            or descriptor.get("source_commit") != card["source_commit"]
            or descriptor.get("source_tree") != card["source_tree"]):
        raise RecoveryContractError("RECOVERY_CARRIER_DESCRIPTOR_INVALID")
    archive_manifest = artifacts.verify_archive(card["archive_path"],
        archive_sha256=card["archive_sha256"],
        manifest_sha256=card["manifest_sha256"],
        require_application_identity=True)
    with windows.path_guard(root):
        manifest = artifacts.verify_directory(root,
            manifest_sha256=card["manifest_sha256"],
            require_application_identity=True)
        windows.assert_no_alternate_streams(root)
        for path in root.rglob("*"):
            windows.assert_no_alternate_streams(path)
        if (manifest != archive_manifest or manifest.get("source") != {
                "repository": "Engineering-Memory", "commit": card["source_commit"],
                "tree": card["source_tree"]}):
            raise RecoveryContractError("RECOVERY_CARRIER_SOURCE_MISMATCH")
        _manifest, listed = artifacts.parse_manifest(
            (root / "runtime-manifest.json").read_bytes(), card["manifest_sha256"])
        _builder_pth(root, listed)
        if child:
            _loaded_origin_gate(root, selected_root(installation, record["current"]),
                management_manifest=card["manifest_sha256"] if management_images else None)
        identity = {
            "archive_sha256": card["archive_sha256"],
            "manifest_sha256": card["manifest_sha256"],
            "source_commit": card["source_commit"],
            "source_tree": card["source_tree"],
            "root_identity": decimal_identity(
                windows.monotonic_file_identity(root, directory=True)),
        }
    identity["exact_artifact_identity"] = carrier_identity(identity)
    return identity


def gateway_binding(installation, selection):
    """Observe the unchanged, running selected Gateway without calling status()."""
    observation = installation.observe(selection)
    if observation.get("status") != "RUNNING":
        raise RecoveryContractError("RECOVERY_GATEWAY_NOT_RUNNING")
    process = observation["process"]
    if (process["owner_sid"] != windows.current_sid()
            or not _inside(process["executable"], selected_root(installation, selection))
            or observation["task"]["identity"] != selection["task_identity"]):
        raise RecoveryContractError("RECOVERY_GATEWAY_IDENTITY_INVALID")
    return {
        "pid": process["pid"],
        "creation_identity": str(process["creation_time"]),
        "task_identity": selection["task_identity"],
        "executable_sha256": artifacts.digest_file(process["executable"]),
        "incarnation": observation["incarnation"],
    }


def _writer_idle(root):
    """Probe an existing writer.lock byte without creating or updating it."""
    import msvcrt
    path = Path(root) / "writer.lock"
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return True
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RecoveryContractError("RECOVERY_INSTALLATION_WRITER_ACTIVE") from exc
        try:
            return True
        finally:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def _pending_template(plan, approval=None):
    """Worst-case closed shape used to reject oversized plans before Candidate."""
    return {
        "kind": KIND, "schema_version": PENDING_SCHEMA, "id": "f" * 32,
        "state": "APPROVED", "prior_state": None,
        "plan": plan, "plan_digest": plan_digest(plan),
        "approval": approval or {
            "payload_digest": "f" * 64, "candidate_id": "CAND-" + "F" * 26,
            "candidate_digest": "f" * 64, "review_packet_digest": "f" * 64,
            "canonical_revision": "journal:" + "f" * 64,
            "approved_by": "X" * 128,
        },
        "progress": [{"state": "NOT_STARTED", "armed_control_sha256": None,
                      "absent_control_sha256": None}
                     for _ in plan["extra_set"]["entries"]],
        "closure": None, "audit": None, "blocker": None,
    }


def build_plan(installation, card):
    """Read-only PLAN: no pending, operation ID, Candidate or artifact mutation."""
    with windows.path_guard(installation.root):
        _writer_idle(installation.root)
        record = installation.read()
        if (not record or record.get("version") != "EMH_INSTALLATION_SELECTION_V1"
                or record.get("current") is None or record.get("pending") is not None
                or "migration" in record):
            raise RecoveryContractError("RECOVERY_UNSUPPORTED_OR_BUSY_CONTROL")
        control_sha = artifacts.digest_file(installation.root / "selection.json")
        carrier = qualify_carrier(installation, record, card)
        selected = scan_selected(installation, record)
        if not selected["extra_set"]["entries"]:
            raise RecoveryContractError("RECOVERY_NO_EXTRAS")
        gateway = gateway_binding(installation, record["current"])
        if control_sha != artifacts.digest_file(installation.root / "selection.json"):
            raise RecoveryContractError("CONTROL_DIGEST_CONFLICT")
        plan = {
            "schema": PLAN_SCHEMA,
            "control_sha256": control_sha,
            "selection_id": record["current"]["selection_id"],
            "selected": selected["selected"], "carrier": carrier,
            "gateway": gateway, "extra_set": selected["extra_set"],
            "extra_set_digest": selected["extra_set_digest"],
            "legacy_evidence_digest": selected["legacy_evidence_digest"],
            "allowed_mutation": "UNLISTED_PYC_ONLY",
        }
        validate_plan(plan)
        worst = _pending_template(plan)
        worst["state"] = "COMPLETED_AUDIT_PENDING"
        worst["closure"] = {"result": "PASS", "manifest_sha256": "f" * 64,
                            "control_sha256": "f" * 64}
        worst["audit"] = {"receipt": "EFR-" + "F" * 32,
                          "candidate": "CAND-" + "F" * 26,
                          "canonical_revision": "journal:" + "f" * 64}
        worst["progress"] = [{"state": "DELETED", "armed_control_sha256": "f" * 64,
                              "absent_control_sha256": "f" * 64}
                             for _ in worst["progress"]]
        candidate_record = dict(record, pending=worst)
        if len(json.dumps(candidate_record, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")).encode("utf-8")) + 2048 > 128 * 1024:
            raise RecoveryContractError("RECOVERY_PLAN_EXCEEDS_CONTROL_LIMIT")
        return plan


def _selected_routes(selection):
    from .installation import _roots
    roots = _roots(selection)
    if selection["layout"] == "split_setup":
        from .paths import ResolvedEmhRoots
        return ResolvedEmhRoots.resolve(
            state_root=roots.runtime_root.parent,
            install_root=roots.install_root, resource_root=roots.resource_root,
            data_root=roots.data_root, config_root=roots.config_root,
            run_root=roots.runtime_root)
    return None


def _candidate_loop(selection):
    from .write_loop import WriteLoop
    from .installation import _roots
    roots = _roots(selection)
    routes = _selected_routes(selection)
    if routes is not None:
        return WriteLoop(
            canonical_root_dir=routes.canonical_root,
            run_dir_path=routes.run_root,
            readmodel_dir_path=routes.readmodel_root,
            candidate_store_path=routes.candidate_store_path,
            candidate_lock_root=routes.lock_path("candidates"),
            project_registry_root=routes.config_root)
    return WriteLoop(
        canonical_root_dir=roots.data_root / "canonical-main",
        run_dir_path=roots.runtime_root,
        readmodel_dir_path=roots.data_root / "readmodel" / "generated-v0.1",
        candidate_store_path=roots.runtime_root / "candidates.jsonl",
        project_registry_root=roots.config_root)


def _authoritative_project_id(selection, plan):
    """Bind the plan's carrier commit to one registered clean source project."""
    validate_plan(plan)
    loop = _candidate_loop(selection)
    from .canonical import CanonicalSession, ProjectRoomBindingError
    from .projects import (ProjectResolutionError, load_registry,
                           project_directories, validate_project_worktree)
    registry_root = str(loop.project_registry_root)
    matches = set()
    for project_id in sorted(load_registry(registry_root)):
        for directory in project_directories(project_id, registry_root):
            try:
                source = _clean_source({
                    "source_root": directory,
                    "source_commit": plan["carrier"]["source_commit"],
                    "source_tree": plan["carrier"]["source_tree"],
                })
                validate_project_worktree(
                    project_id, working_dir=str(source),
                    run_dir_path=registry_root)
            except (RecoveryContractError, ProjectResolutionError):
                continue
            matches.add(project_id)
    if len(matches) != 1:
        raise RecoveryContractError("RECOVERY_PROJECT_IDENTITY_UNBOUND")
    project_id = matches.pop()
    try:
        with CanonicalSession(loop.data_dir) as session:
            room = session.active_project_room(project_id)
    except ProjectRoomBindingError as exc:
        raise RecoveryContractError("RECOVERY_PROJECT_IDENTITY_UNBOUND") from exc
    if room is None:
        raise RecoveryContractError("RECOVERY_PROJECT_IDENTITY_UNBOUND")
    return project_id


def prepare_approval(installation, card, raw_plan):
    """Create a HIGH DECISION review Candidate; never auto-approve it."""
    plan = parse_canonical(raw_plan)
    plan_sha = plan_digest(plan)
    fresh = build_plan(installation, card)
    if canonical_bytes(fresh) != raw_plan:
        raise RecoveryContractError("RECOVERY_PLAN_STALE")
    payload = approval_payload(plan, plan_sha)
    payload_bytes = canonical_bytes(payload)
    record = installation.read()
    project_id = _authoritative_project_id(record["current"], plan)
    loop = _candidate_loop(record["current"])
    candidate = loop.intake_agent_report(
        payload_bytes, agent_name="LOCAL_RECOVERY_CARRIER",
        report_id="recovery-approval-" + plan_sha,
        candidate_type="DECISION",
        claim=("Approve exact selected-artifact extra closure plan " + plan_sha
               + "; execution expires 3600 seconds after human approval"),
        claim_domain="POLICY", project_id=project_id,
        sensitivity_hint="INTERNAL", authority_level="AUTHORITATIVE_RULING")
    prepared = loop.prepare(candidate["candidate_id"])
    if prepared.get("status") != "READY_FOR_REVIEW":
        raise RecoveryContractError("RECOVERY_HIGH_CANDIDATE_PREPARE_FAILED")
    from .policy import PolicyEngine
    decision = PolicyEngine().evaluate("candidate.approve", authority_impact="HIGH",
                                       bound_confirmation=False)
    if decision["decision"] != "REQUIRE_CONFIRMATION":
        raise RecoveryContractError("RECOVERY_HIGH_CONFIRMATION_BOUNDARY_INVALID")
    return {"status": "READY_FOR_REVIEW", "candidate_id": candidate["candidate_id"],
            "candidate_digest": prepared["candidate"]["candidate_digest"],
            "review_packet_digest": prepared["candidate"]["review_packet_digest"],
            "approval_payload_digest": digest(payload_bytes), "plan_digest": plan_sha,
            "human_approval_required": True}


def approved_candidate(installation, selection, candidate_id, plan, *, for_new_operation=False):
    """An exact approved human HIGH Candidate *and* Canonical effect are required."""
    loop = _candidate_loop(selection)
    project_id = _authoritative_project_id(selection, plan)
    candidate = loop.store.get(candidate_id)
    payload_sha = digest(canonical_bytes(approval_payload(plan, plan_digest(plan))))
    from .candidate_store import candidate_digest
    if (not candidate or candidate.get("status") != "APPROVED"
            or candidate.get("candidate_type") != "DECISION"
            or candidate.get("project_id") != project_id
            or candidate.get("claim_domain") != "POLICY"
            or candidate.get("claim") != (
                "Approve exact selected-artifact extra closure plan " + plan_digest(plan)
                + "; execution expires 3600 seconds after human approval")
            or (candidate.get("normalize_params") or {}).get("authority_level")
            != "AUTHORITATIVE_RULING"
            or (candidate.get("evidence") or {}).get("content_hash") != payload_sha
            or candidate.get("candidate_digest") != candidate_digest(candidate)
            or candidate.get("evidence_attachments")):
        raise RecoveryContractError("RECOVERY_HIGH_APPROVAL_NOT_PROVEN")
    try:
        from ingestion.envelope import payload_to_bytes
        envelope = loop._fetch_envelope(candidate["intake_source"],
                                        candidate["room_id"],
                                        candidate.get("sensitivity_hint"))
        approved_bytes = payload_to_bytes(envelope["payload"])
    except Exception as exc:
        raise RecoveryContractError("RECOVERY_HIGH_PAYLOAD_UNAVAILABLE") from exc
    if (approved_bytes != canonical_bytes(approval_payload(plan, plan_digest(plan)))
            or digest(approved_bytes) != payload_sha):
        raise RecoveryContractError("RECOVERY_HIGH_PAYLOAD_CHANGED")
    report = candidate.get("commit_report") or {}
    approval = report.get("approval") or {}
    refs = candidate.get("canonical_refs") or {}
    approved_by = approval.get("approved_by")
    if (report.get("status") != "COMMITTED_CHECKPOINTED"
            or approval.get("status") != "APPROVED"
            or approval.get("review_packet_digest")
            != candidate.get("review_packet_digest")
            or not isinstance(approved_by, str) or not approved_by
            or approved_by in ("EMH_MACHINE_CONTRACT", "UNSPECIFIED_APPROVER")
            or not isinstance(approval.get("approved_at"), str)
            or not isinstance(candidate.get("approved_at"), str)
            or not isinstance(refs.get("canonical_revision"), str)
            or not refs["canonical_revision"].startswith("journal:")
            or not refs.get("memory_id")
            or not report.get("journal_effects", {}).get("events_appended")):
        raise RecoveryContractError("RECOVERY_HIGH_APPROVAL_NOT_PROVEN")
    try:
        approved_at = datetime.fromisoformat(
            approval["approved_at"].replace("Z", "+00:00"))
        finalized_at = datetime.fromisoformat(
            candidate["approved_at"].replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - approved_at).total_seconds()
        finalized_delta = (finalized_at - approved_at).total_seconds()
    except (TypeError, ValueError, OverflowError) as exc:
        raise RecoveryContractError("RECOVERY_HIGH_APPROVAL_TIME_INVALID") from exc
    if (approved_at.tzinfo is None or finalized_at.tzinfo is None
            or finalized_delta < 0 or finalized_delta > 300):
        raise RecoveryContractError("RECOVERY_HIGH_APPROVAL_TIME_INVALID")
    if for_new_operation and not 0 <= age <= APPROVAL_EXECUTE_TTL_SECONDS:
        raise RecoveryContractError("RECOVERY_HIGH_APPROVAL_EXPIRED")
    from .canonical import CanonicalSession
    with CanonicalSession(loop.data_dir) as session:
        session.require_current_projection()
        if session.get_entity(refs["memory_id"]) is None:
            raise RecoveryContractError("RECOVERY_HIGH_CANONICAL_EFFECT_MISSING")
    return {
        "payload_digest": payload_sha,
        "candidate_id": candidate_id,
        "candidate_digest": candidate["candidate_digest"],
        "review_packet_digest": candidate["review_packet_digest"],
        "canonical_revision": refs["canonical_revision"],
        "approved_by": approved_by,
    }


class RecoveryExecutor:
    """One operation in the existing selection.pending, never a second journal."""

    def __init__(self, installation, card):
        self.installation = installation
        self.card = card

    def _control_digest(self):
        return artifacts.digest_file(self.installation.root / "selection.json")

    def _persist(self, record, pending, intent):
        from .installation import WriteIntent
        expected = self._control_digest()
        proposed = dict(record, pending=pending)
        self.installation.save_binding(proposed, intent=getattr(WriteIntent, intent),
                                       expected_control_sha256=expected)
        readback = self.installation.read()
        if readback != proposed:
            raise RecoveryContractError("RECOVERY_PENDING_READBACK_MISMATCH")
        return readback

    def _observe(self, record, plan, *, progress=None, opening=False):
        if (not record or record.get("version") != "EMH_INSTALLATION_SELECTION_V1"
                or not isinstance(record.get("current"), dict)
                or record["current"].get("selection_id") != plan["selection_id"]):
            raise RecoveryContractError("RECOVERY_SELECTION_DRIFT")
        if opening and (record.get("pending") is not None
                        or self._control_digest() != plan["control_sha256"]):
            raise RecoveryContractError("CONTROL_DIGEST_CONFLICT")
        carrier = qualify_carrier(self.installation, record, self.card)
        if carrier != plan["carrier"]:
            raise RecoveryContractError("RECOVERY_CARRIER_DRIFT")
        # Approved pyc parents may become empty after the last bound deletion;
        # no other newly empty directory receives that allowance.
        approved_directories = {
            str(parent)
            for entry in plan["extra_set"]["entries"]
            for parent in PurePosixPath(entry["path"]).parents
            if str(parent) != "."
        }
        scan = scan_selected(self.installation, record,
                             allowed_empty_directories=approved_directories)
        if scan["selected"] != plan["selected"]:
            raise RecoveryContractError("RECOVERY_SELECTED_ARTIFACT_DRIFT")
        if gateway_binding(self.installation, record["current"]) != plan["gateway"]:
            raise RecoveryContractError("RECOVERY_GATEWAY_GENERATION_DRIFT")
        planned = plan["extra_set"]["entries"]
        actual = {entry["path"]: entry for entry in scan["extra_set"]["entries"]}
        if progress is None:
            if actual != {entry["path"]: entry for entry in planned}:
                raise RecoveryContractError("RECOVERY_EXTRA_SET_DRIFT")
        else:
            for entry, status in zip(planned, progress):
                current = actual.pop(entry["path"], None)
                if status["state"] == "DELETED":
                    if current is not None:
                        raise RecoveryContractError("RECOVERY_DELETED_ENTRY_REAPPEARED")
                elif current is None:
                    code = ("RECOVERY_DELETE_AMBIGUOUS" if status["state"] == "DELETE_ARMED"
                            else "RECOVERY_UNARMED_EXTRA_MISSING")
                    raise RecoveryContractError(code)
                elif current != entry:
                    raise RecoveryContractError("RECOVERY_EXTRA_CHANGED")
            if actual:
                raise RecoveryContractError("RECOVERY_UNPLANNED_EXTRA")
        return scan

    def execute(self, raw_plan, candidate_id):
        """Recheck exact plan and HIGH Candidate; persist before the first delete."""
        import uuid
        plan = parse_canonical(raw_plan)
        expected_plan_digest = plan_digest(plan)
        if not isinstance(candidate_id, str) or not candidate_id.startswith("CAND-"):
            raise RecoveryContractError("RECOVERY_HIGH_APPROVAL_NOT_PROVEN")
        with self.installation.locked(), windows.path_guard(self.installation.root):
            record = self.installation.read()
            self._observe(record, plan, opening=True)
            approval = approved_candidate(
                self.installation, record["current"], candidate_id, plan,
                for_new_operation=True)
            # Candidate readback may take time; repeat all live checks under the
            # same installation lock immediately before operation creation.
            self._observe(record, plan, opening=True)
            pending = _pending_template(plan, approval)
            pending["id"] = uuid.uuid4().hex  # never supplied by caller
            validate_pending(pending, dict(record, pending=pending))
            record = self._persist(record, pending,
                "V1_SELECTED_ARTIFACT_RECOVERY_OPEN")
            return self._run_locked(record, pending)

    def resume(self, operation_id, *, audit_receipt_id=None):
        if not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id):
            raise RecoveryContractError("RECOVERY_OPERATION_ID_REQUIRED")
        with self.installation.locked(), windows.path_guard(self.installation.root):
            record = self.installation.read()
            pending = record and record.get("pending")
            if (not isinstance(pending, dict) or pending.get("kind") != KIND
                    or pending.get("id") != operation_id):
                raise RecoveryContractError("RECOVERY_OPERATION_IDENTITY_CONFLICT")
            plan = pending["plan"]
            if (approved_candidate(self.installation, record["current"],
                                   pending["approval"]["candidate_id"], plan)
                    != pending["approval"]):
                raise RecoveryContractError("RECOVERY_APPROVAL_DRIFT")
            self._observe(record, plan, progress=pending["progress"])
            if pending["state"] == "BLOCKED":
                resumed = json.loads(json.dumps(pending))
                resumed["state"] = pending["prior_state"]
                resumed["prior_state"] = None
                resumed["blocker"] = None
                record = self._persist(record, resumed,
                    "V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE")
                pending = resumed
            if pending["state"] == "COMPLETED_AUDIT_PENDING":
                return self._complete_audit(record, pending, audit_receipt_id)
            return self._run_locked(record, pending)

    def _state(self, record, pending, state, **changes):
        updated = json.loads(json.dumps(pending))
        updated["state"] = state
        updated.update(changes)
        return self._persist(record, updated,
            "V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE"), updated

    def _block(self, record, pending, code):
        if pending["state"] == "BLOCKED":
            raise RecoveryContractError(code)
        record, pending = self._state(record, pending, "BLOCKED",
                                      prior_state=pending["state"], blocker=code)
        return {"status": "BLOCKED", "reason_code": code,
                "operation_id": pending["id"], "pending_durable": True,
                "selection_mutated": False, "gateway_stopped": False}

    def _run_locked(self, record, pending):
        plan = pending["plan"]
        root = selected_root(self.installation, record["current"])
        carrier_root = self.installation.root / "artifacts" / plan["carrier"]["archive_sha256"]
        with windows.path_guard(root), windows.path_guard(carrier_root):
            if pending["state"] == "APPROVED":
                record, pending = self._state(record, pending, "EXECUTING")
            if pending["state"] == "EXECUTING":
                for index, entry in enumerate(plan["extra_set"]["entries"]):
                    status = pending["progress"][index]["state"]
                    if status == "DELETED":
                        continue
                    self._observe(record, plan, progress=pending["progress"])
                    if status == "NOT_STARTED":
                        armed = json.loads(json.dumps(pending))
                        armed["progress"][index] = {
                            "state": "DELETE_ARMED",
                            "armed_control_sha256": self._control_digest(),
                            "absent_control_sha256": None,
                        }
                        record = self._persist(record, armed,
                            "V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE")
                        pending = armed
                    # An ARMED entry still present with exact bytes/physical ID
                    # is the only resumable deletion window.
                    self._observe(record, plan, progress=pending["progress"])
                    path = root / entry["path"]
                    try:
                        with windows.path_guard(path.parent):
                            windows.recovery_extra_file(path, expected={
                                key: entry[key] for key in ("size", "sha256", "identity")},
                                delete=True)
                    except FileNotFoundError as exc:
                        raise RecoveryContractError("RECOVERY_DELETE_AMBIGUOUS") from exc
                    except windows.WindowsInstallationError as exc:
                        if exc.args and exc.args[0] == "RECOVERY_FILE_SHARING_BLOCKED":
                            return self._block(record, pending, "RECOVERY_FILE_SHARING_BLOCKED")
                        raise RecoveryContractError(str(exc)) from exc
                    # The absence proof is fresh and includes the full remaining
                    # set, so a new 117th extra or regenerated .pyc cannot hide.
                    deleted = json.loads(json.dumps(pending))
                    deleted["progress"][index] = {
                        "state": "DELETED",
                        "armed_control_sha256": pending["progress"][index][
                            "armed_control_sha256"],
                        "absent_control_sha256": self._control_digest(),
                    }
                    self._observe(dict(record, pending=deleted), plan,
                                  progress=deleted["progress"])
                    record = self._persist(record, deleted,
                        "V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE")
                    pending = deleted
                record, pending = self._state(record, pending, "VERIFYING")
            if pending["state"] == "VERIFYING":
                try:
                    self._observe(record, plan, progress=pending["progress"])
                except RecoveryContractError as exc:
                    if exc.code in ("RECOVERY_UNPLANNED_EXTRA",
                                    "RECOVERY_DELETED_ENTRY_REAPPEARED"):
                        return self._block(record, pending, exc.code)
                    raise
                try:
                    artifacts.verify_directory(
                        root, manifest_sha256=plan["selected"]["manifest_sha256"],
                        require_application_identity=(
                            scan_application_identity_required(root,
                                plan["selected"]["manifest_sha256"])))
                except artifacts.ArtifactVerificationError as exc:
                    return self._block(record, pending, exc.code)
                closure = {"result": "PASS",
                           "manifest_sha256": plan["selected"]["manifest_sha256"],
                           "control_sha256": self._control_digest()}
                record, pending = self._state(record, pending,
                    "COMPLETED_AUDIT_PENDING", closure=closure)
            return {"status": "COMPLETED_AUDIT_PENDING",
                    "operation_id": pending["id"], "official_closure": "PASS",
                    "audit_required": True, "selection_mutated": False,
                    "gateway_stopped": False, "carrier_selected": False}

    def _complete_audit(self, record, pending, receipt_id):
        """Only an exact Canonical engineering audit may allow CLEAR."""
        if receipt_id is None:
            return {"status": "COMPLETED_AUDIT_PENDING",
                    "operation_id": pending["id"], "audit_required": True}
        audit = verified_audit_receipt(self.installation, record["current"],
                                       pending, receipt_id)
        self._observe(record, pending["plan"], progress=pending["progress"])
        root = selected_root(self.installation, record["current"])
        with windows.path_guard(root):
            artifacts.verify_directory(
                root, manifest_sha256=pending["plan"]["selected"]["manifest_sha256"],
                require_application_identity=scan_application_identity_required(
                    root, pending["plan"]["selected"]["manifest_sha256"]))
            if pending["audit"] is None:
                record, pending = self._state(record, pending,
                    "COMPLETED_AUDIT_PENDING", audit=audit)
            elif pending["audit"] != audit:
                raise RecoveryContractError("RECOVERY_AUDIT_BINDING_CHANGED")
            self._persist(record, None, "V1_SELECTED_ARTIFACT_RECOVERY_CLEAR")
        return {"status": "RECOVERY_CLOSED", "operation_id": pending["id"],
                "official_closure": "PASS", "audit_canonical": audit["canonical_revision"],
                "selection_mutated": False, "gateway_stopped": False,
                "carrier_selected": False, "promotion_performed": False}


def scan_application_identity_required(root, manifest_sha256):
    manifest, _listed = artifacts.parse_manifest(
        (Path(root) / "runtime-manifest.json").read_bytes(), manifest_sha256)
    return "application_identity" in manifest or "application_paths" in manifest


def verified_audit_receipt(installation, selection, pending, receipt_id):
    """Read the Receipt->Candidate->Canonical binding, never trust an ID alone."""
    from .goal_ledger import GoalLedgerStore
    from .installation import _roots
    from .canonical import CanonicalSession
    roots = _roots(selection)
    project_id = _authoritative_project_id(selection, pending["plan"])
    loop = _candidate_loop(selection)
    routes = _selected_routes(selection)
    ledger = GoalLedgerStore(roots.runtime_root,
        canonical_root_dir=roots.data_root / "canonical-main",
        candidates_path=loop.store._path,
        path=None if routes is None else routes.goal_ledger_path,
        lock_root=None if routes is None else routes.lock_path("goal-ledger"))
    matches = [row for row in ledger.receipt_inputs(project_id)
               if row["receipt"].get("receipt_id") == receipt_id]
    if len(matches) != 1:
        raise RecoveryContractError("RECOVERY_AUDIT_RECEIPT_NOT_FOUND")
    receipt, candidate = matches[0]["receipt"], matches[0]["candidate"]
    extension = (receipt.get("extensions") or {}).get("selected_artifact_recovery")
    refs = candidate.get("canonical_refs") or {}
    if (receipt.get("receipt_type") not in ("TASK_CLOSEOUT", "CONSTRUCTION")
            or (receipt.get("outcome") or {}).get("result") != "PASS"
            or not isinstance(extension, dict)
            or extension.get("operation_id") != pending["id"]
            or extension.get("plan_digest") != pending["plan_digest"]
            or extension.get("approval_digest") != pending["approval"]["payload_digest"]
            or extension.get("official_closure") != "PASS"
            or candidate.get("status") != "APPROVED"
            or not refs.get("canonical_revision") or not refs.get("memory_id")):
        raise RecoveryContractError("RECOVERY_AUDIT_RECEIPT_INVALID")
    with CanonicalSession(loop.data_dir) as session:
        session.require_current_projection()
        if session.get_entity(refs["memory_id"]) is None:
            raise RecoveryContractError("RECOVERY_AUDIT_CANONICAL_MISSING")
    return {"receipt": receipt_id, "candidate": candidate["candidate_id"],
            "canonical_revision": refs["canonical_revision"]}


def launch_from_source(installation, card_path, action, *, plan_file=None,
                       candidate_id=None, operation_id=None, audit_receipt_id=None):
    """Clean source launches only the pinned, closure-valid unselected child."""
    if action not in ("recovery-plan", "recovery-approve", "recovery-execute",
                      "recovery-resume", "recovery-status"):
        raise RecoveryContractError("RECOVERY_ACTION_INVALID")
    raw_card = Path(card_path).read_bytes()
    card = json.loads(raw_card)
    source = _clean_source(card)
    if (Path(__file__).resolve()
            != source / "console" / "console_runtime" / "selected_artifact_recovery.py"
            or Path(sys.executable).resolve()
            != source / ".venv" / "Scripts" / "python.exe"):
        raise RecoveryContractError("RECOVERY_SOURCE_CARRIER_MISMATCH")
    record = installation.read()
    if not record or not isinstance(record.get("current"), dict):
        raise RecoveryContractError("RECOVERY_SELECTED_REQUIRED")
    root = installation.root / "artifacts" / card["archive_sha256"]
    with windows.path_guard(root):
        qualify_carrier(installation, record, card, child=False)
        env = dict(os.environ)
        for key in tuple(env):
            if key.upper() in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
                               "PYTHONUSERBASE"):
                env.pop(key, None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        system = Path(env["SystemRoot"]) / "System32"
        env["PATH"] = str(system)
        argv = [str(root / "python.exe"), "-I", "-B",
                str(root / "console" / "emh.py"), "installation", action,
                "--control-root", str(installation.root),
                "--execution-card", str(card_path),
                "--card-sha256", digest(raw_card)]
        if plan_file is not None:
            argv += ["--plan-file", str(plan_file)]
        if candidate_id is not None:
            argv += ["--candidate-id", candidate_id]
        if operation_id is not None:
            argv += ["--operation-id", operation_id]
        if audit_receipt_id is not None:
            argv += ["--audit-receipt-id", audit_receipt_id]
        # Hold the qualified carrier ancestry through child completion.  The
        # child repeats closure, source, loader and physical identity checks.
        result = subprocess.run(argv, cwd=tempfile.gettempdir(), env=env,
                                check=False,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.returncode


def child_action(installation, card_path, card_sha256, action, *, plan_file=None,
                 candidate_id=None, operation_id=None, audit_receipt_id=None):
    raw = Path(card_path).read_bytes()
    if not _valid_digest(card_sha256) or digest(raw) != card_sha256:
        raise RecoveryContractError("RECOVERY_CARRIER_CARD_CHANGED")
    card = json.loads(raw)
    record = installation.read()
    if not record or not isinstance(record.get("current"), dict):
        raise RecoveryContractError("RECOVERY_SELECTED_REQUIRED")
    qualify_carrier(installation, record, card)
    if action == "recovery-status":
        pending = record.get("pending")
        if not pending or pending.get("kind") != KIND:
            return {"status": "NO_RECOVERY_OPERATION", "selection_mutated": False}
        validate_pending(pending, record)
        return {"status": pending["state"], "operation_id": pending["id"],
                "completed_entries": sum(row["state"] == "DELETED"
                                         for row in pending["progress"]),
                "total_entries": len(pending["progress"]),
                "blocker": pending["blocker"], "selection_mutated": False}
    if action == "recovery-plan":
        if any(value is not None for value in (
                plan_file, candidate_id, operation_id, audit_receipt_id)):
            raise RecoveryContractError("RECOVERY_ACTION_INPUT_CONFLICT")
        return canonical_bytes(build_plan(installation, card))
    if action == "recovery-approve":
        if not plan_file or any(value is not None for value in (
                candidate_id, operation_id, audit_receipt_id)):
            raise RecoveryContractError("RECOVERY_ACTION_INPUT_CONFLICT")
        return prepare_approval(installation, card, Path(plan_file).read_bytes())
    executor = RecoveryExecutor(installation, card)
    if action == "recovery-execute":
        if not plan_file or not candidate_id or operation_id or audit_receipt_id:
            raise RecoveryContractError("RECOVERY_ACTION_INPUT_CONFLICT")
        return executor.execute(Path(plan_file).read_bytes(), candidate_id)
    if action == "recovery-resume":
        if plan_file or candidate_id or not operation_id:
            raise RecoveryContractError("RECOVERY_ACTION_INPUT_CONFLICT")
        return executor.resume(operation_id, audit_receipt_id=audit_receipt_id)
    raise RecoveryContractError("RECOVERY_ACTION_INVALID")
