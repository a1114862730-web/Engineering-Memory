"""One evidence-bound exit from V2 first-write rollout; no independent store.

Lock order: request lifetime -> control -> CandidateStore -> read-only Canonical.
The request lifetime lock includes the original finally. Finalization never waits
for that lock while holding control, and a process exit releases it mechanically.
"""
import copy
import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from runtime.jcs import jcs_sha256_hex
from runtime.writer_lock import WriterLock, WriterAlreadyActiveError

VERSION = "EMH_ROLLOUT_COMPLETION_V1"
_LEASE = ContextVar("rollout_finalization_lease", default=None)
_STORE = ContextVar("rollout_finalization_store_lock", default=None)
FIELDS = frozenset(("version", "operation_id", "installation_root", "selection_digest",
    "controller_digest", "production_digest", "generation_digest", "generation_id",
    "boot", "project_id", "attempt_id", "receipt_id", "request_fingerprint",
    "candidate_id", "canonical_refs", "source_control_sha256", "source_revision",
    "committed_revision"))


def error(code):
    from .installation import InstallationError
    raise InstallationError(code)


@contextmanager
def lifetime(manager):
    from . import installation as i
    with i.windows.path_guard(manager.root):
        lock = WriterLock(str(manager.root / "first-write-scope"))
        try:
            lock.acquire()
        except WriterAlreadyActiveError:
            error("FIRST_WRITE_ATTEMPT_ALREADY_BOUND")
        token = _LEASE.set((lock, i._execution_identity()))
        try:
            yield
        finally:
            _LEASE.reset(token)
            lock.release()


def require_lease(manager):
    from . import installation as i
    lease = _LEASE.get()
    if (not lease or not lease[0].held or lease[1] != i._execution_identity()
            or i.windows.path_key(lease[0].data_dir)
            != i.windows.path_key(manager.root / "first-write-scope")):
        error("ROLLOUT_COMPLETION_SCOPE_REQUIRED")


def require_store(record):
    from . import installation as i
    lock = _STORE.get()
    if (lock is None or not lock.held or i.windows.path_key(lock.data_dir)
            != i.windows.path_key(record["guard"]["production"]["lock_root"])):
        error("ROLLOUT_COMPLETION_STORE_LOCK_REQUIRED")


def validate(value):
    from . import installation as i
    if (not isinstance(value, dict) or set(value) != FIELDS
            or value.get("version") != VERSION
            or not i._identifier(value.get("operation_id"))
            or any(not isinstance(value[k], str) or not value[k] for k in
                ("installation_root", "boot", "project_id", "attempt_id", "receipt_id", "candidate_id"))
            or not Path(value["installation_root"]).is_absolute()
            or any(not i.artifacts.valid_digest(value[k]) for k in
                ("selection_digest", "controller_digest", "production_digest", "generation_digest",
                 "generation_id", "request_fingerprint", "source_control_sha256"))
            or type(value["source_revision"]) is not int or value["source_revision"] < 1
            or type(value["committed_revision"]) is not int
            or value["committed_revision"] != value["source_revision"] + 1
            or not isinstance(value["canonical_refs"], dict)
            or not {"ingestion_id", "memory_id", "checkpoint_id", "canonical_revision"}
                <= set(value["canonical_refs"])):
        error("ROLLOUT_COMPLETION_RECORD_INVALID")


def binding(manager, record):
    from . import installation as i
    guard = record["guard"]
    generation = guard.get("generation")
    if not generation:
        error("PRODUCTION_GENERATION_CONTRACT_MISSING")
    return {"installation_root": str(manager.root.resolve()),
        "selection_digest": jcs_sha256_hex(record["current"]),
        "controller_digest": jcs_sha256_hex(guard["controller"]),
        "production_digest": jcs_sha256_hex(guard["production"]),
        "generation_digest": jcs_sha256_hex(generation),
        "generation_id": generation["generation_id"], "boot": i.windows.boot_identity()}


