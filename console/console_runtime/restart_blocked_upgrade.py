"""Owner-confirmed forward upgrade from a restart-blocked (exhausted or revoked) installation.

Automatic same-selection recovery intentionally enforces a hard 3-attempt circuit
breaker (RESTART_BUDGET_EXHAUSTED) and fences writes (WRITE_BLOCKED). When a
release exhausts its automatic restart budget or has its restart policy revoked
by the Owner, this module provides the sole sanctioned forward exit to a newer
reviewed artifact:
  - strict source preconditions (completed prior history, WRITE_BLOCKED,
    pending is None, restart_policy exhausted or explicitly revoked; never
    bypasses an active policy with remaining automatic budget),
  - full historical terminal_history proof + exact raw-byte CAS,
  - mandatory local interactive Owner TTY confirmation (`APPROVE <op_id>`),
  - exact task disable + carrier quiescence + dead-child residue retirement,
  - forward-only bind into the standard committed_upgrade lifecycle.
"""
import copy
from enum import Enum
import json
import sys
import time
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from pathlib import Path

from runtime.writer_lock import WriterLock, WriterAlreadyActiveError
from . import committed_upgrade as u, upgrade_successor as s

VERSION = "EMH_RESTART_BLOCKED_UPGRADE_V1"
CARD_VERSION = "EMH_RESTART_BLOCKED_UPGRADE_CARD_V1"


class Intent(Enum):
    RESERVE = "V2_RESTART_BLOCKED_RESERVE"
    BIND = "V2_RESTART_BLOCKED_BIND"


INTENTS = (Intent.RESERVE.value, Intent.BIND.value)
PROJECTIONS = {
    Intent.RESERVE: ("pending", "guard/mode", "guard/revision", "restart_policy"),
    Intent.BIND: ("upgrade", "pending", "current", "guard/controller",
                  "guard/generation", "guard/revision", "restart_policy"),
}
CARD_FIELDS = u.CARD_FIELDS
_AUTHORITY = ContextVar("restart_blocked_upgrade_authority", default=None)
_OWNER = ContextVar("restart_blocked_upgrade_local_owner", default=None)


def error(code):
    u.error(code)


def is_restart_blocked(card):
    return isinstance(card, dict) and card.get("schema") == CARD_VERSION


def _policy_is_blocked(policy):
    if policy["enabled"]:
        attempt = policy.get("attempt")
        return bool(policy["used_attempts"] >= policy["max_attempts"]
                    and attempt and attempt.get("stage") == "FAILED")
    return policy.get("revocation_reason") in ("OWNER_REVOKED", "STOP")


def supported_source(source, control_root=None):
    """Completed V2 installation fenced in WRITE_BLOCKED with exhausted/revoked restart_policy."""
    from . import installation as i, restart_policy as p, root_relocation
    root_relocation.require_writable(source)
    relocated_anchor = (isinstance(source, dict) and "upgrade" not in source
                        and (source.get("root_relocation") or {}).get("role") == "TARGET"
                        and source["root_relocation"].get("state") == "ACTIVE")
    if (not isinstance(source, dict) or source.get("version") != i.VERSION_V2
            or source.get("pending") is not None or "migration" in source
            or not source.get("rollout_completion")
            and (source.get("upgrade") or {}).get("stage") != "COMPLETE"
            and not relocated_anchor
            or source.get("guard", {}).get("mode") != "WRITE_BLOCKED"
            or source["guard"].get("operation") is not None):
        error("RESTART_BLOCKED_SOURCE_OUTSIDE_SUPPORT")
    i.validate_control_record_structure(source)
    i.validate_guard(source)
    if relocated_anchor:
        root_relocation.upgrade_source_anchor(source, control_root)
    elif "root_relocation" in source:
        root_relocation.check_control_location(
            source, Path(control_root or source["root_relocation"]["target"]["path"]))
        if source["root_relocation"].get("state") != "ACTIVE":
            root_relocation.validate_active_binding(source, materialize=False)
    if "upgrade" in source and source["upgrade"]["stage"] != "COMPLETE":
        error("RESTART_BLOCKED_SOURCE_OUTSIDE_SUPPORT")
    policy = source.get("restart_policy")
    if policy is None:
        error("RESTART_BLOCKED_SOURCE_OUTSIDE_SUPPORT")
    try:
        validated = p.validate(policy)
        if p.binding(source, control_root or validated["binding"]["installation_root"]) != validated["binding"]:
            error("RESTART_BLOCKED_SOURCE_OUTSIDE_SUPPORT")
    except i.InstallationError as exc:
        raise i.InstallationError("RESTART_BLOCKED_SOURCE_OUTSIDE_SUPPORT") from exc
    if not _policy_is_blocked(validated):
        error("RESTART_BLOCKED_SOURCE_OUTSIDE_SUPPORT")
    return source


