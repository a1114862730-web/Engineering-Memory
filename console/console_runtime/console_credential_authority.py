"""Explicit first-time Console local credential enablement (Option 1B) and readback.

Scope:
- Real fresh split_setup delivery registers BOTH:
  1. An owner-profile independent witness in Windows Registry
     (HKEY_USERS\\<owner_sid>\\Software\\EMH\\ConsoleFirstEnable\\<witness_key>)
     flushed via RegFlushKey (winreg.FlushKey); and
  2. A consumable monotonic authority ledger at
     <control_root>\\console-credential-authority.json (epoch=0, DELIVERED_UNENABLED).
- First-time enablement ONLY consumes a pre-existing DELIVERED_UNENABLED
  qualification proven on BOTH the control-root ledger AND the Owner's Registry
  witness; absent witness, wrong user, legacy console-delivery-provenance.json,
  or legacy r28 installations fail closed with zero issuance and zero backfill.
- Every persistence action requires an active module-private trusted-entry
  authorization scope bound to the complete 6-field qualify_carrier identity,
  exact card, control root, and execution identity.
- Write-Ahead transitions strictly persist both disk ISSUING and flushed Owner
  Registry witness ISSUING BEFORE publishing ACL-protected run/write_token bytes
  strictly without replacement semantics (MoveFileEx with MOVEFILE_WRITE_THROUGH).
- Routine gateway accounting never reads or writes the Windows Registry.
- Never modifies selection.json (preserves unmodified r28 schema compatibility).
- Never emits credential bytes into authority files, witnesses, exceptions,
  logs, or command output.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import tempfile

from . import artifact_verification as artifacts
from . import security
from . import setup as setup_mod
from . import windows_installation as windows

AUTHORITY_FILE = "console-credential-authority.json"
LEGACY_PROVENANCE_FILE = "console-delivery-provenance.json"
AUTHORITY_SCHEMA = "EMH_CONSOLE_CREDENTIAL_AUTHORITY_V1"
#: Legacy static provenance schema name retained strictly as a read-only constant
#: (never accepted or auto-backfilled under Option 1B).
PROVENANCE_SCHEMA = "EMH_CONSOLE_DELIVERY_PROVENANCE_V1"
DELIVERY_ANCHOR_SCHEMA = "EMH_CONSOLE_DELIVERY_ANCHOR_V1"
WITNESS_SCHEMA = "EMH_CONSOLE_ENABLEMENT_WITNESS_V1"
CARD_SCHEMA = "EMH_CONSOLE_FIRST_ENABLE_CARD_V1"
TOKEN_FINGERPRINT_DOMAIN = "EMH_CONSOLE_WRITE_TOKEN_V1:"
WITNESS_KEY_DOMAIN = "EMH_CONSOLE_FIRST_ENABLE_WITNESS_V1|"
WITNESS_REGISTRY_SUBKEY = r"Software\EMH\ConsoleFirstEnable"
WITNESS_VALUE_NAME = "record"

#: Module-private capability object required by every persistence point.
#: Compared strictly with `is`, never `==`, and bound only by trusted entry
#: points after carrier qualification and admission checks succeed.
_FIRST_ENABLE_AUTHORIZATION = object()
_ACTIVE_FIRST_ENABLE_SCOPE: ContextVar[dict | None] = ContextVar(
    "emh_console_first_enable_scope", default=None)

_MAX_METADATA_BYTES = 16384
_MAX_WITNESS_BYTES = 8192
_PROVENANCE_CLASSES = frozenset((
    "FRESH_SPLIT_SETUP_DELIVERY",
    "OWNER_VERIFIED_INITIAL_DELIVERY",
))
_DELIVERY_ANCHOR_KEYS = frozenset((
    "schema", "control_root", "control_root_identity", "owner_sid",
    "root_identities", "selection_id", "initial_control_sha256",
    "local_write_operation_id", "genesis_event_digest",
    "console_initially_enabled", "provenance_class", "delivered_by",
))
_CARD_KEYS = frozenset((
    "schema", "operation_id", "owner_sid", "control_root",
    "source_control_sha256", "expected_revision", "root_identities",
    "delivery_anchor_sha256", "carrier", "authorization_ref",
))
_CARRIER_KEYS = frozenset((
    "source_root", "source_commit", "source_tree", "archive_path",
    "archive_sha256", "manifest_sha256", "descriptor_path", "descriptor_sha256",
))
_AUTHORITY_KEYS = frozenset((
    "schema", "control_root", "control_root_identity", "owner_sid",
    "run_root", "run_root_identity", "source_selection_id", "witness_key",
    "delivery_anchor", "delivery_anchor_sha256",
    "epoch", "status", "operation_id", "card_sha256", "authorization_ref",
    "source_control_sha256", "credential_file_identity",
    "credential_fingerprint", "history",
))
_WITNESS_KEYS = frozenset((
    "schema", "witness_key", "owner_sid",
    "control_root", "control_root_identity", "selection_id",
    "initial_control_sha256", "local_write_operation_id",
    "genesis_event_digest", "delivery_anchor_sha256",
    "epoch", "status", "operation_id", "card_sha256",
    "source_control_sha256", "credential_fingerprint",
    "credential_file_identity",
))
_ROOT_IDENTITY_KEYS = frozenset((
    "control", "install_root", "resource_root",
    "data_root", "runtime_root", "config_root",
))
_CARRIER_PROOF_KEYS = frozenset((
    "archive_sha256", "manifest_sha256", "source_commit",
    "source_tree", "root_identity", "exact_artifact_identity",
))


def _fail(code: str, *, durable_effect=None):
    from .installation import InstallationError
    exc = InstallationError(code)
    if durable_effect is not None:
        exc.durable_effect = durable_effect
    raise exc


def _token_fingerprint(token: str) -> str:
    return hashlib.sha256((TOKEN_FINGERPRINT_DOMAIN + token).encode("ascii")).hexdigest()


def _canonical_bytes(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=True, sort_keys=True,
                       separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def _canonical_text(value: dict) -> str:
    return _canonical_bytes(value).decode("ascii")


def _valid_identity_pair(value) -> bool:
    return (isinstance(value, list) and len(value) == 2
            and all(type(n) is int and n >= 0 for n in value)
            and value[1] > 0)


def _valid_root_identities(value) -> bool:
    return (isinstance(value, dict)
            and set(value) == _ROOT_IDENTITY_KEYS
            and all(_valid_identity_pair(v) for v in value.values()))


def _dir_identity(path: Path) -> list[int]:
    info = os.lstat(path)
    if (not stat.S_ISDIR(info.st_mode)
            or path.is_symlink()
            or (getattr(info, "st_file_attributes", 0) & 0x400)
            or info.st_ino <= 0):
        _fail("CONSOLE_CREDENTIAL_ROOT_INVALID")
    return [info.st_dev, info.st_ino]


def compute_witness_key(
    *,
    owner_sid: str,
    selection_id: str,
    initial_control_sha256: str,
    local_write_operation_id: str,
    genesis_event_digest: str,
) -> str:
    """Derive deterministic immutable witness key for one split_setup delivery."""
    material = "|".join((
        owner_sid,
        selection_id,
        initial_control_sha256,
        local_write_operation_id,
        genesis_event_digest,
    ))
    return hashlib.sha256((WITNESS_KEY_DOMAIN + material).encode("utf-8")).hexdigest()


def _record_witness_key(record: dict) -> str:
    local_write = record["guard"]["local_write"]
    return compute_witness_key(
        owner_sid=record["owner_sid"],
        selection_id=record["current"]["selection_id"],
        initial_control_sha256=local_write["source_control_sha256"],
        local_write_operation_id=local_write["operation_id"],
        genesis_event_digest=local_write["initial_state"]["genesis_event_digest"],
    )


class WindowsRegistryWitnessStore:
    """Native Windows Owner-profile witness store bound to HKEY_USERS\\<owner_sid>.

    Calls winreg.FlushKey (Win32 RegFlushKey) after every write and immediately
    reads back the serialized record to confirm persistence before returning.
    """

    def _subkey(self, owner_sid: str, witness_key: str) -> str:
        if (sys.platform != "win32"
                or not isinstance(owner_sid, str)
                or not owner_sid.startswith("S-1-")
                or not artifacts.valid_digest(witness_key)):
            _fail("CONSOLE_CREDENTIAL_WITNESS_OWNER_MISMATCH")
        if windows.current_sid() != owner_sid:
            _fail("CONSOLE_CREDENTIAL_WITNESS_OWNER_MISMATCH")
        return f"{owner_sid}\\{WITNESS_REGISTRY_SUBKEY}\\{witness_key}"

    def read(self, owner_sid: str, witness_key: str) -> dict | None:
        import winreg
        subkey = self._subkey(owner_sid, witness_key)
        try:
            key = winreg.OpenKey(winreg.HKEY_USERS, subkey, 0, winreg.KEY_READ)
        except FileNotFoundError:
            return None
        except OSError:
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        try:
            try:
                raw_text, value_type = winreg.QueryValueEx(key, WITNESS_VALUE_NAME)
            except FileNotFoundError:
                return None
            except OSError:
                _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        finally:
            winreg.CloseKey(key)
        if (value_type != winreg.REG_SZ
                or not isinstance(raw_text, str)
                or len(raw_text.encode("utf-8")) > _MAX_WITNESS_BYTES):
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        try:
            parsed = json.loads(raw_text)
        except Exception:
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        if not isinstance(parsed, dict):
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        return parsed

    def _write_and_flush(self, key, payload: dict) -> None:
        import winreg
        text = _canonical_text(payload)
        if len(text.encode("utf-8")) > _MAX_WITNESS_BYTES:
            _fail("CONSOLE_CREDENTIAL_WITNESS_FLUSH_FAILED")
        try:
            winreg.SetValueEx(key, WITNESS_VALUE_NAME, 0, winreg.REG_SZ, text)
            winreg.FlushKey(key)
            readback, value_type = winreg.QueryValueEx(key, WITNESS_VALUE_NAME)
        except Exception:
            _fail("CONSOLE_CREDENTIAL_WITNESS_FLUSH_FAILED")
        if value_type != winreg.REG_SZ or readback != text:
            _fail("CONSOLE_CREDENTIAL_WITNESS_FLUSH_FAILED")

    def create_initial(self, owner_sid: str, witness_key: str, payload: dict) -> None:
        import winreg
        subkey = self._subkey(owner_sid, witness_key)
        try:
            key = winreg.CreateKeyEx(
                winreg.HKEY_USERS, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE)
        except OSError:
            _fail("CONSOLE_CREDENTIAL_WITNESS_FLUSH_FAILED")
        try:
            try:
                winreg.QueryValueEx(key, WITNESS_VALUE_NAME)
            except FileNotFoundError:
                pass
            else:
                _fail("CONSOLE_CREDENTIAL_WITNESS_ALREADY_EXISTS")
            self._write_and_flush(key, payload)
        finally:
            winreg.CloseKey(key)

    def transition(
        self, owner_sid: str, witness_key: str, *, expected_prior: dict, new_payload: dict
    ) -> None:
        import winreg
        subkey = self._subkey(owner_sid, witness_key)
        try:
            key = winreg.OpenKey(
                winreg.HKEY_USERS, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE)
        except FileNotFoundError:
            _fail("CONSOLE_CREDENTIAL_WITNESS_MISSING_OR_MISMATCHED")
        except OSError:
            _fail("CONSOLE_CREDENTIAL_WITNESS_FLUSH_FAILED")
        try:
            try:
                raw_text, value_type = winreg.QueryValueEx(key, WITNESS_VALUE_NAME)
            except FileNotFoundError:
                _fail("CONSOLE_CREDENTIAL_WITNESS_MISSING_OR_MISMATCHED")
            except OSError:
                _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
            if value_type != winreg.REG_SZ or raw_text != _canonical_text(expected_prior):
                _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
            self._write_and_flush(key, new_payload)
        finally:
            winreg.CloseKey(key)


_WITNESS_STORE: WindowsRegistryWitnessStore = WindowsRegistryWitnessStore()


def _witness_store():
    return _WITNESS_STORE


def _read_protected_json(
    path: Path, *, absent_code: str | None, invalid_code: str
) -> tuple[dict | None, str | None, list[int] | None]:
    if not path.exists() and not path.is_symlink():
        if absent_code is not None:
            _fail(absent_code)
        return None, None, None
    try:
        if sys.platform == "win32":
            windows.assert_regular(path.parent)
            windows.assert_acl(path.parent)
        raw, file_identity = setup_mod._read_verified_single_object(
            path, max_bytes=_MAX_METADATA_BYTES, code=invalid_code,
            private_owner_sid=None)
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        code = getattr(exc, "code", None)
        _fail(code if isinstance(code, str) and code.startswith("CONSOLE_") else invalid_code)
    if not isinstance(parsed, dict):
        _fail(invalid_code)
    return parsed, artifacts.digest_bytes(raw), file_identity


def _publish_no_replace(tmp_path: Path, target_path: Path, *, exists_code: str) -> None:
    """Publish tmp_path to target_path without replacing an existing target."""
    if sys.platform == "win32":
        import pywintypes
        import win32file
        try:
            # MOVEFILE_WRITE_THROUGH (8) without MOVEFILE_REPLACE_EXISTING (1):
            # fails atomically if target_path exists, preserving original bytes and inode.
            win32file.MoveFileEx(os.fspath(tmp_path), os.fspath(target_path), 8)
        except pywintypes.error as exc:
            if exc.winerror in (80, 183):  # ERROR_FILE_EXISTS / ERROR_ALREADY_EXISTS
                _fail(exists_code)
            raise
        return
    try:
        os.link(os.fspath(tmp_path), os.fspath(target_path))
    except FileExistsError:
        _fail(exists_code)
    os.unlink(os.fspath(tmp_path))


def _atomic_write_authority(
    path: Path,
    payload: dict,
    *,
    expected_absent: bool = False,
    expected_prior_sha256: str | None = None,
    expected_prior_identity: list[int] | None = None,
) -> None:
    raw = _canonical_bytes(payload)
    tmp = path.with_name("%s.tmp-%d-%s" % (path.name, os.getpid(), secrets.token_hex(6)))
    try:
        fd = os.open(os.fspath(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        if sys.platform == "win32":
            security._harden_private_file(tmp)
        if expected_absent:
            _publish_no_replace(
                tmp, path, exists_code="CONSOLE_CREDENTIAL_AUTHORITY_APPEARED_UNOVERWRITTEN")
        else:
            if expected_prior_sha256 is not None or expected_prior_identity is not None:
                _existing, prior_sha, prior_id = _read_protected_json(
                    path, absent_code="CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN",
                    invalid_code="CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
                if ((expected_prior_sha256 is not None and prior_sha != expected_prior_sha256)
                        or (expected_prior_identity is not None and prior_id != expected_prior_identity)):
                    _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
            os.replace(os.fspath(tmp), os.fspath(path))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _atomic_write_private_token(
    roots, token: str, owner_sid: str, *, _before_publish_hook=None
) -> list[int]:
    """Create, ACL-harden, fsync, and publish ACL-protected credential bytes without replacement."""
    token_path = roots.run_root / setup_mod._CONSOLE_WRITE_TOKEN_FILE
    tmp = token_path.with_name(
        "%s.tmp-%d-%s" % (token_path.name, os.getpid(), secrets.token_hex(8)))
    try:
        fd = os.open(os.fspath(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        security._harden_private_file(tmp)
        with open(tmp, "w", encoding="ascii", newline="") as handle:
            handle.write(token + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if _before_publish_hook is not None:
            _before_publish_hook(token_path)
        _publish_no_replace(
            tmp, token_path, exists_code="CONSOLE_CREDENTIAL_TARGET_APPEARED_UNOVERWRITTEN")
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    verified = setup_mod._read_verified_console_write_token(roots, owner_sid)
    if verified is None or verified[0] != token:
        _fail("CONSOLE_CREDENTIAL_POST_WRITE_VERIFICATION_FAILED")
    return verified[1]


def validate_card(card) -> dict:
    from . import installation as i
    if (not isinstance(card, dict)
            or set(card) != _CARD_KEYS
            or card["schema"] != CARD_SCHEMA
            or not i._identifier(card["operation_id"])
            or not isinstance(card["owner_sid"], str) or not card["owner_sid"]
            or not isinstance(card["control_root"], str) or not Path(card["control_root"]).is_absolute()
            or not artifacts.valid_digest(card["source_control_sha256"])
            or type(card["expected_revision"]) is not int or card["expected_revision"] < 1
            or not _valid_root_identities(card["root_identities"])
            or not artifacts.valid_digest(card["delivery_anchor_sha256"])
            or not isinstance(card["authorization_ref"], str) or not card["authorization_ref"].strip()):
        _fail("CONSOLE_FIRST_ENABLE_CARD_INVALID")
    c = card["carrier"]
    if (not isinstance(c, dict)
            or set(c) != _CARRIER_KEYS
            or any(not isinstance(c[k], str) or not c[k] for k in ("source_root", "archive_path", "descriptor_path"))
            or any(not Path(c[k]).is_absolute() for k in ("source_root", "archive_path", "descriptor_path"))
            or not isinstance(c["source_commit"], str) or len(c["source_commit"]) != 40
            or not isinstance(c["source_tree"], str) or len(c["source_tree"]) != 40
            or any(not artifacts.valid_digest(c[k]) for k in ("archive_sha256", "manifest_sha256", "descriptor_sha256"))):
        _fail("CONSOLE_FIRST_ENABLE_CARRIER_INVALID")
    return card


def _validate_delivery_anchor(
    anchor, *, manager, record: dict, actual_identities: dict, expected_digest: str
) -> str:
    local_write = record["guard"]["local_write"]
    ctrl_id = _dir_identity(manager.root)
    if (not isinstance(anchor, dict)
            or set(anchor) != _DELIVERY_ANCHOR_KEYS
            or anchor["schema"] != DELIVERY_ANCHOR_SCHEMA
            or anchor["console_initially_enabled"] is not False
            or anchor["provenance_class"] not in _PROVENANCE_CLASSES
            or not isinstance(anchor["delivered_by"], str) or not anchor["delivered_by"].strip()
            or not isinstance(anchor["control_root"], str)
            or windows.path_key(anchor["control_root"]) != windows.path_key(manager.root)
            or anchor["control_root_identity"] != ctrl_id
            or anchor["owner_sid"] != record["owner_sid"]
            or anchor["root_identities"] != actual_identities
            or anchor["root_identities"] != local_write["root_identities"]
            or anchor["selection_id"] != record["current"]["selection_id"]
            or anchor["local_write_operation_id"] != local_write["operation_id"]
            or anchor["genesis_event_digest"] != local_write["initial_state"]["genesis_event_digest"]
            or anchor["initial_control_sha256"] != local_write["source_control_sha256"]):
        _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
    actual_digest = artifacts.digest_bytes(_canonical_bytes(anchor))
    if actual_digest != expected_digest:
        _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
    return actual_digest


def _validate_authority_record(
    authority: dict, *, manager, record: dict, roots, actual_identities: dict, witness_key: str
) -> dict:
    from . import installation as i
    ctrl_id = _dir_identity(manager.root)
    run_id = _dir_identity(roots.run_root)
    if (not isinstance(authority, dict)
            or set(authority) != _AUTHORITY_KEYS
            or authority["schema"] != AUTHORITY_SCHEMA
            or type(authority["epoch"]) is not int or authority["epoch"] < 0
            or not isinstance(authority["history"], list)
            or len(authority["history"]) > 1
            or authority["witness_key"] != witness_key
            or not artifacts.valid_digest(authority["delivery_anchor_sha256"])
            or windows.path_key(authority["control_root"]) != windows.path_key(manager.root)
            or authority["control_root_identity"] != ctrl_id
            or windows.path_key(authority["run_root"]) != windows.path_key(roots.run_root)
            or authority["run_root_identity"] != run_id
            or authority["owner_sid"] != record["owner_sid"]
            or authority["source_selection_id"] != record["current"]["selection_id"]):
        _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
    _validate_delivery_anchor(
        authority["delivery_anchor"], manager=manager, record=record,
        actual_identities=actual_identities,
        expected_digest=authority["delivery_anchor_sha256"],
    )
    status = authority["status"]
    if status == "DELIVERED_UNENABLED":
        if (authority["epoch"] != 0
                or authority["operation_id"] is not None
                or authority["card_sha256"] is not None
                or authority["authorization_ref"] is not None
                or authority["source_control_sha256"] is not None
                or authority["credential_file_identity"] is not None
                or authority["credential_fingerprint"] is not None
                or authority["history"] != []):
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
    elif status in ("ISSUING", "INITIALIZED"):
        if (authority["epoch"] != 1
                or not i._identifier(authority["operation_id"])
                or not artifacts.valid_digest(authority["card_sha256"])
                or not isinstance(authority["authorization_ref"], str)
                or not authority["authorization_ref"].strip()
                or not artifacts.valid_digest(authority["source_control_sha256"])
                or not artifacts.valid_digest(authority["credential_fingerprint"])
                or len(authority["history"]) != 1):
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        if status == "ISSUING" and authority["credential_file_identity"] is not None:
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        if status == "INITIALIZED" and not _valid_identity_pair(authority["credential_file_identity"]):
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
    return authority


def _validate_witness_record(
    witness: dict, *, manager, record: dict, witness_key: str, expected_anchor_sha256: str
) -> dict:
    from . import installation as i
    local_write = record["guard"]["local_write"]
    ctrl_id = _dir_identity(manager.root)
    if (not isinstance(witness, dict)
            or set(witness) != _WITNESS_KEYS
            or witness["schema"] != WITNESS_SCHEMA
            or witness["witness_key"] != witness_key
            or witness["owner_sid"] != record["owner_sid"]
            or not isinstance(witness["control_root"], str)
            or windows.path_key(witness["control_root"]) != windows.path_key(manager.root)
            or witness["control_root_identity"] != ctrl_id
            or witness["selection_id"] != record["current"]["selection_id"]
            or witness["initial_control_sha256"] != local_write["source_control_sha256"]
            or witness["local_write_operation_id"] != local_write["operation_id"]
            or witness["genesis_event_digest"] != local_write["initial_state"]["genesis_event_digest"]
            or not artifacts.valid_digest(witness["delivery_anchor_sha256"])
            or witness["delivery_anchor_sha256"] != expected_anchor_sha256
            or type(witness["epoch"]) is not int or witness["epoch"] < 0):
        _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
    status = witness["status"]
    if status == "DELIVERED_UNENABLED":
        if (witness["epoch"] != 0
                or witness["operation_id"] is not None
                or witness["card_sha256"] is not None
                or witness["source_control_sha256"] is not None
                or witness["credential_fingerprint"] is not None
                or witness["credential_file_identity"] is not None):
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
    elif status in ("ISSUING", "INITIALIZED"):
        if (witness["epoch"] != 1
                or not i._identifier(witness["operation_id"])
                or not artifacts.valid_digest(witness["card_sha256"])
                or not artifacts.valid_digest(witness["source_control_sha256"])
                or not artifacts.valid_digest(witness["credential_fingerprint"])):
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        if status == "ISSUING" and witness["credential_file_identity"] is not None:
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        if status == "INITIALIZED" and not _valid_identity_pair(witness["credential_file_identity"]):
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
    return witness


def _verify_matching_token(roots, owner_sid: str, authority: dict) -> tuple[bool, list[int] | None]:
    try:
        verified = setup_mod._read_verified_console_write_token(roots, owner_sid)
    except Exception:
        return False, None
    if verified is None:
        return False, None
    token, file_identity = verified
    if _token_fingerprint(token) != authority["credential_fingerprint"]:
        return False, None
    expected_id = authority.get("credential_file_identity")
    if expected_id is not None and file_identity != expected_id:
        return False, None
    return True, file_identity


def _assert_same_consumption(authority: dict, witness: dict) -> None:
    if (authority["operation_id"] != witness["operation_id"]
            or authority["card_sha256"] != witness["card_sha256"]
            or authority["source_control_sha256"] != witness["source_control_sha256"]
            or authority["credential_fingerprint"] != witness["credential_fingerprint"]):
        _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")


def _console_task_targets_other_installation(task, manager_root: Path, roots) -> bool:
    """Return True only when an observed Console task unambiguously binds a different installation."""
    if not isinstance(task, dict):
        return False
    actions = task.get("actions")
    if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
        return False
    action_path = actions[0].get("path")
    arguments = actions[0].get("arguments")
    if (not isinstance(action_path, str) or not action_path
            or not isinstance(arguments, list)
            or any(not isinstance(item, str) for item in arguments)):
        return False
    flags: dict[str, list[str]] = {
        "--installation-control-root": [],
        "--run-dir": [],
        "--canonical-root": [],
    }
    for idx, arg in enumerate(arguments):
        if arg in flags:
            if idx + 1 >= len(arguments):
                return False
            flags[arg].append(arguments[idx + 1])
    if any(len(values) != 1 for values in flags.values()):
        return False
    observed_paths = [flags["--installation-control-root"][0], flags["--run-dir"][0], flags["--canonical-root"][0]]
    if any(not p or not Path(p).is_absolute() or ".." in Path(p).parts for p in observed_paths):
        return False
    own_keys = {
        windows.path_key(manager_root),
        windows.path_key(roots.run_root),
        windows.path_key(roots.canonical_root),
        windows.path_key(roots.install_root),
    }
    observed_keys = {windows.path_key(p) for p in observed_paths}
    observed_keys.add(windows.path_key(Path(action_path).parent))
    return observed_keys.isdisjoint(own_keys)


def _require_no_console_task(manager, roots) -> None:
    """Require real task observation and fail closed if unavailable or matching/ambiguous."""
    from . import installation as i
    observe = getattr(getattr(manager, "scheduler", None), "observe", None)
    if not callable(observe):
        _fail("CONSOLE_TASK_OBSERVATION_REQUIRED")
    try:
        task = observe(i.CONSOLE_TASK)
    except Exception:
        _fail("CONSOLE_TASK_OBSERVATION_REQUIRED")
    if task is not None and not _console_task_targets_other_installation(task, manager.root, roots):
        _fail("CONSOLE_ENABLEMENT_HISTORY_UNKNOWN_OWNER_RULING_REQUIRED")


def register_initial_delivery(
    manager,
    record: dict,
    *,
    delivered_by: str,
    provenance_class: str = "FRESH_SPLIT_SETUP_DELIVERY",
    expected_operation_id: str | None = None,
    _crash_hook=None,
) -> dict:
    """Register Option 1B initial unenabled qualification during fresh split_setup delivery.

    Must ONLY be called during a provably fresh V1 -> V2 local_write delivery
    (never on written=False Setup reentry, pre-existing state, legacy r28, or relocation).
    Writes Owner Registry witness (with RegFlushKey) and control-root authority
    ledger (no-replace + fsync), both at epoch=0 / status=DELIVERED_UNENABLED.
    """
    from . import committed_upgrade as upgrade, installation as i
    if (provenance_class not in _PROVENANCE_CLASSES
            or not isinstance(delivered_by, str) or not delivered_by.strip()):
        _fail("CONSOLE_DELIVERY_REGISTRATION_INVALID")

    with manager.locked():
        current = manager.read()
        if current is None or current != record:
            _fail("CONSOLE_DELIVERY_REGISTRATION_BINDING_CHANGED")
        if current["owner_sid"] != windows.current_sid():
            _fail("CONSOLE_CREDENTIAL_WITNESS_OWNER_MISMATCH")
        try:
            upgrade.normal_source(current)
        except Exception:
            _fail("CONSOLE_FIRST_ENABLE_REQUIRES_UNUPGRADED_SPLIT_SETUP")

        actual_identities = i._setup_root_identities(manager.root, current["current"])
        local_write = current["guard"]["local_write"]
        if actual_identities != local_write["root_identities"]:
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        if expected_operation_id is not None and local_write["operation_id"] != expected_operation_id:
            _fail("CONSOLE_DELIVERY_REGISTRATION_OPERATION_MISMATCH")

        roots = i._setup_roots(current["current"])
        _require_no_console_task(manager, roots)
        token_path = roots.run_root / setup_mod._CONSOLE_WRITE_TOKEN_FILE
        if token_path.exists() or token_path.is_symlink():
            _fail("CONSOLE_CREDENTIAL_EXISTING_UNTRACKED_OWNER_RULING_REQUIRED")

        legacy_prov = manager.root / LEGACY_PROVENANCE_FILE
        if legacy_prov.exists() or legacy_prov.is_symlink():
            _fail("CONSOLE_ENABLEMENT_HISTORY_UNKNOWN_OWNER_RULING_REQUIRED")

        authority_path = manager.root / AUTHORITY_FILE
        if authority_path.exists() or authority_path.is_symlink():
            _fail("CONSOLE_CREDENTIAL_AUTHORITY_APPEARED_UNOVERWRITTEN")

        owner_sid = current["owner_sid"]
        witness_key = _record_witness_key(current)
        store = _witness_store()
        if store.read(owner_sid, witness_key) is not None:
            _fail("CONSOLE_CREDENTIAL_WITNESS_ALREADY_EXISTS")

        ctrl_id = _dir_identity(manager.root)
        run_id = _dir_identity(roots.run_root)
        delivery_anchor = {
            "schema": DELIVERY_ANCHOR_SCHEMA,
            "control_root": str(manager.root),
            "control_root_identity": ctrl_id,
            "owner_sid": owner_sid,
            "root_identities": copy.deepcopy(local_write["root_identities"]),
            "selection_id": current["current"]["selection_id"],
            "initial_control_sha256": local_write["source_control_sha256"],
            "local_write_operation_id": local_write["operation_id"],
            "genesis_event_digest": local_write["initial_state"]["genesis_event_digest"],
            "console_initially_enabled": False,
            "provenance_class": provenance_class,
            "delivered_by": delivered_by.strip(),
        }
        anchor_sha256 = artifacts.digest_bytes(_canonical_bytes(delivery_anchor))

        witness_record = {
            "schema": WITNESS_SCHEMA,
            "witness_key": witness_key,
            "owner_sid": owner_sid,
            "control_root": str(manager.root),
            "control_root_identity": ctrl_id,
            "selection_id": current["current"]["selection_id"],
            "initial_control_sha256": local_write["source_control_sha256"],
            "local_write_operation_id": local_write["operation_id"],
            "genesis_event_digest": local_write["initial_state"]["genesis_event_digest"],
            "delivery_anchor_sha256": anchor_sha256,
            "epoch": 0,
            "status": "DELIVERED_UNENABLED",
            "operation_id": None,
            "card_sha256": None,
            "source_control_sha256": None,
            "credential_fingerprint": None,
            "credential_file_identity": None,
        }
        authority_record = {
            "schema": AUTHORITY_SCHEMA,
            "control_root": str(manager.root),
            "control_root_identity": ctrl_id,
            "owner_sid": owner_sid,
            "run_root": str(roots.run_root),
            "run_root_identity": run_id,
            "source_selection_id": current["current"]["selection_id"],
            "witness_key": witness_key,
            "delivery_anchor": delivery_anchor,
            "delivery_anchor_sha256": anchor_sha256,
            "epoch": 0,
            "status": "DELIVERED_UNENABLED",
            "operation_id": None,
            "card_sha256": None,
            "authorization_ref": None,
            "source_control_sha256": None,
            "credential_file_identity": None,
            "credential_fingerprint": None,
            "history": [],
        }

        # Register independent Owner Registry witness first (with RegFlushKey).
        store.create_initial(owner_sid, witness_key, witness_record)
        if _crash_hook is not None:
            _crash_hook("AFTER_DELIVERY_WITNESS")

        # Register control-root authority ledger strictly without replacement.
        _atomic_write_authority(authority_path, authority_record, expected_absent=True)
        if _crash_hook is not None:
            _crash_hook("AFTER_DELIVERY_DISK")

        return {
            "status": "DELIVERED_UNENABLED",
            "registered": True,
            "delivery_anchor_sha256": anchor_sha256,
            "witness_key": witness_key,
            "witness_flushed": True,
        }


def readback_initial_delivery(manager, record: dict) -> dict:
    """Strictly read-only readback for Setup reentry (NEVER writes or backfills).

    - Both disk and witness absent -> NOT_REGISTERED (zero backfill).
    - Exactly one side present -> fails closed CONSOLE_DELIVERY_REGISTRATION_INCOMPLETE.
    - Both sides present -> verifies identical installation & delivery anchor binding.
    """
    from . import installation as i
    with manager.locked():
        current = manager.read()
        if current is None or "local_write" not in current.get("guard", {}):
            _fail("CONSOLE_FIRST_ENABLE_REQUIRES_UNUPGRADED_SPLIT_SETUP")
        owner_sid = current["owner_sid"]
        if owner_sid != windows.current_sid():
            _fail("CONSOLE_CREDENTIAL_WITNESS_OWNER_MISMATCH")
        roots = i._setup_roots(current["current"])
        actual_identities = i._setup_root_identities(manager.root, current["current"])
        witness_key = _record_witness_key(current)

        authority_path = manager.root / AUTHORITY_FILE
        authority, _auth_sha, _auth_id = _read_protected_json(
            authority_path, absent_code=None,
            invalid_code="CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        witness = _witness_store().read(owner_sid, witness_key)

        if authority is None and witness is None:
            return {
                "status": "NOT_REGISTERED",
                "registered": False,
                "witness_key": witness_key,
            }
        if authority is None or witness is None:
            _fail("CONSOLE_DELIVERY_REGISTRATION_INCOMPLETE")

        authority = _validate_authority_record(
            authority, manager=manager, record=current, roots=roots,
            actual_identities=actual_identities, witness_key=witness_key)
        witness = _validate_witness_record(
            witness, manager=manager, record=current, witness_key=witness_key,
            expected_anchor_sha256=authority["delivery_anchor_sha256"])

        return {
            "status": "READBACK_MATCHED",
            "registered": False,
            "delivery_anchor_sha256": authority["delivery_anchor_sha256"],
            "witness_key": witness_key,
            "authority_status": authority["status"],
            "witness_status": witness["status"],
        }


def qualify(manager, card, *, child: bool) -> dict:
    """Verify the exact qualified management carrier (never impersonating old r28)."""
    from . import selected_artifact_recovery as carrier
    record = manager.read()
    if not record or "current" not in record:
        _fail("CONTROL_RECORD_MISSING")
    return carrier.qualify_carrier(
        manager, record, card["carrier"], child=child,
        allow_registered_worktree=True, management_images=True)


def _validate_carrier_proof(card: dict, carrier_proof: dict) -> dict:
    """Require complete qualify_carrier identity proof before any persistence."""
    from . import selected_artifact_recovery as carrier
    if (not isinstance(carrier_proof, dict)
            or set(carrier_proof) != _CARRIER_PROOF_KEYS
            or not artifacts.valid_digest(carrier_proof["archive_sha256"])
            or not artifacts.valid_digest(carrier_proof["manifest_sha256"])
            or not artifacts.valid_digest(carrier_proof["exact_artifact_identity"])
            or carrier_proof["archive_sha256"] != card["carrier"]["archive_sha256"]
            or carrier_proof["manifest_sha256"] != card["carrier"]["manifest_sha256"]
            or carrier_proof["source_commit"] != card["carrier"]["source_commit"]
            or carrier_proof["source_tree"] != card["carrier"]["source_tree"]):
        _fail("CONSOLE_FIRST_ENABLE_AUTHORIZATION_REQUIRED")
    try:
        carrier.validate_identity(carrier_proof["root_identity"])
        expected_exact = carrier.carrier_identity(carrier_proof)
    except Exception:
        _fail("CONSOLE_FIRST_ENABLE_AUTHORIZATION_REQUIRED")
    if carrier_proof["exact_artifact_identity"] != expected_exact:
        _fail("CONSOLE_FIRST_ENABLE_AUTHORIZATION_REQUIRED")
    return carrier_proof


@contextmanager
def _verified_authorization_scope(manager, card: dict, card_sha256: str, carrier_proof: dict):
    """Bind verified trusted-entry authorization strictly to this execution and card."""
    from . import installation as i
    validate_card(card)
    if not artifacts.valid_digest(card_sha256):
        _fail("CONSOLE_FIRST_ENABLE_AUTHORIZATION_REQUIRED")
    _validate_carrier_proof(card, carrier_proof)
    bound = {
        "capability": _FIRST_ENABLE_AUTHORIZATION,
        "execution": i._execution_identity(),
        "control_root": manager.root.resolve(),
        "card": copy.deepcopy(card),
        "card_sha256": card_sha256,
        "carrier_proof": copy.deepcopy(carrier_proof),
    }
    token = _ACTIVE_FIRST_ENABLE_SCOPE.set(bound)
    try:
        yield bound
    finally:
        _ACTIVE_FIRST_ENABLE_SCOPE.reset(token)


def _require_verified_authorization(manager, card: dict, card_sha256: str) -> dict:
    """Fail closed before any persistence unless trusted-entry authorization is active."""
    from . import installation as i
    bound = _ACTIVE_FIRST_ENABLE_SCOPE.get()
    if (not isinstance(bound, dict)
            or bound.get("capability") is not _FIRST_ENABLE_AUTHORIZATION
            or bound.get("execution") != i._execution_identity()
            or bound.get("control_root") != manager.root.resolve()
            or bound.get("card") != card
            or bound.get("card_sha256") != card_sha256):
        _fail("CONSOLE_FIRST_ENABLE_AUTHORIZATION_REQUIRED")
    _validate_carrier_proof(card, bound.get("carrier_proof"))
    return bound


def initialize_console_credential(
    manager,
    card: dict,
    *,
    card_sha256: str,
    _crash_hook=None,
    _before_token_publish_hook=None,
) -> dict:
    """Consume Option 1B dual delivery qualification once to establish run/write_token, or read back same operation."""
    from . import committed_upgrade as upgrade, installation as i
    validate_card(card)
    if not artifacts.valid_digest(card_sha256):
        _fail("CONSOLE_FIRST_ENABLE_CARD_DIGEST_INVALID")
    bound_auth = _require_verified_authorization(manager, card, card_sha256)

    with manager.locked():
        # Re-verify trusted-entry authorization inside the exclusive control lock.
        _require_verified_authorization(manager, card, card_sha256)
        record = manager.read()
        if record is None:
            _fail("CONTROL_RECORD_MISSING")
        actual_control_sha = artifacts.digest_file(manager.root / i.RECORD)
        if (windows.path_key(card["control_root"]) != windows.path_key(manager.root)
                or record["owner_sid"] != windows.current_sid()
                or card["owner_sid"] != record["owner_sid"]
                or actual_control_sha != card["source_control_sha256"]
                or record.get("guard", {}).get("revision") != card["expected_revision"]):
            _fail("CONSOLE_FIRST_ENABLE_BINDING_CHANGED")

        try:
            upgrade.normal_source(record)
        except Exception:
            _fail("CONSOLE_FIRST_ENABLE_REQUIRES_UNUPGRADED_SPLIT_SETUP")

        actual_identities = i._setup_root_identities(manager.root, record["current"])
        if (actual_identities != record["guard"]["local_write"]["root_identities"]
                or actual_identities != card["root_identities"]):
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")

        roots = i._setup_roots(record["current"])
        _require_no_console_task(manager, roots)
        owner_sid = record["owner_sid"]
        witness_key = _record_witness_key(record)
        store = _witness_store()

        authority_path = manager.root / AUTHORITY_FILE
        authority, auth_sha, auth_file_id = _read_protected_json(
            authority_path, absent_code=None,
            invalid_code="CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        witness = store.read(owner_sid, witness_key)

        execution_meta = {
            "interpreter": str(Path(sys.executable).resolve()),
            "module_path": str(Path(__file__).resolve()),
            "carrier_archive_sha256": card["carrier"]["archive_sha256"],
            "carrier_manifest_sha256": card["carrier"]["manifest_sha256"],
            "carrier_qualified": True,
            "carrier_proof_keys": sorted(str(k) for k in bound_auth["carrier_proof"]),
            "witness_key": witness_key,
        }

        # Case 0: Presence matrix across disk authority and Owner Registry witness.
        if authority is None and witness is None:
            # Includes legacy r28, old checkpoints, and legacy console-delivery-provenance.json alone.
            _fail("CONSOLE_ENABLEMENT_HISTORY_UNKNOWN_OWNER_RULING_REQUIRED")
        if authority is None and witness is not None:
            # Disk authority missing while Owner Registry witness exists!
            if isinstance(witness, dict) and witness.get("status") in ("ISSUING", "INITIALIZED"):
                _fail("CONSOLE_ENABLEMENT_HISTORY_ROLLBACK_OR_LOSS_DETECTED")
            _fail("CONSOLE_ENABLEMENT_HISTORY_UNKNOWN_OWNER_RULING_REQUIRED")
        if authority is not None and witness is None:
            # Disk authority exists but Owner Registry witness is missing (profile wiped / wrong user / incomplete).
            if isinstance(authority, dict) and authority.get("status") == "DELIVERED_UNENABLED":
                _fail("CONSOLE_CREDENTIAL_WITNESS_MISSING_OR_MISMATCHED")
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")

        # Both disk authority and Owner Registry witness exist: validate both strictly.
        authority = _validate_authority_record(
            authority, manager=manager, record=record, roots=roots,
            actual_identities=actual_identities, witness_key=witness_key)
        witness = _validate_witness_record(
            witness, manager=manager, record=record, witness_key=witness_key,
            expected_anchor_sha256=authority["delivery_anchor_sha256"])

        if authority["delivery_anchor_sha256"] != card["delivery_anchor_sha256"]:
            _fail("CONSOLE_ENABLEMENT_HISTORY_UNKNOWN_OWNER_RULING_REQUIRED")

        a_status = authority["status"]
        w_status = witness["status"]

        if a_status == "REVOKED" or w_status == "REVOKED":
            _fail("CONSOLE_CREDENTIAL_HISTORY_DENIES_FIRST_ENABLE")

        # Pair B: Project directory rolled back to epoch=0 DELIVERED_UNENABLED while witness moved on!
        if a_status == "DELIVERED_UNENABLED" and w_status in ("ISSUING", "INITIALIZED"):
            _fail("CONSOLE_ENABLEMENT_HISTORY_ROLLBACK_DETECTED")

        # Pair C: Crashed after Step 1 (disk ISSUING), BEFORE Step 2 (witness ISSUING) and BEFORE token.
        if a_status == "ISSUING" and w_status == "DELIVERED_UNENABLED":
            if (authority["operation_id"] != card["operation_id"]
                    or authority["card_sha256"] != card_sha256):
                _fail("CONSOLE_CREDENTIAL_ISSUANCE_IN_PROGRESS_OTHER_OPERATION")
            _fail("CONSOLE_CREDENTIAL_ISSUANCE_INTERRUPTED")

        # Pair D: Both disk & witness are ISSUING (crashed after Step 2 or after Step 3).
        if a_status == "ISSUING" and w_status == "ISSUING":
            _assert_same_consumption(authority, witness)
            if (authority["operation_id"] != card["operation_id"]
                    or authority["card_sha256"] != card_sha256):
                _fail("CONSOLE_CREDENTIAL_ISSUANCE_IN_PROGRESS_OTHER_OPERATION")
            matched, file_id = _verify_matching_token(roots, owner_sid, authority)
            if matched and file_id is not None:
                _require_verified_authorization(manager, card, card_sha256)
                committed = copy.deepcopy(authority)
                committed["status"] = "INITIALIZED"
                committed["credential_file_identity"] = file_id
                committed["history"][-1]["completed"] = True
                _atomic_write_authority(
                    authority_path, committed, expected_absent=False,
                    expected_prior_sha256=auth_sha,
                    expected_prior_identity=auth_file_id)
                _require_verified_authorization(manager, card, card_sha256)
                committed_witness = copy.deepcopy(witness)
                committed_witness["status"] = "INITIALIZED"
                committed_witness["credential_file_identity"] = file_id
                store.transition(
                    owner_sid, witness_key,
                    expected_prior=witness, new_payload=committed_witness)
                return {
                    "status": "INITIALIZED_COMPLETED_FROM_ISSUING",
                    "written": False,
                    "epoch": committed["epoch"],
                    "operation_id": card["operation_id"],
                    "card_sha256": card_sha256,
                    "execution": execution_meta,
                }
            _fail("CONSOLE_CREDENTIAL_ISSUANCE_INTERRUPTED")

        # Pair E: Disk INITIALIZED, witness still ISSUING (crashed after Step 4, before Step 5).
        if a_status == "INITIALIZED" and w_status == "ISSUING":
            _assert_same_consumption(authority, witness)
            matched, file_id = _verify_matching_token(roots, owner_sid, authority)
            if not matched or file_id is None:
                _fail("CONSOLE_CREDENTIAL_PREVIOUSLY_ENABLED_MISSING_OR_MISMATCHED")
            if (authority["operation_id"] == card["operation_id"]
                    and authority["card_sha256"] == card_sha256
                    and authority["source_control_sha256"] == actual_control_sha):
                _require_verified_authorization(manager, card, card_sha256)
                committed_witness = copy.deepcopy(witness)
                committed_witness["status"] = "INITIALIZED"
                committed_witness["credential_file_identity"] = file_id
                store.transition(
                    owner_sid, witness_key,
                    expected_prior=witness, new_payload=committed_witness)
                return {
                    "status": "INITIALIZED_COMPLETED_FROM_ISSUING",
                    "written": False,
                    "epoch": authority["epoch"],
                    "operation_id": card["operation_id"],
                    "card_sha256": card_sha256,
                    "execution": execution_meta,
                }
            _fail("CONSOLE_CREDENTIAL_ALREADY_INITIALIZED",
                  durable_effect={"existing_valid": True, "epoch": authority["epoch"]})

        # Pair F: Steady state — BOTH disk & witness are INITIALIZED.
        if a_status == "INITIALIZED" and w_status == "INITIALIZED":
            _assert_same_consumption(authority, witness)
            if authority["credential_file_identity"] != witness["credential_file_identity"]:
                _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
            matched, _file_id = _verify_matching_token(roots, owner_sid, authority)
            if not matched:
                _fail("CONSOLE_CREDENTIAL_PREVIOUSLY_ENABLED_MISSING_OR_MISMATCHED")
            if (authority["operation_id"] == card["operation_id"]
                    and authority["card_sha256"] == card_sha256
                    and authority["source_control_sha256"] == actual_control_sha):
                return {
                    "status": "ALREADY_INITIALIZED",
                    "written": False,
                    "epoch": authority["epoch"],
                    "operation_id": card["operation_id"],
                    "card_sha256": card_sha256,
                    "execution": execution_meta,
                }
            _fail("CONSOLE_CREDENTIAL_ALREADY_INITIALIZED",
                  durable_effect={"existing_valid": True, "epoch": authority["epoch"]})

        # Pair A: BOTH disk & witness explicitly assert epoch=0 DELIVERED_UNENABLED!
        if not (a_status == "DELIVERED_UNENABLED" and w_status == "DELIVERED_UNENABLED"):
            _fail("CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")

        # Existing untracked write_token is never overwritten.
        token_path = roots.run_root / setup_mod._CONSOLE_WRITE_TOKEN_FILE
        if token_path.exists() or token_path.is_symlink():
            _fail("CONSOLE_CREDENTIAL_EXISTING_UNTRACKED_OWNER_RULING_REQUIRED")

        # Write-Ahead Step 1: CAS-consume disk DELIVERED_UNENABLED -> ISSUING (epoch=1).
        _require_verified_authorization(manager, card, card_sha256)
        token = secrets.token_hex(security.TOKEN_BYTES)
        fingerprint = _token_fingerprint(token)
        issuing_authority = copy.deepcopy(authority)
        issuing_authority.update({
            "epoch": 1,
            "status": "ISSUING",
            "operation_id": card["operation_id"],
            "card_sha256": card_sha256,
            "authorization_ref": card["authorization_ref"],
            "source_control_sha256": actual_control_sha,
            "credential_file_identity": None,
            "credential_fingerprint": fingerprint,
            "history": [
                {
                    "epoch": 1,
                    "action": "FIRST_ENABLE",
                    "operation_id": card["operation_id"],
                    "card_sha256": card_sha256,
                    "authorization_ref": card["authorization_ref"],
                    "delivery_anchor_sha256": authority["delivery_anchor_sha256"],
                    "credential_fingerprint": fingerprint,
                    "completed": False,
                }
            ],
        })
        _atomic_write_authority(
            authority_path, issuing_authority, expected_absent=False,
            expected_prior_sha256=auth_sha,
            expected_prior_identity=auth_file_id)
        _issuing_disk, issuing_sha, issuing_file_id = _read_protected_json(
            authority_path, absent_code="CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN",
            invalid_code="CONSOLE_CREDENTIAL_CONTINUITY_UNKNOWN")
        if _crash_hook is not None:
            _crash_hook("AFTER_DISK_ISSUING")

        # Write-Ahead Step 2: reliably persist & flush Owner Registry witness ISSUING BEFORE publishing token!
        _require_verified_authorization(manager, card, card_sha256)
        issuing_witness = copy.deepcopy(witness)
        issuing_witness.update({
            "epoch": 1,
            "status": "ISSUING",
            "operation_id": card["operation_id"],
            "card_sha256": card_sha256,
            "source_control_sha256": actual_control_sha,
            "credential_fingerprint": fingerprint,
            "credential_file_identity": None,
        })
        store.transition(
            owner_sid, witness_key,
            expected_prior=witness, new_payload=issuing_witness)
        if _crash_hook is not None:
            _crash_hook("AFTER_WITNESS_ISSUING")

        # Write-Ahead Step 3: create ACL-protected write_token strictly without replacement.
        _require_verified_authorization(manager, card, card_sha256)
        file_identity = _atomic_write_private_token(
            roots, token, owner_sid, _before_publish_hook=_before_token_publish_hook)
        if _crash_hook is not None:
            _crash_hook("AFTER_TOKEN")

        # Write-Ahead Step 4: seal disk INITIALIZED with exact physical [dev, ino].
        _require_verified_authorization(manager, card, card_sha256)
        committed_authority = copy.deepcopy(issuing_authority)
        committed_authority["status"] = "INITIALIZED"
        committed_authority["credential_file_identity"] = file_identity
        committed_authority["history"][-1]["completed"] = True
        _atomic_write_authority(
            authority_path, committed_authority, expected_absent=False,
            expected_prior_sha256=issuing_sha,
            expected_prior_identity=issuing_file_id)
        if _crash_hook is not None:
            _crash_hook("AFTER_DISK_INITIALIZED")

        # Write-Ahead Step 5: seal Owner Registry witness INITIALIZED + RegFlushKey.
        _require_verified_authorization(manager, card, card_sha256)
        committed_witness = copy.deepcopy(issuing_witness)
        committed_witness["status"] = "INITIALIZED"
        committed_witness["credential_file_identity"] = file_identity
        store.transition(
            owner_sid, witness_key,
            expected_prior=issuing_witness, new_payload=committed_witness)

        return {
            "status": "INITIALIZED",
            "written": True,
            "epoch": 1,
            "operation_id": card["operation_id"],
            "card_sha256": card_sha256,
            "execution": execution_meta,
        }


def child_action(manager, path, raw_digest: str) -> dict:
    """Execute inside the qualified materialized management carrier."""
    from . import rollout_handoff as handoff
    from .management_system_images import Admission
    raw = Path(path).read_bytes()
    if artifacts.digest_bytes(raw) != raw_digest:
        _fail("CONSOLE_FIRST_ENABLE_CARD_CHANGED")
    card = validate_card(json.loads(raw))
    proof = qualify(manager, card, child=True)
    root = manager.root / "artifacts" / card["carrier"]["archive_sha256"]
    with Admission(root, card["carrier"]["manifest_sha256"]) as admission:
        admission.check()
        token = handoff._IMAGES.set(admission)
        try:
            with _verified_authorization_scope(manager, card, raw_digest, proof):
                return initialize_console_credential(
                    manager, card, card_sha256=raw_digest)
        finally:
            handoff._IMAGES.reset(token)


def launch(manager, path) -> int:
    """Launch the qualified materialized target carrier from the reviewed source checkout."""
    import shutil
    from . import selected_artifact_recovery as carrier
    from .management_system_images import system_directory
    raw = Path(path).read_bytes()
    card = validate_card(json.loads(raw))
    source = carrier._clean_source(card["carrier"], require_master=False)
    if (Path(__file__).resolve() != source / "console" / "console_runtime" / "console_credential_authority.py"
            or Path(sys.executable).resolve() != source / ".venv" / "Scripts" / "python.exe"):
        _fail("CONSOLE_FIRST_ENABLE_SOURCE_LAUNCHER_REQUIRED")
    qualify(manager, card, child=False)
    command = shutil.which("git")
    if not command or Path(command).suffix.lower() != ".exe":
        _fail("UPGRADE_GIT_EXECUTABLE_REQUIRED")
    root = manager.root / "artifacts" / card["carrier"]["archive_sha256"]
    with windows.path_guard(root), windows.dependency_file_guard(Path(command).resolve()):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
        env["PATH"] = str(Path(command).resolve().parent) + os.pathsep + str(system_directory())
        result = subprocess.run(
            [str(root / "python.exe"), "-I", "-B", str(root / "console" / "emh.py"),
             "installation", "initialize-console-credential",
             "--control-root", str(manager.root),
             "--execution-card", str(Path(path).resolve()),
             "--card-sha256", artifacts.digest_bytes(raw)],
            env=env, cwd=tempfile.gettempdir(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            output = json.loads(result.stdout)
            if not isinstance(output, dict) or "status" not in output:
                raise ValueError("result")
        except (ValueError, TypeError):
            output = {
                "status": "BLOCKED",
                "reason_code": "CONSOLE_FIRST_ENABLE_CHILD_DIAGNOSTIC_UNAVAILABLE",
                "child_exit": result.returncode,
                "stderr_sha256": artifacts.digest_bytes((result.stderr or "").encode()),
            }
        print(json.dumps(output, ensure_ascii=True))
        return result.returncode