def prove(manager, record, source_digest):
    """Re-derive success from the selected physical store and verified journal."""
    from . import installation as i
    from .candidate_store import CandidateStore
    from .candidate_store_maintenance import observe_store
    from .canonical import CanonicalSession
    from ingestion.receipt import load_receipt
    require_lease(manager)
    require_store(record)
    pending, guard = record.get("pending"), record.get("guard", {})
    if (record.get("version") != i.VERSION_V2 or record.get("rollout_completion")
            or not pending or pending.get("kind") != "rollout"
            or pending.get("stage") != "first_write_attempt_bound"
            or guard.get("mode") != "WRITE_BLOCKED" or guard.get("operation") is not None
            or record["current"] != pending["target"]):
        error("ROLLOUT_COMPLETION_PRECONDITION_REQUIRED")
    manager._carrier(guard["controller"])
    bound = binding(manager, record)
    if (bound["boot"] != pending["retirement"].get("boot_after")
            or manager.observe_v2(record)["status"] != "RUNNING"
            or manager.production_generation_status(record)["status"] != "CONVERGED"):
        error("ROLLOUT_COMPLETION_RUNTIME_CHANGED")
    if manager._first_write_effect(record) != "ATTEMPT_BOUND_PRODUCT_EFFECT":
        error("ROLLOUT_COMPLETION_CANONICAL_REQUIRED")
    permit = pending["retirement"]["first_write"]
    committed = committed_receipt(manager, record, permit)
    result = {"version": VERSION, **bound, "operation_id": pending["id"],
        "project_id": committed["project_id"], "attempt_id": permit["bound_attempt_id"],
        "receipt_id": permit["receipt_id"], "request_fingerprint": permit["expected_request_fingerprint"],
        "candidate_id": committed["candidate_id"], "canonical_refs": committed["canonical_refs"],
        "source_control_sha256": source_digest, "source_revision": guard["revision"],
        "committed_revision": guard["revision"] + 1}
    validate(result)
    return result


def transition(before, after):
    """Pure policy relation; a matching field allowlist alone cannot open writes."""
    proof = after.get("rollout_completion")
    validate(proof)
    pending = before.get("pending")
    if (before.get("rollout_completion") or not pending
            or pending.get("kind") != "rollout" or pending.get("stage") != "first_write_attempt_bound"
            or before["guard"]["mode"] != "WRITE_BLOCKED"
            or before["guard"]["operation"] is not None
            or proof["operation_id"] != pending["id"]
            or proof["source_revision"] != before["guard"]["revision"]):
        error("ROLLOUT_COMPLETION_TRANSITION_INVALID")
    expected = copy.deepcopy(before)
    expected["pending"] = None
    expected["guard"]["mode"] = "V2_WRITABLE"
    expected["guard"]["revision"] += 1
    expected["rollout_completion"] = proof
    if expected != after:
        error("ROLLOUT_COMPLETION_TRANSITION_INVALID")


def finalize(manager, operation_id, expected_revision, expected_control_sha256):
    from . import installation as i
    with lifetime(manager):
        with manager.locked(timeout=10):
            record = manager.read()
            completion = record.get("rollout_completion") if record else None
            if completion:
                validate(completion)
                if (completion["operation_id"] != operation_id
                        or completion["source_revision"] != expected_revision
                        or completion["source_control_sha256"] != expected_control_sha256
                        or any(completion[k] != v for k, v in binding(manager, record).items())):
                    error("ROLLOUT_COMPLETION_REPLAY_BINDING_CHANGED")
                manager._carrier(record["guard"]["controller"])
                return {"status": "ALREADY_FINALIZED", "mutation_performed": False,
                    "current_write_mode": record["guard"]["mode"], "completion": completion}
            if (not record or not record.get("pending") or record["pending"]["id"] != operation_id
                    or record["guard"]["revision"] != expected_revision
                    or i.artifacts.digest_file(manager.root / i.RECORD) != expected_control_sha256):
                error("CONTROL_DIGEST_CONFLICT")
            with manager.store_exclusive(record) as lock:
                token = _STORE.set(lock)
                try:
                    proof = prove(manager, record, expected_control_sha256)
                    proposed = copy.deepcopy(record)
                    proposed["pending"] = None
                    proposed["guard"]["mode"] = "V2_WRITABLE"
                    proposed["guard"]["revision"] += 1
                    proposed["rollout_completion"] = proof
                    manager.save(proposed, intent=i.WriteIntent.V2_ROLLOUT_SUCCESS_FINALIZE,
                                 expected_control_sha256=expected_control_sha256)
                    return {"status": "ROLLOUT_FINALIZED", "mutation_performed": True,
                        "current_write_mode": "V2_WRITABLE", "completion": proof}
                finally:
                    _STORE.reset(token)