def validate_card(card):
    u._reject_fixed_target_lab_card(card)
    from . import installation as i
    if (not isinstance(card, dict) or set(card) != CARD_FIELDS
            or card["schema"] != CARD_VERSION or not i._identifier(card["nonce"])
            or not isinstance(card["authorization_ref"], str) or not card["authorization_ref"]
            or not isinstance(card["owner_sid"], str) or not card["owner_sid"]
            or not Path(card["control_root"]).is_absolute()
            or not i.artifacts.valid_digest(card["source_control_sha256"])
            or type(card["release_order"]) is not int):
        error("RESTART_BLOCKED_CARD_INVALID")
    source = card["source_record"]
    supported_source(source, card["control_root"])
    if (source["owner_sid"] != card["owner_sid"]
            or card["release_order"] <= source["release_floor"]
            or card["release_order"] <= source["current"]["release_order"]):
        error("RESTART_BLOCKED_SOURCE_OUTSIDE_SUPPORT")
    request = card["first_request"]
    if (not isinstance(request, dict) or set(request) != {"receipt_id", "request_fingerprint"}
            or not isinstance(request["receipt_id"], str) or not request["receipt_id"].startswith("EFR-")
            or not i.artifacts.valid_digest(request["request_fingerprint"])
            or source.get("rollout_completion") and (
                request["receipt_id"] == source["rollout_completion"]["receipt_id"]
                or request["request_fingerprint"] == source["rollout_completion"]["request_fingerprint"])):
        error("UPGRADE_NEW_REQUEST_REQUIRED")
    previous = source
    while "upgrade" in previous:
        old = previous["upgrade"]["card"]
        if any(request[k] == old["first_request"][k] for k in request):
            error("UPGRADE_NEW_REQUEST_REQUIRED")
        if u.is_normal(old) and any(
                request[k] == b[k] for b in old["normal_source"]["history"]["candidates"] for k in request):
            error("UPGRADE_NEW_REQUEST_REQUIRED")
        previous = old["source_record"]
    c = card["carrier"]
    if (not isinstance(c, dict) or set(c) != {
            "source_root", "source_commit", "source_tree", "archive_path",
            "archive_sha256", "manifest_sha256", "descriptor_path", "descriptor_sha256"}
            or any(not i.artifacts.valid_digest(c[k])
                   for k in ("archive_sha256", "manifest_sha256", "descriptor_sha256"))
            or c["archive_sha256"] == source["current"]["artifact"]["archive_sha256"]):
        error("UPGRADE_CARRIER_CARD_INVALID")
    return card


def reservation(card):
    """Exact fence image: revokes restart_policy (if active) and opens stop intent."""
    from . import restart_policy as p
    source = card["source_record"]
    after = copy.deepcopy(source)
    after["restart_policy"] = p.revoked(source, "LEGACY_CONTROL_TRANSITION")
    after["pending"] = {
        "id": u.operation(card), "kind": "stop", "stage": "intent",
        "before": copy.deepcopy(source["current"]),
        "target": copy.deepcopy(source["current"]),
        "retirement": {},
    }
    after["guard"].update(mode="WRITE_BLOCKED", revision=source["guard"]["revision"] + 1)
    return after


