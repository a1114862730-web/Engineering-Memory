"""Narrow replay of a frozen Scheduler identity with recorded observer context.

The execution record is provenance, not authority: the entire native task,
including its security descriptor, must still reproduce the control's old hash.
No task-name, disabled flag, caller cwd or preflight result grants authority.
"""
import hashlib
import json
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import windows_installation as windows
from . import artifact_verification as artifacts

VERSION = "EMH_TASK_IDENTITY_COMPATIBILITY_V1"
FIELDS = {"version", "control_root", "old_operation_id", "fence_card_digest",
          "task_name", "legacy_identity", "stable_identity", "origin"}
ORIGIN_FIELDS = {"path", "line", "sha256"}


def fail(code):
    from .installation import InstallationError
    raise InstallationError(code)


def validate(witness):
    if (not isinstance(witness, dict) or set(witness) != FIELDS
            or witness.get("version") != VERSION
            or not isinstance(witness.get("origin"), dict)
            or set(witness["origin"]) != ORIGIN_FIELDS
            or type(witness["origin"]["line"]) is not int
            or not 1 <= witness["origin"]["line"] <= 1000000
            or any(not artifacts.valid_digest(witness[key]) for key in
                   ("legacy_identity", "stable_identity", "fence_card_digest"))
            or not artifacts.valid_digest(witness["origin"]["sha256"])):
        fail("TASK_COMPATIBILITY_WITNESS_INVALID")
    windows.task_path_key(witness["control_root"])
    windows.task_path_key(witness["origin"]["path"])


def recorded_context(witness):
    """Read the pinned historical command event; never accept a legacy_cwd field.

    The exact execution event is frozen in the reviewed successor card. Read its
    original carrier, not a caller's summary. The successful prepare operation
    must be the one preserved by FENCE. This adapter only supports that explicit
    event format; other provenance requires a separately reviewed adapter.
    """
    validate(witness)
    origin = witness["origin"]
    path = Path(origin["path"])
    # Logs may append. Pin this complete historical record, not a moving EOF.
    # This is data, never executable input. The log's active writer may append;
    # hash the exact consumed record in memory. Do not demand an executable DLL
    # sharing lease on an append-only host log or trust a separate earlier read.
    with windows.path_guard(path), path.open("rb") as handle:
        raw = b""
        for _ in range(origin["line"]):
            raw = handle.readline(8 * 1024 * 1024 + 1)
            if not raw or len(raw) > 8 * 1024 * 1024:
                fail("TASK_COMPATIBILITY_ORIGIN_UNAVAILABLE")
    if hashlib.sha256(raw).hexdigest() != origin["sha256"]:
        fail("TASK_COMPATIBILITY_ORIGIN_CHANGED")
    try:
        event = json.loads(raw)
        payload = event["payload"]
        item = payload["item"]
        result = json.loads(item["stdout"])
        location = urlparse(item["cwd"])
        command = item["command"]
        if (event["type"] != "event_msg" or payload["type"] != "item_completed"
                or item["type"] != "CommandExecution" or item["status"] != "completed"
                or item["exit_code"] != 0 or result["status"] != "GUARD_PREPARED"
                or result["operation_id"] != witness["old_operation_id"]
                or result["application_start"] is not False or result["task_mutation"] is not False
                or location.scheme != "file" or location.netloc
                or not isinstance(command, list) or not command
                or not isinstance(event["timestamp"], str)):
            fail("TASK_COMPATIBILITY_ORIGIN_UNPROVEN")
        context = unquote(location.path).lstrip("/")
        return windows.task_path_key(context)
    except (KeyError, TypeError, ValueError) as exc:
        fail("TASK_COMPATIBILITY_ORIGIN_UNPROVEN")


def expected_tasks(record):
    h = record.get("rollout_handoff")
    guard = h["old_guard"] if h else record["guard"]
    pending = h["old_pending"] if h else record["pending"]
    result = dict(pending["retirement"].get("suppressed", {}))
    result.update(guard["generation"]["legacy_tasks"])
    for binding in guard["generation"]["tasks"].values():
        result[binding["name"]] = binding["identity"]
    return result


def stable_expected(manager, record, name, expected, witnesses=None):
    h = record.get("rollout_handoff") or {}
    if witnesses is None:
        witnesses = h.get("identity_compatibility", [])
    entries = [w for w in witnesses if w.get("task_name") == name]
    if not entries:
        return expected
    if len(entries) != 1:
        fail("TASK_COMPATIBILITY_DUPLICATE")
    witness = entries[0]
    validate(witness)
    predecessor = h.get("predecessor", h)
    if (windows.path_key(manager.root) != windows.path_key(witness["control_root"])
            or witness["legacy_identity"] != expected
            or witness["old_operation_id"] != predecessor.get("old_pending", {}).get("id")
            or witness["fence_card_digest"] != predecessor.get("card_digest")):
        fail("TASK_COMPATIBILITY_BINDING_CHANGED")
    context = recorded_context(witness)
    pair = manager.scheduler.identity_pair(name, context)
    if (pair["legacy_identity"] != expected
            or pair["stable_identity"] != witness["stable_identity"]):
        fail("TASK_COMPATIBILITY_CONFIGURATION_CHANGED")
    return pair["stable_identity"]


def check_tasks(manager, record, witnesses=None, *, require_stopped=False):
    witnesses = (record.get("rollout_handoff") or {}).get("identity_compatibility", []) if witnesses is None else witnesses
    expected = expected_tasks(record)
    if (not isinstance(witnesses, list) or len(witnesses) != len({w.get("task_name") for w in witnesses})
            or any(w.get("task_name") not in expected for w in witnesses)):
        fail("TASK_COMPATIBILITY_TASK_SET_CHANGED")
    results = {}
    guard = (record.get("rollout_handoff") or {}).get("old_guard", record["guard"])
    retirement_targets = {b["name"] for b in guard["generation"]["tasks"].values()}
    for name, identity in expected.items():
        actual = manager.scheduler.observe(name)
        stable = stable_expected(manager, record, name, identity, witnesses)
        if ((identity is None and actual is not None) or identity is not None and (
                not actual or actual["identity"] != stable)):
            fail("HANDOFF_RECOVERY_TASK_IDENTITY_CHANGED")
        if (require_stopped or name not in retirement_targets) and actual and (actual["enabled"] or actual.get("instances") or actual.get("state") in (2, 4)):
            fail("HANDOFF_RECOVERY_TASK_NOT_QUIESCENT")
        results[name] = {"legacy_identity": identity, "stable_identity": stable,
                         "identity_version": "TASK_OPTIONAL_DIRECTORY_V2", "matched": True}
    return results