def committed_receipt(manager, record, permit):
    """In-flight first write: the admitted physical file must still be the same."""
    from .candidate_store_maintenance import observe_store
    if (observe_store(record["guard"]["production"]["path"])["file_identity"]
            != permit["before_store_token"]["store_file_identity"]):
        error("ROLLOUT_COMPLETION_STORE_IDENTITY_CHANGED")
    return _committed_receipt_evidence(manager, record, permit)


def historical_committed_receipt(manager, record, permit, *, physical_context=None):
    """A completed receipt survives ordinary atomic CandidateStore compaction.

    Completion and every durable evidence anchor remain mandatory. The original
    admitted inode remains historical evidence, never a claim about today's inode.
    """
    from . import committed_upgrade as upgrade
    from .candidate_store_maintenance import observe_store, PURE_LEGACY, VALID_CHAIN
    u = upgrade.validate(record)
    if u["stage"] != "COMPLETE" or permit != u["first_write"]:
        error("ROLLOUT_HISTORICAL_COMPLETION_REQUIRED")
    path = record["guard"]["production"]["path"]
    cached_candidates = None
    cached_stat = None
    if physical_context is not None:
        from .root_relocation import checked_history_context, _plan_file_stat
        ctx = checked_history_context(physical_context, manager, record)
        path, cached_stat, before, by_receipt = ctx.observed_candidate_store(manager, record)
        cached_candidates = [copy.deepcopy(item) for item in by_receipt.get(permit["receipt_id"], ())]
    else:
        before = observe_store(path)
    if before["physical_class"] not in (PURE_LEGACY, VALID_CHAIN):
        error("ROLLOUT_HISTORICAL_STORE_UNVERIFIED")
    actual = (_committed_receipt_evidence(manager, record, permit) if physical_context is None else
              _committed_receipt_evidence(manager, record, permit, physical_context=physical_context,
                                          preloaded_candidates=cached_candidates))
    completion = u["completion"]["success"]
    if any(actual[k] != completion[k] for k in ("candidate_id", "project_id", "canonical_refs")):
        error("ROLLOUT_HISTORICAL_COMPLETION_CHANGED")
    if physical_context is not None:
        if cached_stat is None or _plan_file_stat(path) != cached_stat:
            if observe_store(path) != before:
                error("ROLLOUT_COMPLETION_STORE_IDENTITY_CHANGED")
    elif observe_store(path) != before:
        error("ROLLOUT_COMPLETION_STORE_IDENTITY_CHANGED")
    return actual