def bridge(record, card):
    return record == reservation(card)


def bound_image(before, card, target, generation, tunnel):
    from . import installation as i
    after = u.bound_image(before, card, target, generation, tunnel)
    after["upgrade"]["version"] = VERSION
    after.pop("restart_policy", None)
    encoded_len = len(json.dumps(after, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":")).encode("utf-8")) + 1
    if encoded_len + 64 * 1024 > i.control_record_limit(after):
        error("UPGRADE_CONTROL_CAPACITY_INSUFFICIENT")
    return after


def _check_source_bindings(manager, record):
    from . import installation as i
    if record["owner_sid"] != i.windows.current_sid():
        error("RESTART_OWNER_CHANGED")
    manager._verify(record["current"])
    if record["guard"]["controller"] != record["current"]:
        manager._verify(record["guard"]["controller"])
    manager._verify_stores(record["current"])
    for expected in record["guard"]["generation"]["tasks"].values():
        task = manager.scheduler.observe(expected["name"])
        if not task or task.get("identity") != expected["identity"]:
            error("RESTART_TASK_CHANGED")


def _check_installation_binding(manager, card):
    from . import installation as i
    if (i.windows.path_key(card["control_root"]) != i.windows.path_key(manager.root)
            or card["owner_sid"] != i.windows.current_sid()):
        error("UPGRADE_INSTALLATION_BINDING_CHANGED")