def _committed_receipt_evidence(manager, record, permit, *, physical_context=None, preloaded_candidates=None, canonical_session=None):
    """Common exact approved Candidate, source, journal and provenance proof."""
    from . import installation as i
    from .candidate_store import CandidateStore
    from .canonical import CanonicalSession
    from ingestion.receipt import load_receipt
    guard = record["guard"]
    candidate_path = guard["production"]["path"]
    context = None
    if physical_context is not None:
        from .root_relocation import checked_history_context
        context = checked_history_context(physical_context, manager, record)
        candidate_path = context.candidate_path(manager, record)
    candidates = (preloaded_candidates if preloaded_candidates is not None else
                  CandidateStore(candidate_path, read_only=True).by_receipt_id(permit["receipt_id"]))
    if len(candidates) != 1:
        error("ROLLOUT_COMPLETION_CANDIDATE_BINDING_INVALID")
    candidate = candidates[0]
    refs = candidate.get("canonical_refs") or {}
    if candidate.get("status") != "APPROVED":
        error("ROLLOUT_COMPLETION_CANDIDATE_NOT_APPROVED")
    roots = i._roots(record["current"])
    canonical_root = roots.data_root / "canonical-main"
    if context is not None:
        canonical_root = context.canonical_root(manager, record)
    report = load_receipt(str(canonical_root / "ingestion"), refs["ingestion_id"])
    checkpoint = (report or {}).get("checkpoint") or {}
    if (checkpoint.get("checkpoint_id") != refs.get("checkpoint_id")
            or checkpoint.get("canonical_revision") != refs.get("canonical_revision")
            or report.get("status") != "COMMITTED_CHECKPOINTED"
            or not report.get("journal", {}).get("events_appended")
            or report.get("approval", {}).get("status") != "APPROVED"
            or report.get("approval", {}).get("candidate_digest") != report.get("candidate_digest")
            or report.get("approval") != candidate.get("commit_report", {}).get("approval")
            or report.get("approval", {}).get("review_packet_digest") != candidate.get("review_packet_digest")):
        error("ROLLOUT_COMPLETION_COMMIT_BINDING_INVALID")
    source = (canonical_root / "ingestion" / "evidence" /
              permit["expected_request_fingerprint"] / "source.bin").read_bytes()
    if i.artifacts.digest_bytes(source) != permit["expected_request_fingerprint"]:
        error("ROLLOUT_COMPLETION_RECEIPT_BYTES_CHANGED")
    receipt = json.loads(source)
    if receipt.get("project_id") != candidate["project_id"]:
        error("ROLLOUT_COMPLETION_PROJECT_BINDING_INVALID")
    def _verify_with_session(session):
        matches = [cp for cp in session.engine.checkpoints.all_checkpoints
            if cp["checkpoint_id"] == refs.get("checkpoint_id")
            and "journal:" + cp["checkpoint_digest"] == refs.get("canonical_revision")]
        if len(matches) != 1 or not session.get_entity(refs.get("memory_id")):
            error("ROLLOUT_COMPLETION_HISTORICAL_COMMIT_MISSING")
        # The checkpoint must belong to this verified journal, not just be a
        # locally well-formed record or the latest revision string.
        cp = matches[0]
        events = session.engine.journal.events
        seq = cp["last_event_sequence"]
        if (seq < 1 or seq > len(events)
                or events[seq - 1]["event_digest"] != cp["last_event_digest"]):
            error("ROLLOUT_COMPLETION_JOURNAL_BINDING_INVALID")
        committed_ids = {event["event_id"] for event in events[:seq]}
        journal_ids = report["journal"].get("event_ids", [])
        if not journal_ids or not set(journal_ids) <= committed_ids:
            error("ROLLOUT_COMPLETION_JOURNAL_BINDING_INVALID")
        committed = [e for e in events[:seq] if e["event_id"] in journal_ids]
        entities = {e.get("payload", {}).get("entity_id"): e.get("payload", {}).get("entity", {})
                    for e in committed if e.get("event_type") == "ENTITY_CREATED"
                    and e.get("actor") == "ingestion:" + refs["ingestion_id"]}
        memory = entities.get(refs["memory_id"], {})
        provenance = entities.get(refs.get("provenance_id"), {})
        if (memory.get("room_id") != candidate["room_id"]
                or memory.get("claim") != candidate.get("claim")
                or (candidate.get("review_packet") or {}).get("source_content_hash") != permit["expected_request_fingerprint"]
                or refs.get("provenance_id") not in memory.get("provenance_refs", [])
                or provenance.get("content_hash") != permit["expected_request_fingerprint"]
                or provenance.get("source_revision") != permit["receipt_id"]):
            error("ROLLOUT_COMPLETION_CANONICAL_PROVENANCE_INVALID")
        room = session.active_project_room(candidate["project_id"])
        if not room or room["room_id"] != candidate["room_id"]:
            error("ROLLOUT_COMPLETION_PROJECT_BINDING_INVALID")

    if (canonical_session is not None
            and Path(canonical_session.data_dir).resolve() == Path(canonical_root).resolve()):
        _verify_with_session(canonical_session)
    else:
        with CanonicalSession(str(canonical_root)) as session:
            session.require_current_projection()
            _verify_with_session(session)
    return {"candidate_id": candidate["candidate_id"], "project_id": candidate["project_id"],
            "canonical_refs": copy.deepcopy(refs)}