def preflight(manager, card):
    from . import installation as i, restart_policy as p
    from .candidate_store import CandidateStore
    validate_card(card)
    _check_installation_binding(manager, card)
    record = manager.read()
    if (record != card["source_record"]
            or i.artifacts.digest_file(manager.root / i.RECORD) != card["source_control_sha256"]):
        error("UPGRADE_SOURCE_CHANGED")
    _check_source_bindings(manager, record)
    p.terminal_history(manager, record)
    store = CandidateStore(record["guard"]["production"]["path"], read_only=True)
    request = card["first_request"]
    if store.by_receipt_id(request["receipt_id"]) or any(
            (c.get("review_packet") or {}).get("source_content_hash") == request["request_fingerprint"]
            for c in store.all()):
        error("UPGRADE_NEW_REQUEST_REQUIRED")
    target, generation, tunnel = u.target_plan(manager, card)
    reserved = reservation(card)
    bound = bound_image(reserved, card, target, generation, tunnel)
    u.validate(bound)
    encoded = lambda v: len(json.dumps(v, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")).encode("utf-8")) + 1
    if (encoded(reserved) > i.control_record_limit(record)
            or encoded(bound) + 64 * 1024 > i.control_record_limit(bound)):
        error("UPGRADE_CONTROL_CAPACITY_INSUFFICIENT")
    manager._verify_stores(target)
    if manager.read() != record:
        error("UPGRADE_SOURCE_CHANGED")
    return {
        "status": "RESTART_BLOCKED_PREFLIGHT_PASS",
        "operation_id": u.operation(card),
        "card_digest": u.control_digest(card),
        "source_control_sha256": card["source_control_sha256"],
        "target": target,
        "generation": generation,
        "tunnel": tunnel,
        "mutation_performed": False,
        "authority_issued": False,
        "execution_entry": "upgrade-restart-blocked-apply",
        "rollback": "NOT_AUTHORIZED_OR_PROVEN",
    }


@contextmanager
def local_confirmation(manager, card):
    """Mandatory local interactive Owner TTY gate; never a boolean flag."""
    from . import installation as i
    if not sys.stdin.isatty() or not sys.stderr.isatty() or i.windows.current_sid() != card["owner_sid"]:
        error("RESTART_BLOCKED_OWNER_CONFIRMATION_REQUIRED")
    op = u.operation(card)
    print("Approve restart-blocked forward upgrade " + op +
          "; old roles will retire and a new carrier will start. Type APPROVE " + op,
          file=sys.stderr, flush=True)
    if sys.stdin.readline().strip() != "APPROVE " + op:
        error("RESTART_BLOCKED_OWNER_CONFIRMATION_REFUSED")
    token = _OWNER.set((manager.root.resolve(), op, i._execution_identity(), time.monotonic()))
    try:
        yield
    finally:
        _OWNER.reset(token)


@contextmanager
def leases(manager, card, *, retired):
    from . import installation as i
    with i.finalization.lifetime(manager), ExitStack() as stack:
        owner = None
        if retired:
            owner = WriterLock(str(manager.root / "runtime-owner"))
            try:
                owner.acquire()
            except WriterAlreadyActiveError:
                error("RESTART_BLOCKED_OLD_RUNTIME_OWNER_ACTIVE")
            stack.callback(owner.release)
        stack.enter_context(manager.locked(timeout=10))
        store = stack.enter_context(manager.store_exclusive(manager.read(), first_write=False))
        journal = WriterLock(str(i._roots(card["source_record"]["current"]).data_root / "canonical-main"))
        try:
            journal.acquire()
        except WriterAlreadyActiveError:
            error("RESTART_BLOCKED_JOURNAL_WRITER_ACTIVE")
        stack.callback(journal.release)
        token = _AUTHORITY.set((manager, card, i._execution_identity(), owner, store, journal))
        try:
            yield
        finally:
            _AUTHORITY.reset(token)


def _commit(manager, after, intent):
    from . import installation as i
    manager.save(after, intent=intent,
                 expected_control_sha256=i.artifacts.digest_file(manager.root / i.RECORD))
    return manager.read()


def transition(intent, before, after):
    if intent == Intent.RESERVE:
        scope = _AUTHORITY.get()
        if not scope:
            error("RESTART_BLOCKED_PRIVATE_AUTHORITY_REQUIRED")
        card = validate_card(scope[1])
        if before != card["source_record"] or after != reservation(card):
            error("UPGRADE_SOURCE_CHANGED")
    elif intent == Intent.BIND:
        new = u.validate(after)
        card = validate_card(new["card"])
        if not bridge(before, card) or after != bound_image(before, card, new["target"], new["generation"], new["tunnel"]):
            error("RESTART_BLOCKED_BRIDGE_CHANGED")
    else:
        error("RESTART_BLOCKED_EDGE_INVALID")


def writer_proof(manager, before, after, intent):
    from . import installation as i, restart_policy as p
    scope = _AUTHORITY.get()
    if (not scope or scope[0] is not manager or scope[2] != i._execution_identity()
            or not scope[4].held or not scope[5].held):
        error("RESTART_BLOCKED_PRIVATE_AUTHORITY_REQUIRED")
    i.finalization.require_lease(manager)
    card = validate_card(scope[1])
    _check_installation_binding(manager, card)
    u.qualify(manager, card, child=True)
    if intent == Intent.RESERVE:
        owner = _OWNER.get()
        if (not owner or owner[:3] != (manager.root.resolve(), u.operation(card), i._execution_identity())
                or time.monotonic() - owner[3] > 300
                or i.windows.current_sid() != card["owner_sid"]):
            error("RESTART_BLOCKED_OWNER_CONFIRMATION_REQUIRED")
        if i.artifacts.digest_file(manager.root / i.RECORD) != card["source_control_sha256"]:
            error("UPGRADE_SOURCE_CHANGED")
        _check_source_bindings(manager, before)
        p.terminal_history(manager, before)
    elif intent == Intent.BIND:
        if not scope[3] or not scope[3].held:
            error("RESTART_BLOCKED_OLD_RUNTIME_OWNER_ACTIVE")
        if not bridge(before, card):
            error("RESTART_BLOCKED_BRIDGE_CHANGED")
        s.quiescent(manager, card["source_record"], disabled=True, retained=True)
        target, generation, tunnel = u.target_plan(manager, card)
        if after != bound_image(before, card, target, generation, tunnel):
            error("RESTART_BLOCKED_TARGET_CHANGED")
    else:
        error("RESTART_BLOCKED_EDGE_INVALID")


def _retire_dead_residues(manager, card):
    from . import installation as i
    from .same_selection_recovery import require_dead_child
    with manager.locked(timeout=10):
        fresh = manager.read()
        if not bridge(fresh, card):
            error("RESTART_BLOCKED_BRIDGE_CHANGED")
        residues = require_dead_child(manager, fresh)
        for name, value in residues.items():
            if value is not None and not i.windows.remove_matching_json(
                    manager.root / name, lambda actual, value=value: actual == value):
                error("RESTART_RESIDUE_CHANGED")


def apply(manager, card):
    from . import installation as i
    validate_card(card)
    _check_installation_binding(manager, card)
    u.qualify(manager, card, child=True)
    before = manager.read()
    if before == card["source_record"]:
        preflight(manager, card)
        with local_confirmation(manager, card), leases(manager, card, retired=False):
            target, generation, tunnel = u.target_plan(manager, card)
            bound_image(reservation(card), card, target, generation, tunnel)
            _commit(manager, reservation(card), Intent.RESERVE)
    before = manager.read()
    if not bridge(before, card):
        error("RESTART_BLOCKED_BRIDGE_CHANGED")
    for task in card["source_record"]["guard"]["generation"]["tasks"].values():
        with manager.locked(timeout=10):
            before = manager.read()
            if not bridge(before, card):
                error("RESTART_BLOCKED_BRIDGE_CHANGED")
            manager.scheduler.enable(task["name"], task["identity"], False)
    with manager.locked(timeout=10):
        before = manager.read()
        if not bridge(before, card):
            error("RESTART_BLOCKED_BRIDGE_CHANGED")
        manager._quiesce_successor_carriers(before)
    deadline = time.monotonic() + 45
    while True:
        try:
            _retire_dead_residues(manager, card)
            s.quiescent(manager, card["source_record"], disabled=True)
            break
        except i.InstallationError as exc:
            if time.monotonic() >= deadline or exc.code not in (
                    "UPGRADE_TARGET_TASK_CHANGED", "SUCCESSOR_OLD_TASK_ACTIVE",
                    "SUCCESSOR_LISTENER_PRESENT", "SUCCESSOR_RUNTIME_RESIDUE",
                    "SUCCESSOR_OLD_WRITER_PRESENT", "RESTART_CHILD_STILL_ALIVE",
                    "RESTART_OLD_CONTROLLER_ALIVE", "RESTART_UNKNOWN_LISTENER"):
                raise
            time.sleep(0.1)
        except i.recovery.RecoveryContractError as exc:
            if time.monotonic() >= deadline or str(exc) != "RECOVERY_INSTALLATION_WRITER_ACTIVE":
                raise
            time.sleep(0.1)
    with leases(manager, card, retired=True):
        before = manager.read()
        if not bridge(before, card):
            error("RESTART_BLOCKED_BRIDGE_CHANGED")
        target, generation, tunnel = u.target_plan(manager, card)
        _commit(manager, bound_image(before, card, target, generation, tunnel), Intent.BIND)
    return u.resume(manager, card)


def action(manager, card, name):
    prefix = "upgrade-restart-blocked-"
    if name not in {prefix + suffix for suffix in ("plan", "preflight", "apply", "resume", "status")}:
        error("RESTART_BLOCKED_EXPLICIT_ENTRY_REQUIRED")
    if name in (prefix + "plan", prefix + "preflight"):
        return preflight(manager, card)
    record = manager.read()
    if name == prefix + "status":
        if record == card["source_record"] or bridge(record, card):
            return {
                "status": "RESTART_BLOCKED_SOURCE" if record == card["source_record"] else "RESTART_BLOCKED_FENCED",
                "operation_id": u.operation(card),
                "mutation_performed": False,
            }
        return u.status(manager, card)
    if name in (prefix + "apply", prefix + "resume"):
        if record == card["source_record"] or bridge(record, card):
            return apply(manager, card)
        return u.resume(manager, card)
    error("RESTART_BLOCKED_ACTION_INVALID")
