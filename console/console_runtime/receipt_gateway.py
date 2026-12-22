"""Thin Receipt-first gateway over the existing controlled WriteLoop."""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from contextlib import ExitStack, contextmanager

from ingestion.pipeline import _bind_admission, _receipt_admission
from ingestion.receipt import ReceiptError, load_receipt
from ingestion.ids import ING_ID_RE
from ingestion.projection_restore import measure_restore
from ingestion.sensitivity import (SEMANTIC_SECRET_BLOCKED,
                                   classify_source_content)
from runtime.jcs import canonical_json
from runtime.ids import EVT_ID_RE

from .canonical import CanonicalSession, ProjectRoomBindingError
from .candidate_store_maintenance import store_observation_scope
from .actor_project_bindings import ActorProjectBindings
from .actor_registry import ActorRegistry, ENABLED
from .contracts import receipt_candidate_type, receipt_semantic_profile
from .goal_ledger import GoalLedgerStore
from .goal_projection import (CorrectionTargetError, canonical_sequences,
                             correction_token, validate_correction_target)
from .handoff_snapshot import HandoffSnapshotStore
from .projects import (SUBMISSION_SCOPE_GLOBAL_GOVERNANCE,
                       SUBMISSION_SCOPE_PROJECT, SUBMISSION_SCOPES,
                       ProjectResolutionError,
                       resolve_global_governance_binding, resolve_project)
from .projects import validate_project_worktree
from .receipt_schema import ReceiptValidationError, normalize_receipt
from .write_loop import WriteLoopError
from .installation import (gateway_request_boundary, gateway_attempt_scope,
                           first_write_request_gate, InstallationError,
                           require_local_cli_write_generation)


GATEWAY_VERSION = "EMH_RECEIPT_GATEWAY_V1"
MACHINE_CONTRACT_APPROVER = "EMH_MACHINE_CONTRACT"
TRANSPORT_OK = "OK"
TRANSPORT_RETRYABLE = "RETRYABLE_ERROR"
INGESTION_ACCEPTED = "ACCEPTED"
INGESTION_REVIEW = "REVIEW_REQUIRED"
INGESTION_CONFLICT = "CONFLICT"
INGESTION_REJECTED = "REJECTED"
MAX_CLAIM_CHARS = 16000
OBSERVATION_REQUIRED_RECEIPT_TYPES = frozenset({
    "RUNTIME_ACCEPTANCE",
    "INCIDENT_HISTORY",
    "ENGINEERING_USAGE_FRICTION",
    "VERIFICATION",
    "SELF_USAGE_TEST",
})
_OBSERVATION_FIELDS = frozenset({
    "observed_at", "target", "target_revision",
})
_RFC3339_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
_MAX_OBSERVATION_TARGET_CHARS = 1024
_INCOMPLETE_INGESTION_STATUSES = frozenset({
    "UNKNOWN_REQUIRES_RECONCILIATION",
    "PARTIALLY_COMMITTED",
    "COMMITTED_UNCHECKPOINTED",
    "DOWNSTREAM_PROJECTION_FAILED",
})
_HISTORICAL_RECEIPT_META_CACHE = {}
_HISTORICAL_RECEIPT_META_CACHE_MAX = 8192


def _telemetry_enabled():
    return os.environ.get("EMH_PIPELINE_TELEMETRY") == "1"


def _elapsed_ms(start):
    return int(round((time.perf_counter() - start) * 1000.0))


def _candidate_incomplete(candidate):
    report = (candidate or {}).get("commit_report") or {}
    return report.get("status") in _INCOMPLETE_INGESTION_STATUSES


def uncertain_candidate_event(candidate, *, data_dir=None):
    """Return a reconciliation hint only for this candidate's original ingestion."""
    source = candidate.get("intake_source") or {}
    fetch = source.get("fetch") or {}
    ingestion = fetch.get("ingestion_id")
    if not isinstance(ingestion, str) or not ING_ID_RE.fullmatch(ingestion):
        return None
    report = candidate.get("commit_report")
    field = "journal_effects"
    if report is None and data_dir is not None and candidate.get("status") in ("FAILED", "PREPARED"):
        # A crash may separate publication of the ingestion receipt and Candidate.
        report = load_receipt(str(Path(data_dir) / "ingestion"), ingestion)
        summary = report.get("envelope") if isinstance(report, dict) else None
        if (not isinstance(summary, dict) or summary.get("ingestion_id") != ingestion
                or summary.get("requested_room_id") != candidate.get("room_id")
                or not source.get("source_content_hash")
                or summary.get("source_content_hash") != source["source_content_hash"]):
            return None
        field = "journal"
    if (not isinstance(report, dict) or report.get("status") != "UNKNOWN_REQUIRES_RECONCILIATION"
            or report.get("ingestion_id") != ingestion or report.get("unresolved_ingestion_id", ingestion) != ingestion):
        return None
    effects = report.get(field)
    event = effects.get("uncertain_event_id") if isinstance(effects, dict) else None
    return event if isinstance(event, str) and EVT_ID_RE.fullmatch(event) else None


def _new_replay_counters():
    return {
        "replay_executed": 0,
        "request_context_reuse_hits": 0,
        "replay_avoided": 0,
        "reuse_rejected": 0,
        "reuse_rejected_reason": [],
    }


def _record_replay(counters, field, value=1):
    if counters is not None:
        counters[field] += int(value)


def _finalize_timing_hierarchy(telemetry, total_ms):
    """Separate additive request stages from nested inclusive diagnostics."""
    # Complete the active stage even when _submit returns before its normal
    # accounting point. Markers are request-local and never emitted as payload.
    for marker in ("_active_top", "_active_detail"):
        active = telemetry.pop(marker, None)
        if active is not None:
            field, started = active
            telemetry["timing_ms"].setdefault(field, _elapsed_ms(started))
    flat = dict(telemetry.get("timing_ms") or {})
    top_names = (
        "validation_ms", "audit_intent_ms", "candidate_prepare_ms",
        "approval_ms", "canonical_readback_ms", "handoff_ms",
        "goal_ledger_ms", "response_build_ms", "audit_outcome_ms",
    )
    top = {name: int(flat.pop(name, 0)) for name in top_names}
    measured = sum(top.values())
    top["orchestration_overhead_ms"] = max(0, int(total_ms) - measured)

    validation_names = (
        "schema_validation_ms", "project_binding_ms",
        "candidate_identity_check_ms", "historical_ingestion_check_ms",
        "git_validation_ms", "policy_ms",
    )
    validation = {
        name: int(flat.pop(name)) for name in validation_names if name in flat}

    approval_names = (
        "admission_revalidation_ms", "pipeline_total_ms",
        "candidate_finalize_ms",
    )
    approval = {
        name: int(flat.pop(name)) for name in approval_names if name in flat}
    approval["other_ms"] = max(
        0, top["approval_ms"] - sum(approval.values()))

    acquisition = {
        name: int(flat.pop(name))
        for name in (
            "writer_acquisition_total_ms",
            "writer_acquisition_attempt_setup_ms",
            "writer_acquisition_attempts",
        ) if name in flat
    }
    if acquisition:
        acquisition["os_lock_poll_ms_status"] = "EVIDENCE_GAP"
        acquisition["os_lock_poll_ms_reason"] = (
            "JournalEngine.open combines OS lock acquisition and replay")

    lock_detail = {
        name: int(flat.pop(name))
        for name in (
            "canonical_open_replay_ms", "canonical_append_ms",
            "checkpoint_ms", "sqlite_ms", "fts_ms",
            "readmodel_build_ms", "readmodel_publish_ms", "readmodel_ms",
        ) if name in flat
    }
    pipeline = {
        name: int(flat.pop(name))
        for name in ("writer_lock_hold_ms", "pipeline_finalize_ms")
        if name in flat
    }
    if acquisition:
        pipeline["writer_acquisition"] = acquisition
    if lock_detail:
        pipeline["writer_lock_detail_ms"] = lock_detail
    if pipeline:
        approval["pipeline_detail"] = pipeline

    closure_sum = sum(top.values())
    telemetry["timing_ms"] = {
        "total_ms": int(total_ms),
        "top_level_exclusive_ms": top,
        "nested_inclusive_ms": {
            "validation_detail_ms": validation,
            "approval_detail_ms": approval,
            **({"other_detail_ms": flat} if flat else {}),
        },
        "closure": {
            "top_level_sum_ms": closure_sum,
            "absolute_error_ms": abs(int(total_ms) - closure_sum),
            "rounding_tolerance_ms": 2,
        },
    }


def _resident_receipt_request():
    """Bind one registered receipt to its existing native writer lifetime."""
    from contextvars import ContextVar
    from . import installation
    from . import windows_installation as windows
    active = ContextVar("emh_resident_receipt_request", default=None)

    @contextmanager
    def open_request(manager, candidate_path, source, actor):
        installation.finalization.require_lease(manager)
        lease = installation.finalization._LEASE.get()[0]
        execution = installation._execution_identity()
        binding = None
        request_identity = None
        consumed = False
        negative_lookup = None
        opened = True
        with ExitStack() as pin:
            def require_owner():
                if (not opened or execution != installation._execution_identity() or not lease.held
                        or installation.finalization._LEASE.get() != (lease, execution)):
                    raise InstallationError("RESIDENT_RECEIPT_OWNER_CHANGED")

            def records(store, identity, fingerprint):
                nonlocal binding, negative_lookup
                from . import submission_identity as operations
                require_owner()
                if binding is None:
                    key = operations.normalize_submission_key(source["submission_key"])
                    binding = (operations._digest([operations.VERSION, actor, source["project_id"], key]),
                               operations._digest({k: v for k, v in source.items() if k != "submission_key"}))
                if binding != (identity, fingerprint) or Path(store._path) != candidate_path:
                    raise InstallationError("RESIDENT_RECEIPT_BINDING_CHANGED")
                # Only confirmed absence can be reused. Keep the exact Candidate file and its
                # ancestor chain pinned against modification until lookup or scope exit.
                pin.close()
                negative_lookup = None
                try:
                    pin.enter_context(windows.dependency_file_guard(candidate_path))
                except (windows.WindowsInstallationError, OSError):
                    return store._read_snapshot()
                # Only the verified on-disk store can populate the absence index.
                from .candidate_store import CandidateStore
                snapshot = CandidateStore(candidate_path, read_only=True)._read_snapshot()
                ids = set()
                hashes = set()
                for row in snapshot.values():
                    project = row.get("project_id")
                    fetch = (row.get("intake_source") or {}).get("fetch") or {}
                    if isinstance(project, str):
                        report_id = fetch.get("report_id")
                        content_hash = (row.get("evidence") or {}).get("content_hash")
                        if isinstance(report_id, str):
                            ids.add((project, report_id))
                        if isinstance(row.get("room_id"), str) and isinstance(content_hash, str):
                            hashes.add((project, row["room_id"], content_hash))
                negative_lookup = (frozenset(ids), frozenset(hashes), len(snapshot))
                return snapshot

            def bind(receipt, payload_hash, transport_actor):
                nonlocal request_identity
                from . import submission_identity as operations
                require_owner()
                ext = (receipt.get("extensions") or {}).get(operations.EXTENSION) or {}
                now = (execution, receipt["receipt_id"], payload_hash)
                if (transport_actor != actor or binding is None or
                        (ext.get("identity"), ext.get("payload")) != binding or
                        not operations.operation_is_internal(receipt) or
                        installation._GATEWAY_REQUEST_IDENTITY.get() != now or request_identity is not None):
                    raise InstallationError("RESIDENT_RECEIPT_BINDING_CHANGED")
                request_identity = now

            def absence(receipt, digest, room, path):
                nonlocal negative_lookup
                require_owner()
                if request_identity != (execution, receipt["receipt_id"], digest) or path is None or Path(path) != candidate_path:
                    raise InstallationError("RESIDENT_RECEIPT_BINDING_CHANGED")
                try:
                    if negative_lookup is not None:
                        ids, hashes, count = negative_lookup
                        if ((receipt["project_id"], receipt["receipt_id"]) not in ids and
                                (receipt["project_id"], room, digest) not in hashes):
                            return count
                finally:
                    negative_lookup = None
                    pin.close()
                return None

            def final(receipt_id, digest, path):
                nonlocal consumed
                require_owner()
                if (consumed or request_identity != (execution, receipt_id, digest)
                        or Path(path) != candidate_path or installation._GATEWAY_REQUEST_IDENTITY.get() != request_identity):
                    raise InstallationError("RESIDENT_RECEIPT_BINDING_CHANGED")
                consumed = True

            callbacks = (records, bind, absence, final)
            token = active.set(callbacks)
            try:
                yield
            finally:
                opened = False
                active.reset(token)

    def recover(store, identity, fingerprint):
        current = active.get()
        return store._read_snapshot() if current is None else current[0](store, identity, fingerprint)

    def bind_and_check(receipt, digest, actor):
        current = active.get()
        if current is not None:
            current[1](receipt, digest, actor)

    def absent(receipt, digest, room, path):
        current = active.get()
        return None if current is None else current[2](receipt, digest, room, path)

    def final_check(receipt_id, digest, path):
        current = active.get()
        if current is not None:
            current[3](receipt_id, digest, path)
    return open_request, recover, bind_and_check, absent, final_check


class ExecutorIdentityError(ReceiptValidationError):
    """An attribution error, distinct from a failed transport identity check."""

    def diagnostic(self, field_path):
        return {
            "field_path": field_path,
            "rule_id": self.code,
            "suggested_tool": "emh_actor_context",
            "next_action": ("CONTACT_OWNER" if self.code == "ACTOR_DISABLED"
                            else "CHECK_EXECUTOR_IDENTITY"),
            "guidance": ("Ask the owner to verify the actual executor. Do not substitute another ID."
                         if self.code == "ACTOR_DISABLED" else
                         "Use result.actor.actor_id only for your own work. For another executor, "
                         "ask the owner for their registered ID. Do not use a model name."),
            "automatic_retry": False,
        }


class ReceiptGateway:
    """Validate, bind and commit routine engineering receipts through WriteLoop."""

    def __init__(self, *, data_dir, run_dir, readmodel_dir, write_loop,
                 policy, audit, goal_ledger=None, actor_registry=None,
                 actor_project_bindings=None, config_root=None,
                 handoff_store_root=None, handoff_lock_root=None,
                 goal_ledger_path=None, goal_ledger_lock_root=None,
                 candidate_store_path=None):
        self.data_dir = str(Path(data_dir).resolve())
        self.run_dir = Path(run_dir)
        self.config_root = Path(config_root or self.run_dir)
        self.readmodel_dir = str(Path(readmodel_dir).resolve())
        self.candidate_store_path = Path(
            candidate_store_path or self.run_dir / "candidates.jsonl")
        (self.resident_request, self._recovery_records, self._bind_resident_receipt,
         self._resident_absence, self._check_resident_effect) = _resident_receipt_request()
        self.write_loop = write_loop
        self.policy = policy
        self.audit = audit
        self.actor_registry = actor_registry or ActorRegistry(
            self.run_dir, config_root=self.config_root)
        self.actor_project_bindings = actor_project_bindings or \
            ActorProjectBindings(self.run_dir, config_root=self.config_root)
        self.handoffs = HandoffSnapshotStore(
            self.run_dir, store_root=handoff_store_root,
            lock_root=handoff_lock_root)
        self.goal_ledger = goal_ledger or GoalLedgerStore(
            self.run_dir, canonical_root_dir=self.data_dir,
            path=goal_ledger_path, candidates_path=candidate_store_path,
            lock_root=goal_ledger_lock_root)

    @gateway_request_boundary
    @store_observation_scope()
    @_receipt_admission()
    def submit(self, raw_receipt, *, transport="MCP",
               submission_scope=SUBMISSION_SCOPE_PROJECT,
               transport_actor=None, working_dir=None):
        if not _telemetry_enabled():
            return self._submit(
                raw_receipt, transport=transport,
                submission_scope=submission_scope,
                transport_actor=transport_actor, working_dir=working_dir)
        telemetry_started = time.perf_counter()
        replay_counters = _new_replay_counters()
        partial_telemetry = {
            "schema_version": "EMH_LOCAL_RECEIPT_TELEMETRY_V1",
            "timing_ms": {}, "data_amplification": {},
        }
        with self.write_loop.store.measure_io() as candidate_store_io, \
                measure_restore() as canonical_opens:
            result = self._submit(
                raw_receipt, transport=transport,
                submission_scope=submission_scope,
                transport_actor=transport_actor, working_dir=working_dir,
                _replay_counters=replay_counters, _telemetry=partial_telemetry)
        telemetry = result.get("telemetry")
        if telemetry is None:
            telemetry = partial_telemetry
            telemetry["early_return_reason"] = result.get("reason_code") or "EARLY_RETURN"
            _finalize_timing_hierarchy(
                telemetry, _elapsed_ms(telemetry_started))
            result["telemetry"] = telemetry
        telemetry["data_amplification"]["candidate_store_io"] = dict(
            candidate_store_io)
        request_context = telemetry["data_amplification"].setdefault(
            "request_context", {})
        request_context.update(replay_counters)
        restored = [item for item in canonical_opens
                    if item["path"] in ("DIRECT_RESTORE", "RESTORE_PLUS_TAIL")]
        if restored:
            # Existing request_context counter describes read replays. A new
            # restored session must not be mislabeled as an executed replay.
            read_restores = sum(item["read_only"] for item in restored)
            request_context["replay_executed"] -= read_restores
            request_context["projection_restores"] = read_restores
            telemetry["data_amplification"]["projection_restore"] = {
                "sessions_restored": len(restored),
                "full_replays_executed": sum(item["path"] == "FULL_REPLAY" for item in canonical_opens),
                "events_replayed": sum(item.get("replay_executed", 0) for item in canonical_opens),
                "restore_ms": (None if any(item["restore_ms"] is None for item in canonical_opens)
                               else sum(item["restore_ms"] for item in canonical_opens)),
                "tail_replay_ms": (None if any(item["tail_replay_ms"] is None for item in canonical_opens)
                                   else sum(item["tail_replay_ms"] for item in canonical_opens)),
                "full_replay_fallbacks": sum(item["full_replay_fallbacks"] for item in canonical_opens),
            }
        # Measure through first-write cleanup and response assembly.
        intent_at = telemetry.pop("_intent_at", None)
        outcome_at = telemetry.pop("_outcome_at", None)
        intent = None if intent_at is None else round((intent_at - telemetry_started) * 1000)
        outcome = None if outcome_at is None else round((outcome_at - telemetry_started) * 1000)
        total = _elapsed_ms(telemetry_started)
        telemetry["request_phases_ms"] = {
            "entry_to_intent": intent,
            "intent_to_outcome": None if intent is None or outcome is None else outcome - intent,
            "outcome_to_return": None if outcome is None else total - outcome,
            "total": total,
        }
        return result

    def _check_receipt_semantics(self, receipt, *, transport, transport_actor):
        self._validate_registered_actor(receipt)
        self._validate_transport_actor(transport_actor, transport)
        return self._validate_observation(receipt)

    def preflight(self, raw_receipt, *, transport_actor, project_roots=(), working_dir=None):
        """Effect-free current semantic checks. No authentication or permission is issued."""
        from ingestion.sensitivity import classify_structured_source, SEMANTIC_INVALID_INPUT
        receipt, digest = normalize_receipt(raw_receipt)
        self._check_receipt_semantics(receipt, transport="MCP", transport_actor=transport_actor)
        if transport_actor is None:
            raise ReceiptValidationError("ACTOR_CREDENTIAL_REQUIRED", "sender identity is required")
        if "producer_operation" in (receipt.get("extensions") or {}):
            from .submission_identity import operation_is_internal
            if not operation_is_internal(receipt):
                raise ReceiptValidationError("PRODUCER_OPERATION_MACHINE_OWNED", "internal operation required")
        payload = canonical_json(receipt).encode("utf-8")
        if len(payload) > 256 * 1024:
            raise ReceiptValidationError("RECEIPT_TOO_LARGE", "request exceeds limit")
        profile, known = receipt_semantic_profile(receipt["receipt_type"])
        if not known:
            raise ReceiptValidationError("RECEIPT_TYPE_UNKNOWN", "unknown semantic profile")
        structured = classify_structured_source(receipt, project_roots=list(project_roots))
        textual = classify_source_content(payload.decode("utf-8"), project_roots=list(project_roots))
        if any(value["decision"] in (SEMANTIC_SECRET_BLOCKED, SEMANTIC_INVALID_INPUT)
               for value in (structured, textual)):
            raise ReceiptValidationError("SECRET_BLOCKED", "semantic preflight refused")
        project, _, scope, before, _, _ = self._resolve_binding(receipt["project_id"], SUBMISSION_SCOPE_PROJECT)
        if not self.actor_project_bindings.check(transport_actor, project["project_id"]):
            raise ReceiptValidationError("ACTOR_NOT_BOUND", "sender is not bound to project")
        if receipt["baseline"].get("revision") not in (None, before["revision"]):
            raise ReceiptValidationError("BASELINE_REVISION_CONFLICT", "baseline changed")
        if correction_token(receipt) is not None:
            self._validate_correction_target(receipt)
        git = self._verify_git(receipt, project["project_id"], working_dir=working_dir)
        if git["status"] not in ("VERIFIED", "NOT_APPLICABLE"):
            raise ReceiptValidationError("GIT_EVIDENCE_CONFLICT", "Git evidence is incomplete or conflicting")
        policy = self._bind_policy_actor(self.policy.evaluate("receipt.submit", scope=scope), transport_actor)
        if policy["decision"] != "ALLOW":
            raise ReceiptValidationError("POLICY_" + policy["decision"], "submission policy refused")
        approval = self._bind_policy_actor(self.policy.evaluate(
            "candidate.approve", scope={"authority_scope": scope["authority_scope"]},
            authority_impact="HIGH" if correction_token(receipt) else "ROUTINE",
            evidence_complete=True), transport_actor)
        if approval["decision"] != "ALLOW":
            raise ReceiptValidationError("POLICY_" + approval["decision"], "promotion policy requires review")
        return {"status": "RECEIPT_PREFLIGHT_PASS", "rule_version": "EMH_RECEIPT_SEMANTIC_PREFLIGHT_V1",
            "receipt_id": receipt["receipt_id"], "receipt_digest": digest,
            "request_fingerprint": hashlib.sha256(payload).hexdigest(), "request_bytes": len(payload),
            "canonical_revision": before["revision"], "transport_actor": transport_actor,
            "candidate_type": profile.candidate_type, "git_status": git["status"],
            "sensitivity_classification": structured["classification"],
            "mutation_performed": False, "authority_issued": False,
            "network_authentication_verified": False}

    def _submit(self, raw_receipt, *, transport="MCP",
                submission_scope=SUBMISSION_SCOPE_PROJECT,
                transport_actor=None, working_dir=None,
                _replay_counters=None, _telemetry=None):
        from . import generation_convergence as generations
        from . import installation
        from . import orchestrator
        from . import receipt_producer
        try:
            require_local_cli_write_generation(
                self.candidate_store_path,
                carrier_root=Path(__file__).resolve().parents[2],
                executable=sys.executable,
                launcher=sys.argv[0],
                module_origins={
                    "console/console_runtime/generation_convergence.py":
                        generations.__file__,
                    "console/console_runtime/installation.py":
                        installation.__file__,
                    "console/console_runtime/orchestrator.py":
                        orchestrator.__file__,
                    "console/console_runtime/receipt_gateway.py": __file__,
                    "console/console_runtime/receipt_producer.py":
                        receipt_producer.__file__,
                },
                require_cli_launcher=str(transport).upper() == "CLI",
                request_preflight=True)
        except InstallationError as exc:
            body = self._base(
                transport_status=TRANSPORT_OK,
                ingestion_status=INGESTION_REJECTED,
                reason_code=exc.code,
                receipt=raw_receipt if isinstance(raw_receipt, dict) else None,
                canonical_effect="NONE",
                message="production process generation is not admitted")
            body.update({
                "candidate_created": False,
                "generation_status": "NOT_READY",
                "generation_reason": exc.code,
            })
            return body
        submit_started = time.perf_counter()
        telemetry = (_telemetry if _telemetry is not None else {
            "schema_version": "EMH_LOCAL_RECEIPT_TELEMETRY_V1",
            "timing_ms": {},
            "data_amplification": {},
        } if _telemetry_enabled() else None)
        validation_started = time.perf_counter()
        if telemetry is not None:
            telemetry["_active_top"] = ("validation_ms", submit_started)
        if submission_scope not in SUBMISSION_SCOPES:
            body = self._base(
                transport_status=TRANSPORT_OK,
                ingestion_status=INGESTION_REJECTED,
                reason_code="SUBMISSION_SCOPE_INVALID")
            return self._stamp_identity(
                body, None, transport_actor, transport, None)
        if (submission_scope == SUBMISSION_SCOPE_GLOBAL_GOVERNANCE
                and transport != "CLI"):
            body = self._base(
                transport_status=TRANSPORT_OK,
                ingestion_status=INGESTION_REJECTED,
                reason_code="GLOBAL_GOVERNANCE_LOCAL_CLI_REQUIRED")
            return self._stamp_identity(
                body, None, transport_actor, transport, None)
        receipt = None
        digest = None
        observation = None
        if telemetry is not None:
            telemetry["_active_detail"] = ("schema_validation_ms", time.perf_counter())
        try:
            receipt, digest = normalize_receipt(raw_receipt)
            if "producer_operation" in (receipt.get("extensions") or {}):
                from .submission_identity import operation_is_internal
                if not operation_is_internal(receipt):
                    raise ReceiptValidationError("PRODUCER_OPERATION_MACHINE_OWNED",
                        "operation identity is issued only by the Producer")
            observation = self._check_receipt_semantics(
                receipt, transport=transport, transport_actor=transport_actor)
        except ReceiptValidationError as exc:
            body = self._base(
                receipt=receipt, digest=digest,
                transport_status=TRANSPORT_OK,
                ingestion_status=INGESTION_REJECTED,
                reason_code=exc.code,
                message=str(exc))
            body["candidate_created"] = False
            if isinstance(exc, ExecutorIdentityError):
                body["diagnostic"] = exc.diagnostic("actor")
                # This field was rejected before the sensitivity checks.
                return self._stamp_identity(body, None, transport_actor, transport, None)
            return self._stamp_identity(
                body, receipt, transport_actor, transport, None)

        if telemetry is not None:
            telemetry["timing_ms"]["schema_validation_ms"] = \
                _elapsed_ms(validation_started)
        payload = canonical_json(receipt).encode("utf-8")
        if telemetry is not None:
            telemetry["data_amplification"]["input"] = {
                "receipt_bytes": len(payload),
            }
        payload_hash = hashlib.sha256(payload).hexdigest()
        try:
            self._bind_resident_receipt(receipt, payload_hash, transport_actor)
        except InstallationError as exc:
            return self._base(receipt=receipt, digest=digest, transport_status=TRANSPORT_OK,
                              ingestion_status=INGESTION_REJECTED, reason_code=exc.code, canonical_effect="NONE")
        stage_started = time.perf_counter()
        if telemetry is not None:
            telemetry["_active_detail"] = ("project_binding_ms", stage_started)
        try:
            project, room, scope, before, resolved_binding, request_context = \
                self._resolve_binding(receipt["project_id"], submission_scope)
            _record_replay(_replay_counters, "replay_executed")
        except (ProjectResolutionError, ProjectRoomBindingError) as exc:
            body = self._base(
                receipt=receipt, digest=digest,
                transport_status=TRANSPORT_OK,
                ingestion_status=INGESTION_REJECTED,
                reason_code=type(exc).__name__.upper(),
                message="project could not be bound to exactly one canonical Room")
            return self._stamp_identity(
                body, receipt, transport_actor, transport, None)
        if telemetry is not None:
            telemetry["timing_ms"]["project_binding_ms"] = \
                _elapsed_ms(stage_started)

        if (str(transport).upper() == "MCP" and transport_actor is not None
                and not self.actor_project_bindings.check(
                    transport_actor, project["project_id"])):
            body = self._base(
                receipt=receipt, digest=digest, project=project, room=room,
                canonical_revision=before["revision"],
                transport_status=TRANSPORT_OK,
                ingestion_status=INGESTION_REJECTED,
                reason_code="ACTOR_NOT_BOUND",
                message="transport actor is not bound to resolved project")
            body["candidate_created"] = False
            return self._stamp_identity(
                body, receipt, transport_actor, transport, None)

        stage_started = time.perf_counter()
        if telemetry is not None:
            telemetry["_active_detail"] = ("candidate_identity_check_ms", stage_started)
        try:
            first_write_request_gate(self.write_loop.store._path)
        except InstallationError as exc:
            return self._audited_no_write(receipt, digest, project, scope, before,
                INGESTION_REJECTED, exc.code, transport, transport_actor=transport_actor)
        existing, identity_conflict, identity_scan = self._existing_candidate(
            receipt, payload_hash, room["room_id"])
        if telemetry is not None:
            telemetry["timing_ms"]["candidate_identity_check_ms"] = \
                _elapsed_ms(stage_started)
            telemetry["data_amplification"]["candidate_store"] = identity_scan
        if identity_conflict:
            return self._audited_no_write(
                receipt, digest, project, scope, before,
                INGESTION_CONFLICT, "RECEIPT_ID_REUSE", transport,
                transport_actor=transport_actor)
        if existing is not None:
            return self._replay(receipt, digest, project, room, scope, before,
                                existing, transport,
                                transport_actor=transport_actor,
                                replay_counters=_replay_counters)
        stage_started = time.perf_counter()
        if telemetry is not None:
            telemetry["_active_detail"] = ("historical_ingestion_check_ms", stage_started)
        historical, historical_scan = self._historical_ingestion(
            payload_hash, room["room_id"])
        if telemetry is not None:
            telemetry["timing_ms"]["historical_ingestion_check_ms"] = \
                _elapsed_ms(stage_started)
            telemetry["data_amplification"]["historical_receipts"] = \
                historical_scan
        if historical is not None:
            historical_status = historical.get("status")
            if historical_status in (
                    "COMMITTED_CHECKPOINTED", "IDEMPOTENT_REPLAY",
                    "DUPLICATE_SOURCE"):
                ingestion_status = INGESTION_ACCEPTED
                reason_code = "HISTORICAL_INGESTION_REPLAY"
                effect = "EXISTING_HISTORICAL_INGESTION"
            elif historical_status in _INCOMPLETE_INGESTION_STATUSES:
                ingestion_status = INGESTION_CONFLICT
                reason_code = "HISTORICAL_INGESTION_INCOMPLETE"
                effect = "UNKNOWN_REQUIRES_RECONCILIATION"
            else:
                ingestion_status = INGESTION_REJECTED
                reason_code = "HISTORICAL_INGESTION_REJECTED"
                effect = "NONE"
            body = self._base(
                receipt=receipt, digest=digest, project=project, room=room,
                canonical_revision=before["revision"],
                transport_status=TRANSPORT_OK,
                ingestion_status=ingestion_status,
                reason_code=reason_code,
                idempotent_replay=True,
                canonical_effect=effect)
            body["existing_ingestion_id"] = historical["ingestion_id"]
            body["existing_ingestion_status"] = historical_status
            return self._stamp_identity(
                body, receipt, transport_actor, transport, None)

        baseline = receipt["baseline"].get("revision")
        if baseline is not None and baseline != before["revision"]:
            body = self._audited_no_write(
                receipt, digest, project, scope, before,
                INGESTION_CONFLICT, "BASELINE_REVISION_CONFLICT", transport,
                transport_actor=transport_actor)
            body["diagnostic"] = {
                "field_path": "baseline.revision",
                "expected_domain": "EMH_CANONICAL_REVISION",
                "observed_value_returned": False,
                "next_action": [
                    "READ_CURRENT_CANONICAL_REVISION",
                    "USE_EMH_RECEIPT_PRODUCER_INPUT_V1",
                ],
            }
            return body

        if correction_token(receipt) is not None:
            try:
                self._validate_correction_target(receipt)
            except (ReceiptValidationError, CorrectionTargetError) as exc:
                return self._audited_no_write(
                    receipt, digest, project, scope, before,
                    INGESTION_REJECTED, exc.code, transport,
                    transport_actor=transport_actor)

        stage_started = time.perf_counter()
        if telemetry is not None:
            telemetry["_active_detail"] = ("git_validation_ms", stage_started)
        git_verification = self._verify_git(
            receipt, project["project_id"], working_dir=working_dir)
        if telemetry is not None:
            telemetry["timing_ms"]["git_validation_ms"] = \
                _elapsed_ms(stage_started)
        if git_verification["status"] == "CONFLICT":
            body = self._audited_no_write(
                receipt, digest, project, scope, before,
                INGESTION_CONFLICT, "GIT_EVIDENCE_CONFLICT", transport,
                transport_actor=transport_actor)
            body["git_verification"] = git_verification
            return body

        stage_started = time.perf_counter()
        if telemetry is not None:
            telemetry["_active_detail"] = ("policy_ms", stage_started)
        policy = self._bind_policy_actor(
            self.policy.evaluate("receipt.submit", scope=scope),
            transport_actor)
        if telemetry is not None:
            telemetry["timing_ms"]["policy_ms"] = _elapsed_ms(stage_started)
        if policy["decision"] != "ALLOW":
            return self._audited_no_write(
                receipt, digest, project, scope, before,
                INGESTION_REJECTED, "POLICY_%s" % policy["decision"], transport,
                policy=policy, transport_actor=transport_actor)

        if telemetry is not None:
            telemetry["timing_ms"]["validation_ms"] = \
                _elapsed_ms(submit_started)
        input_ref = "receipt:%s" % receipt["receipt_id"]
        stage_started = time.perf_counter()
        if telemetry is not None:
            telemetry["_active_top"] = ("audit_intent_ms", stage_started)
            telemetry.pop("_active_detail", None)
        attempt = self.audit.begin(
            action="receipt.submit", project=project, scope=scope,
            input_reference=input_ref, policy=policy, canonical_before=before,
            actor=self._audit_actor(transport_actor))
        if telemetry is not None:
            telemetry["_intent_at"] = time.perf_counter()
            telemetry["timing_ms"]["audit_intent_ms"] = \
                _elapsed_ms(stage_started)
        candidate = None
        commit_observed = False
        sensitivity_diagnostic = None
        attempt_scope = ExitStack()
        try:
            attempt_scope.enter_context(gateway_attempt_scope(
                self.write_loop.store._path, attempt, payload_hash, receipt["receipt_id"]))
            self._check_resident_effect(receipt["receipt_id"], payload_hash, self.write_loop.store._path)
            candidate_prepare_started = time.perf_counter()
            if telemetry is not None:
                telemetry["_active_top"] = ("candidate_prepare_ms", candidate_prepare_started)
            sensitivity_preflight = classify_source_content(
                payload.decode("utf-8"),
                project_roots=self.write_loop._known_project_roots())
            if sensitivity_preflight["decision"] == SEMANTIC_SECRET_BLOCKED:
                sensitivity_diagnostic = sensitivity_preflight.get("diagnostic")
            semantic_profile, _known_semantic = receipt_semantic_profile(
                receipt["receipt_type"])
            candidate = self.write_loop.intake_agent_report(
                payload,
                agent_name=receipt["actor"],
                report_id=receipt["receipt_id"],
                candidate_type=self._candidate_type(receipt),
                claim=self._claim(receipt, git_verification),
                claim_domain=semantic_profile.claim_domain,
                project_id=receipt["project_id"],
                source_revision=receipt["receipt_id"],
                source_filename=receipt["receipt_id"] + ".json",
                authority_level=("AUTHORITATIVE_RULING"
                                 if correction_token(receipt) else None),
                note="ENGINEERING_FACT_RECEIPT_V1",
                observed_at=(None if observation is None else
                             observation["observed_at"]),
                _resolved_room_binding=resolved_binding,
                _verified_request_context=request_context,
                _replay_counters=_replay_counters)
            if telemetry is not None:
                telemetry["data_amplification"]["request_context"] = {
                    "base_revision": before["revision"],
                    "scope": ("REQUEST_LOCAL_PREFLIGHT_ONLY"
                              if request_context is not None
                              else "NO_REUSE_CONTEXT"),
                }
            # Only intake may borrow the complete state. Prepare and approve
            # independently recheck authority before using the isolated room.
            del request_context
            if (candidate.get("project_id") != receipt["project_id"]
                    or candidate.get("room_id") != room["room_id"]):
                raise ProjectRoomBindingError("RECEIPT_PROJECT_ROOM_BINDING_FAILED")
            if submission_scope == SUBMISSION_SCOPE_PROJECT:
                if room.get("project_id") != receipt["project_id"]:
                    raise ProjectRoomBindingError(
                        "RECEIPT_PROJECT_ROOM_BINDING_FAILED")
            elif (room.get("room_type") != "GLOBAL"
                  or room.get("project_id") is not None
                  or room.get("authority_scope") != "GLOBAL"):
                    raise ProjectRoomBindingError(
                        "RECEIPT_GLOBAL_ROOM_BINDING_FAILED")
            prepared = self.write_loop.prepare(
                candidate["candidate_id"],
                _replay_counters=_replay_counters)
            if telemetry is not None:
                telemetry["timing_ms"]["candidate_prepare_ms"] = \
                    _elapsed_ms(candidate_prepare_started)
            approval_policy = None
            approved_by = None
            if prepared.get("status") != "READY_FOR_REVIEW":
                status = INGESTION_REJECTED
                reason = "CONTROLLED_PREPARE_REJECTED"
                canonical_effect = "NONE"
            else:
                prepared_candidate = prepared.get("candidate")
                if prepared_candidate is None:
                    prepared_candidate = self.write_loop.store.get(
                        candidate["candidate_id"])
                # A Receipt records engineering history.  Its content label
                # (including DECISION or GOAL_CLOSEOUT) does not itself make
                # the append an authority-changing mutation.
                approval_policy = self._bind_policy_actor(
                    self.policy.evaluate(
                        "candidate.approve",
                        scope={"authority_scope": scope["authority_scope"]},
                        authority_impact=("HIGH" if correction_token(receipt)
                                          else "ROUTINE"),
                        evidence_complete=git_verification.get("status") in (
                            "VERIFIED", "NOT_APPLICABLE")),
                    transport_actor)
                if approval_policy["decision"] == "ALLOW":
                    approval_started = time.perf_counter()
                    if telemetry is not None:
                        telemetry["_active_top"] = ("approval_ms", approval_started)
                    promoted = self.write_loop.approve(
                        candidate["candidate_id"],
                        candidate_digest_confirm=prepared_candidate[
                            "candidate_digest"],
                        review_packet_digest_confirm=prepared_candidate[
                            "review_packet_digest"],
                        approved_by=MACHINE_CONTRACT_APPROVER,
                        approval_note=(
                            "Routine engineering record promoted after "
                            "machine contract validation."),
                        _replay_counters=_replay_counters)
                    if telemetry is not None:
                        telemetry["timing_ms"]["approval_ms"] = \
                            _elapsed_ms(approval_started)
                        pipeline_telemetry = (
                            (promoted.get("commit_report") or {}).get(
                                "telemetry") or {})
                        telemetry["timing_ms"].update(
                            pipeline_telemetry.get("timing_ms") or {})
                        telemetry["data_amplification"].update(
                            pipeline_telemetry.get("data_amplification") or {})
                    if promoted.get("status") == "APPROVED":
                        commit_observed = True
                        status = INGESTION_ACCEPTED
                        reason = "MACHINE_CONTRACT_COMMITTED"
                        canonical_effect = "CANONICAL_COMMITTED"
                        approved_by = MACHINE_CONTRACT_APPROVER
                    elif _candidate_incomplete(promoted):
                        # Journal/checkpoint persistence precedes downstream
                        # projection. Never report NONE after durable effects.
                        status = INGESTION_CONFLICT
                        reason = "CONTROLLED_APPROVE_REJECTED"
                        canonical_effect = "UNKNOWN_REQUIRES_RECONCILIATION"
                    else:
                        status = INGESTION_REJECTED
                        reason = "CONTROLLED_APPROVE_REJECTED"
                        canonical_effect = "NONE"
                else:
                    status = INGESTION_REVIEW
                    reason = "HUMAN_REVIEW_REQUIRED"
                    canonical_effect = "NONE_PENDING_HUMAN_REVIEW"
            stage_started = time.perf_counter()
            if telemetry is not None:
                telemetry["_active_top"] = ("canonical_readback_ms", stage_started)
            if canonical_effect == "CANONICAL_COMMITTED":
                after = self._committed_snapshot(promoted)
                if telemetry is not None:
                    telemetry["data_amplification"]["commit_checkpoint_readback"] = 1
            else:
                after = (self._safe_snapshot(before) if canonical_effect == "UNKNOWN_REQUIRES_RECONCILIATION"
                         else self._snapshot())
                _record_replay(_replay_counters, "replay_executed")
            if telemetry is not None:
                telemetry["timing_ms"]["canonical_readback_ms"] = \
                    _elapsed_ms(stage_started)
            stage_started = time.perf_counter()
            if telemetry is not None:
                telemetry["_active_top"] = ("handoff_ms", stage_started)
            handoff = self.handoffs.save(
                receipt=receipt, receipt_digest=digest,
                candidate_id=candidate["candidate_id"],
                canonical_revision=after["revision"],
                canonical_effect=canonical_effect)
            if telemetry is not None:
                telemetry["timing_ms"]["handoff_ms"] = \
                    _elapsed_ms(stage_started)
            ledger_candidate = (
                (promoted.get("candidate") if prepared.get("status") ==
                 "READY_FOR_REVIEW" and approval_policy is not None and
                 approval_policy.get("decision") == "ALLOW" else None)
                or prepared.get("candidate")
                or self.write_loop.store.get(candidate["candidate_id"])
            )
            ledger_warnings = []
            if (prepared.get("status") == "READY_FOR_REVIEW"
                    and ledger_candidate.get("status") in (
                        "READY_FOR_REVIEW", "APPROVED")):
                ledger_events = ["RECEIPT_ACCEPTED", "CANDIDATE_READY"]
                if ledger_candidate.get("status") == "APPROVED":
                    ledger_events.append("CANDIDATE_APPROVED")
                stage_started = time.perf_counter()
                if telemetry is not None:
                    telemetry["_active_top"] = ("goal_ledger_ms", stage_started)
                ledger_warnings = self._emit_goal_ledger(
                    ledger_candidate, receipt, tuple(ledger_events))
                if telemetry is not None:
                    telemetry["timing_ms"]["goal_ledger_ms"] = \
                        _elapsed_ms(stage_started)
            response_started = time.perf_counter()
            if telemetry is not None:
                telemetry["_active_top"] = ("response_build_ms", response_started)
            body = self._base(
                receipt=receipt, digest=digest, project=project, room=room,
                canonical_revision=after["revision"],
                transport_status=TRANSPORT_OK, ingestion_status=status,
                reason_code=reason, candidate=ledger_candidate,
                idempotent_replay=False, canonical_effect=canonical_effect)
            body["git_verification"] = git_verification
            body["handoff_snapshot"] = handoff
            body["policy"] = policy
            body["approval_policy"] = approval_policy
            body["approved_by"] = approved_by
            self._stamp_identity(
                body, receipt, transport_actor, transport, policy)
            body["warnings"].extend(ledger_warnings)
            if telemetry is not None:
                telemetry["timing_ms"]["response_build_ms"] = \
                    _elapsed_ms(response_started)
            stage_started = time.perf_counter()
            if telemetry is not None:
                telemetry["_active_top"] = ("audit_outcome_ms", stage_started)
            body["audit_receipt"], warning = self._audit_outcome(
                attempt, project, scope, input_ref, policy, before, after, body,
                transport_actor=transport_actor, telemetry=telemetry)
            if telemetry is not None:
                telemetry["timing_ms"]["audit_outcome_ms"] = \
                    _elapsed_ms(stage_started)
            if warning:
                body["warnings"].append(warning)
            result = self._stamp_identity(
                body, receipt, transport_actor, transport, policy)
            if telemetry is not None:
                total_ms = _elapsed_ms(submit_started)
                _finalize_timing_hierarchy(telemetry, total_ms)
                result["telemetry"] = telemetry
            return result
        except InstallationError as exc:
            body = self._base(receipt=receipt, digest=digest, project=project, room=room,
                canonical_revision=before.get("revision"), transport_status=TRANSPORT_OK,
                ingestion_status=INGESTION_REJECTED, reason_code=exc.code,
                message="rollout first-write admission denied")
            body["audit_receipt"], warning = self._audit_outcome(
                attempt, project, scope, input_ref, policy, before, self._safe_snapshot(before), body,
                transport_actor=transport_actor, telemetry=telemetry)
            if warning:
                body["warnings"].append(warning)
            return self._stamp_identity(body, receipt, transport_actor, transport, policy)
        except (OSError, TimeoutError) as exc:
            after = self._safe_snapshot(before)
            body = self._base(
                receipt=receipt, digest=digest, project=project, room=room,
                canonical_revision=after.get("revision"),
                transport_status=TRANSPORT_RETRYABLE,
                ingestion_status=None,
                reason_code="EMH_TEMPORARILY_UNAVAILABLE",
                candidate=candidate,
                canonical_effect=("UNKNOWN_REQUIRES_RECONCILIATION" if candidate else "NONE"),
                message=type(exc).__name__)
            body["audit_receipt"], warning = self._audit_outcome(
                attempt, project, scope, input_ref, policy, before, after, body,
                transport_actor=transport_actor, telemetry=telemetry)
            if warning:
                body["warnings"].append(warning)
            return self._stamp_identity(
                body, receipt, transport_actor, transport, policy)
        except (WriteLoopError, ProjectRoomBindingError, ValueError) as exc:
            after = self._safe_snapshot(before)
            reason = "SECRET_BLOCKED" if "SECRET_BLOCKED" in str(exc) \
                else type(exc).__name__.upper()
            body = self._base(
                receipt=receipt, digest=digest, project=project, room=room,
                canonical_revision=after.get("revision"),
                transport_status=TRANSPORT_OK,
                ingestion_status=INGESTION_CONFLICT if commit_observed else INGESTION_REJECTED,
                reason_code="COMMITTED_READBACK_UNAVAILABLE" if commit_observed else reason,
                candidate=candidate if commit_observed else None,
                canonical_effect="UNKNOWN_REQUIRES_RECONCILIATION" if commit_observed else "NONE",
                message="receipt failed controlled intake")
            if reason == "SECRET_BLOCKED" and sensitivity_diagnostic is not None:
                body["diagnostic"] = {
                    "field_path": sensitivity_diagnostic["field_path"],
                    "rule_id": sensitivity_diagnostic["rule_id"],
                }
            body["audit_receipt"], warning = self._audit_outcome(
                attempt, project, scope, input_ref, policy, before, after, body,
                transport_actor=transport_actor, telemetry=telemetry)
            if warning:
                body["warnings"].append(warning)
            return self._stamp_identity(
                body, receipt, transport_actor, transport, policy)
        except Exception as exc:
            after = self._safe_snapshot(before)
            candidate_created = bool(
                candidate and candidate.get("candidate_id"))
            body = self._base(
                receipt=receipt, digest=digest, project=project, room=room,
                canonical_revision=after.get("revision"),
                transport_status=TRANSPORT_OK,
                ingestion_status=INGESTION_REJECTED,
                reason_code="UNEXPECTED_GATEWAY_EXCEPTION",
                candidate=candidate,
                message="receipt failed unexpected intake")
            body["exception_class"] = type(exc).__name__
            body["candidate_created"] = candidate_created
            body["audit_receipt"], warning = self._audit_outcome(
                attempt, project, scope, input_ref, policy, before, after, body,
                transport_actor=transport_actor, telemetry=telemetry)
            if warning:
                body["warnings"].append(warning)
            raise

        finally:
            attempt_scope.close()

    def _resolve_binding(self, project_id, submission_scope):
        with CanonicalSession(self.data_dir) as canon:
            resolved_binding = None
            if submission_scope == SUBMISSION_SCOPE_GLOBAL_GOVERNANCE:
                resolved, room, resolved_binding = \
                    resolve_global_governance_binding(
                        project_id, canonical=canon,
                        run_dir_path=self.config_root)
            else:
                resolved = resolve_project(project_id, canonical=canon,
                                           run_dir_path=self.config_root)
                if not resolved["verified"]:
                    raise ProjectResolutionError("PROJECT_CONTEXT_REQUIRED")
                room = canon.active_project_room(project_id)
                if room is None or room.get("project_id") != project_id:
                    raise ProjectRoomBindingError("PROJECT_ROOM_BINDING_FAILED")
            active_project_room = canon.active_project_room(project_id)
            if active_project_room is None:
                raise ProjectRoomBindingError("PROJECT_ROOM_BINDING_FAILED")
            global_room = canon.global_room()
            room_ids = [active_project_room["room_id"], room["room_id"]]
            if global_room is not None:
                room_ids.append(global_room["room_id"])
            project = {"project_id": project_id, "method": resolved["method"],
                       "title": active_project_room.get("title")}
            scope = {"room_ids": sorted(set(room_ids)),
                     "active_project_room_id": active_project_room["room_id"],
                     "global_room_id": (None if global_room is None else
                                        global_room["room_id"]),
                     "authority_scope": (
                         "GLOBAL" if submission_scope ==
                         SUBMISSION_SCOPE_GLOBAL_GOVERNANCE else "ROOM"),
                     "submission_scope": submission_scope}
            snapshot = {"revision": canon.canonical_revision(),
                        "sequence": canon.sequence(),
                        "state_digest": canon.state_digest()}
            if submission_scope == SUBMISSION_SCOPE_PROJECT:
                _bind_admission(canon.engine, room["room_id"])
            request_context = {
                "project": dict(project),
                "room": dict(room),
                "canonical_state": canon.engine.state,
                "canonical_revision": snapshot["revision"],
                "canonical_state_digest": snapshot["state_digest"],
            }
            request_context["identity_anchor"] = hashlib.sha256(
                canonical_json({
                    "project_id": project_id,
                    "room_id": room["room_id"],
                    "canonical_revision": snapshot["revision"],
                    "canonical_state_digest": snapshot["state_digest"],
                }).encode("utf-8")).hexdigest()
            return (project, room, scope, snapshot, resolved_binding,
                    request_context)

    def _committed_snapshot(self, promoted):
        # The running Pipeline has already validated and committed this state.
        # Verify its durable checkpoint chain, retaining this operation's own
        # revision even if another writer has since advanced Canonical.
        from runtime.checkpoint import CheckpointStore
        report = promoted.get('commit_report') or {}
        identity = report.get('checkpoint') or {}
        if report.get('status') != 'COMMITTED_CHECKPOINTED':
            raise ValueError('COMMITTED_CHECKPOINT_PROOF_REQUIRED')
        checkpoints = CheckpointStore(self.data_dir)
        checkpoints.load(read_only=True)
        bound = next((cp for cp in checkpoints.all_checkpoints
            if cp['checkpoint_id'] == identity.get('checkpoint_id')
            and 'journal:' + cp['checkpoint_digest'] == identity.get('canonical_revision')), None)
        if bound is None:
            raise ValueError('COMMITTED_CHECKPOINT_BINDING_MISMATCH')
        return {'revision': identity['canonical_revision'],
                'sequence': bound['last_event_sequence'], 'state_digest': bound['state_digest']}

    def _snapshot(self):
        with CanonicalSession(self.data_dir) as canon:
            return {"revision": canon.canonical_revision(),
                    "sequence": canon.sequence(),
                    "state_digest": canon.state_digest()}

    def _safe_snapshot(self, fallback):
        try:
            return self._snapshot()
        except Exception:
            return dict(fallback)

    def _existing_candidate(self, receipt, payload_hash, room_id):
        store = self.write_loop.store
        absent_count = self._resident_absence(receipt, payload_hash, room_id, getattr(store, "_path", None))
        if absent_count is not None:
            return None, False, {"candidates_read": 0, "pinned_snapshot_candidates": absent_count}
        if hasattr(store, "lookup_for_receipt"):
            matched, same_id, candidates_read = store.lookup_for_receipt(
                project_id=receipt["project_id"],
                room_id=room_id,
                receipt_id=receipt["receipt_id"],
                payload_hash=payload_hash,
            )
            return matched, same_id, {"candidates_read": candidates_read}
        same_id = []
        candidates_read = 0
        for candidate in store.all():
            candidates_read += 1
            if candidate.get("project_id") != receipt["project_id"]:
                continue
            fetch = (candidate.get("intake_source") or {}).get("fetch") or {}
            evidence_hash = (candidate.get("evidence") or {}).get("content_hash")
            if fetch.get("report_id") == receipt["receipt_id"]:
                same_id.append(candidate)
                if (candidate.get("room_id") == room_id
                        and evidence_hash == payload_hash):
                    return candidate, False, {
                        "candidates_read": candidates_read,
                    }
            elif (candidate.get("room_id") == room_id
                  and evidence_hash == payload_hash):
                return candidate, False, {
                    "candidates_read": candidates_read,
                }
        return None, bool(same_id), {"candidates_read": candidates_read}

    def _historical_ingestion(self, payload_hash, room_id):
        # Legacy root is data_dir; live WriteLoop root is data_dir/ingestion.
        # Read both, never migrate/delete either, and prefer the live root.
        found = None
        files_read = 0
        bytes_read = 0
        for root in (Path(self.data_dir), Path(self.data_dir) / "ingestion"):
            receipts = root / "ingestion" / "receipts"
            if not receipts.is_dir():
                continue
            for path in sorted(receipts.glob("*.json")):
                files_read += 1
                # Restoring or replacing a receipt can preserve both size and
                # mtime. Hash and parse the same read; cache only its metadata.
                raw = path.read_bytes()
                bytes_read += len(raw)
                cache_key = hashlib.sha256(raw).digest()
                cached = _HISTORICAL_RECEIPT_META_CACHE.get(cache_key)
                if cached is None:
                    try:
                        receipt = json.loads(raw.decode("utf-8"))
                    except ValueError as exc:
                        raise ReceiptError("receipt JSON 损坏: %s: %s" % (path, exc)) from exc
                    envelope = (receipt or {}).get("envelope") or {}
                    attempted_room = (
                        ((receipt or {}).get("admission") or {}).get("room_id")
                        or envelope.get("requested_room_id")
                    )
                    cached = (
                        envelope.get("source_content_hash"),
                        attempted_room,
                        (receipt or {}).get("status"),
                    )
                    if len(_HISTORICAL_RECEIPT_META_CACHE) >= _HISTORICAL_RECEIPT_META_CACHE_MAX:
                        _HISTORICAL_RECEIPT_META_CACHE.clear()
                    _HISTORICAL_RECEIPT_META_CACHE[cache_key] = cached
                source_hash, attempted_room, status = cached
                if source_hash == payload_hash and attempted_room == room_id:
                    found = {"ingestion_id": path.stem, "status": status}
        return found, {"files_read": files_read, "bytes_read": bytes_read}

    def _replay(self, receipt, digest, project, room, scope, snapshot,
                candidate, transport, transport_actor=None,
                replay_counters=None):
        if candidate.get("status") == "DETECTED":
            try:
                prepared = self.write_loop.prepare(
                    candidate["candidate_id"],
                    _replay_counters=replay_counters)
                candidate = self.write_loop.store.get(prepared["candidate_id"])
                snapshot = self._snapshot()
                _record_replay(replay_counters, "replay_executed")
            except (OSError, TimeoutError):
                body = self._base(
                    receipt=receipt, digest=digest, project=project, room=room,
                    canonical_revision=snapshot["revision"],
                    transport_status=TRANSPORT_RETRYABLE,
                    ingestion_status=None,
                    reason_code="EMH_TEMPORARILY_UNAVAILABLE",
                    idempotent_replay=True)
                return self._stamp_identity(
                    body, receipt, transport_actor, transport, None)
            except (WriteLoopError, ValueError):
                candidate = self.write_loop.store.get(candidate["candidate_id"])
        incomplete = _candidate_incomplete(candidate)
        status = (INGESTION_CONFLICT if incomplete
                  else INGESTION_ACCEPTED if candidate.get("status") == "APPROVED"
                  else INGESTION_REVIEW if candidate.get("status") == "READY_FOR_REVIEW"
                  else INGESTION_REJECTED)
        effect = ("UNKNOWN_REQUIRES_RECONCILIATION" if incomplete
                  else "EXISTING_CANONICAL" if status == INGESTION_ACCEPTED
                  else "NONE_PENDING_HUMAN_REVIEW" if status == INGESTION_REVIEW
                  else "NONE")
        body = self._base(
            receipt=receipt, digest=digest, project=project, room=room,
            canonical_revision=snapshot["revision"],
            transport_status=TRANSPORT_OK, ingestion_status=status,
            reason_code="IDEMPOTENT_REPLAY", candidate=candidate,
            idempotent_replay=True, canonical_effect=effect)
        body["handoff_snapshot"] = self.handoffs.save(
            receipt=receipt, receipt_digest=digest,
            candidate_id=candidate["candidate_id"],
            canonical_revision=snapshot["revision"], canonical_effect=effect)
        if not incomplete:
            ledger_events = ["RECEIPT_ACCEPTED"]
            if candidate.get("prepared_at") and candidate.get("review_packet_digest"):
                ledger_events.append("CANDIDATE_READY")
            body["warnings"].extend(self._emit_goal_ledger(
                candidate, receipt, tuple(ledger_events)))
        replay_policy = self._bind_policy_actor(
            self.policy.evaluate("receipt.submit", scope=scope),
            transport_actor)
        body["policy"] = replay_policy
        try:
            body["audit_receipt"] = self.audit.record(
                action="receipt.submit", project=project, scope=scope,
                input_reference="receipt:%s" % receipt["receipt_id"],
                policy=replay_policy,
                canonical_before=snapshot, canonical_after=snapshot,
                result={"transport_status": TRANSPORT_OK,
                        "ingestion_status": status,
                        "reason_code": "IDEMPOTENT_REPLAY",
                        "candidate_id": candidate.get("candidate_id"),
                        "canonical_write": False},
                actor=self._audit_actor(transport_actor))
        except Exception as exc:
            body["warnings"].append(
                "Replay audit append pending (%s)." % type(exc).__name__)
        return self._stamp_identity(
            body, receipt, transport_actor, transport, replay_policy)

    def _emit_goal_ledger(self, candidate, receipt, event_types):
        """Ledger failure never rolls back receipt/candidate/canonical effects."""
        try:
            for event_type in event_types:
                self.goal_ledger.emit(
                    event_type, candidate=candidate, receipt=receipt)
            return []
        except Exception as append_error:
            try:
                self.goal_ledger.rebuild(
                    canonical_root_dir=self.data_dir)
                return [
                    "Goal ledger append failed; atomic rebuild completed (%s)."
                    % type(append_error).__name__]
            except Exception as rebuild_error:
                return [
                    "Goal ledger append/rebuild pending (%s/%s)."
                    % (type(append_error).__name__,
                       type(rebuild_error).__name__)]

    def _verify_git(self, receipt, project_id, *, working_dir=None):
        block = receipt.get("git") or {}
        before, after = block.get("before"), block.get("after")
        if before is None and after is None:
            return {"status": "NOT_APPLICABLE", "machine_checked": False}
        try:
            binding = validate_project_worktree(
                project_id, working_dir=working_dir,
                run_dir_path=self.config_root)
        except ProjectResolutionError:
            if working_dir is not None:
                return {"status": "CONFLICT", "machine_checked": False,
                        "reason_code": "PROJECT_WORKTREE_INVALID"}
            return {"status": "EVIDENCE_GAP", "machine_checked": False,
                    "reason_code": "PROJECT_GIT_ROOT_NOT_UNIQUE"}
        claimed_head = after.get("head") if isinstance(after, dict) else None
        if not claimed_head:
            return {"status": "EVIDENCE_GAP", "machine_checked": False,
                    "reason_code": "GIT_AFTER_HEAD_REQUIRED"}
        try:
            proc = subprocess.run(
                ["git", "-C", str(binding["root"]), "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=10, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            return {"status": "EVIDENCE_GAP", "machine_checked": False,
                    "reason_code": "GIT_PROBE_UNAVAILABLE"}
        if proc.returncode != 0:
            return {"status": "EVIDENCE_GAP", "machine_checked": False,
                    "reason_code": "GIT_PROBE_FAILED"}
        actual_head = proc.stdout.strip().lower()
        if str(claimed_head).strip().lower() != actual_head:
            return {"status": "CONFLICT", "machine_checked": True,
                    "reason_code": "GIT_HEAD_MISMATCH",
                    "actual_head": actual_head,
                    "claimed_head": str(claimed_head).strip().lower()}
        return {"status": "VERIFIED", "machine_checked": True,
                "head": actual_head}

    @staticmethod
    def _candidate_type(receipt):
        return receipt_candidate_type(receipt)

    def _validate_correction_target(self, receipt):
        """Refuse a correction unless its exact target is the live closeout."""
        records = self.goal_ledger.receipt_inputs(receipt["project_id"])
        validate_correction_target(
            receipt,
            [(item["receipt"], item["candidate"]) for item in records],
            canonical_sequences(self.data_dir))

    def _validate_registered_actor(self, receipt):
        partner = self.actor_registry.show(receipt.get("actor"))
        if partner["onboarding_status"] != ENABLED:
            raise ExecutorIdentityError(
                "ACTOR_DISABLED" if partner["registered"] else
                "ACTOR_NOT_REGISTERED",
                "receipt actor is not a registered enabled AI Partner")

    def _validate_transport_actor(self, transport_actor, transport):
        if str(transport).upper() != "MCP":
            return
        # ``None`` preserves protocol-independent in-process compatibility.
        # The HTTP MCP surface always supplies an authenticated actor.
        if transport_actor is None:
            return
        partner = self.actor_registry.show(transport_actor)
        if not partner["registered"]:
            raise ReceiptValidationError(
                "ACTOR_NOT_REGISTERED", "transport actor is not registered")
        if partner["onboarding_status"] != ENABLED:
            raise ReceiptValidationError(
                "ACTOR_DISABLED", "transport actor is disabled")

    @staticmethod
    def _transport_actor(actor_id):
        if actor_id is None:
            return None
        return {"actor_id": actor_id, "role": "MCP_CLIENT"}

    @classmethod
    def _bind_policy_actor(cls, policy, actor_id):
        if actor_id is None:
            return policy
        bound = dict(policy)
        bound["actor"] = cls._transport_actor(actor_id)
        return bound

    @classmethod
    def _stamp_identity(cls, body, receipt, actor_id, transport, policy):
        transport_identity = cls._transport_actor(actor_id)
        executor = None if receipt is None else {
            "actor": receipt.get("actor"),
            "actor_role": receipt.get("actor_role"),
        }
        principal = ((policy or {}).get("actor")
                     if isinstance(policy, dict) else None)
        if str(transport).upper() == "CLI" and transport_identity is None:
            principal = {
                "actor_id": None,
                "role": None,
                "source": "NO_AUTHENTICATED_TRANSPORT",
            }
        body["authenticated_transport_actor"] = transport_identity
        body["receipt_executor"] = executor
        body["policy_evaluation_principal"] = principal
        body["tool_access_context"] = {
            "authentication_required": str(transport).upper() == "MCP",
            "mode": (
                "AUTHENTICATED_MCP" if transport_identity is not None
                else "LOCAL_CLI" if str(transport).upper() == "CLI"
                else "IN_PROCESS_COMPATIBILITY"),
        }
        # Compatibility labels remain available to existing clients.
        body["actor"] = transport_identity
        body["transport_actor"] = transport_identity
        body["executor_actor"] = executor
        if policy is not None:
            body["policy"] = policy
        body["effect_classification"] = cls.classify_receipt_effect(body)
        return body

    @classmethod
    def _audit_actor(cls, actor_id):
        return cls._transport_actor(actor_id)

    @staticmethod
    def _bounded_observation_text(value, field, *, nullable=False):
        if value is None and nullable:
            return None
        if not isinstance(value, str) or not value or value != value.strip():
            raise ReceiptValidationError(
                "INVALID_OBSERVATION", "%s must be non-empty bounded text" % field)
        if len(value) > _MAX_OBSERVATION_TARGET_CHARS:
            raise ReceiptValidationError(
                "INVALID_OBSERVATION", "%s exceeds observation text limit" % field)
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ReceiptValidationError(
                "INVALID_OBSERVATION", "%s must not contain control characters" % field)
        return value

    @classmethod
    def _validate_observation(cls, receipt):
        extensions = receipt.get("extensions") or {}
        if "observation" not in extensions:
            if receipt["receipt_type"] in OBSERVATION_REQUIRED_RECEIPT_TYPES:
                raise ReceiptValidationError(
                    "OBSERVATION_REQUIRED",
                    "receipt type requires extensions.observation")
            return None
        observation = extensions.get("observation")
        if not isinstance(observation, dict):
            raise ReceiptValidationError(
                "INVALID_OBSERVATION", "extensions.observation must be an object")
        missing = sorted(_OBSERVATION_FIELDS - set(observation))
        unknown = sorted(set(observation) - _OBSERVATION_FIELDS)
        if missing or unknown:
            detail = []
            if missing:
                detail.append("missing: %s" % ", ".join(missing))
            if unknown:
                detail.append("unsupported: %s" % ", ".join(unknown))
            raise ReceiptValidationError(
                "INVALID_OBSERVATION",
                "extensions.observation fields invalid (%s)" % "; ".join(detail))
        observed_at = cls._bounded_observation_text(
            observation.get("observed_at"),
            "extensions.observation.observed_at")
        if (not _RFC3339_TIMESTAMP.fullmatch(observed_at)
                or not cls._valid_rfc3339_datetime(observed_at)):
            raise ReceiptValidationError(
                "INVALID_OBSERVATION",
                "extensions.observation.observed_at must be RFC3339")
        cls._bounded_observation_text(
            observation.get("target"), "extensions.observation.target")
        cls._bounded_observation_text(
            observation.get("target_revision"),
            "extensions.observation.target_revision", nullable=True)
        return observation

    @staticmethod
    def _valid_rfc3339_datetime(value):
        try:
            parsed = datetime.fromisoformat(
                value[:-1] + "+00:00" if value.endswith("Z") else value)
        except ValueError:
            return False
        return parsed.tzinfo is not None

    @staticmethod
    def classify_receipt_effect(body):
        """Deterministic effect classification separating facts, permissions, and unknown effects."""
        ingestion_status = body.get("ingestion_status")
        canonical_effect = body.get("canonical_effect") or "NONE"
        reason_code = body.get("reason_code")
        transport_status = body.get("transport_status")

        if canonical_effect == "CANONICAL_COMMITTED":
            outcome_class = "CONFIRMED_COMMIT"
            effect_state = "COMMITTED"
            safe_retry = False
            next_action = (
                "Commit confirmed; do not resubmit. Use emh_inspect(kind='exact_lookup') "
                "or emh_inspect(kind='epistemic') to verify provenance and scope."
            )
        elif (canonical_effect == "UNKNOWN_REQUIRES_RECONCILIATION"
              or transport_status == TRANSPORT_RETRYABLE):
            outcome_class = "EFFECT_UNKNOWN_VERIFY_BEFORE_RETRY"
            effect_state = "UNKNOWN"
            safe_retry = False
            next_action = (
                "Actual effect is UNKNOWN; never assume no-effect and never change "
                "receipt_id/submission_key. Query status_only=True or "
                "emh_inspect(kind='receipt_candidate') first."
            )
        elif ingestion_status == INGESTION_REVIEW:
            outcome_class = "REVIEW_PENDING_NO_COMMIT"
            effect_state = "NONE"
            safe_retry = False
            next_action = (
                "Candidate recorded for human review with NO Canonical write; "
                "inspect the review packet and wait for explicit approval."
            )
        elif ingestion_status == INGESTION_CONFLICT:
            outcome_class = "CONFLICT_NO_WRITE"
            effect_state = "NONE"
            safe_retry = False
            next_action = (
                "Conflict blocked before Canonical mutation (%s); re-read current "
                "canonical_revision / Git HEAD or conflicting record before deciding."
                % (reason_code or "CONFLICT")
            )
        else:
            outcome_class = "KNOWN_REJECTION"
            effect_state = "NONE"
            safe_retry = False
            next_action = (
                "Request rejected with NO Canonical effect (%s); fix the cited "
                "contract/scope/evidence violation before submitting a new request."
                % (reason_code or "REJECTED")
            )

        return {
            "classification_version": "EMH_EFFECT_CLASSIFICATION_V1",
            "authority_class": "FACT_RECORD",
            "canonical_effect_state": effect_state,
            "outcome_class": outcome_class,
            "fact_vs_permission_boundary": "FACT_RECORDING_DOES_NOT_GRANT_ACTION_PERMISSION",
            "safe_to_blindly_retry": safe_retry,
            "next_verification_action": next_action,
        }

    @staticmethod
    def _claim(receipt, git_verification):
        head = [
            "ENGINEERING_FACT_RECEIPT_V1",
            "goal_id=%s" % (receipt.get("goal_id") or ""),
            "task_id=%s" % (receipt.get("task_id") or ""),
            "receipt_type=%s" % receipt["receipt_type"],
            "outcome=%s" % receipt["outcome"]["result"],
            "resulting_state=%s" % canonical_json(
                receipt["outcome"].get("resulting_state")),
            "git_verification_status=%s" % git_verification["status"],
        ]
        if correction_token(receipt) is not None:
            head.append("goal_lifecycle_correction=%s" % canonical_json(
                correction_token(receipt)))
        observation = (receipt.get("extensions") or {}).get("observation")
        if observation is not None:
            head.extend([
                "observation_observed_at=%s" % observation["observed_at"],
                "observation_target=%s" % observation["target"],
                "observation_target_revision=%s" % (
                    observation["target_revision"]
                    if observation["target_revision"] is not None else "null"),
            ])
        applicability = (receipt.get("extensions") or {}).get("applicability")
        if applicability is not None:
            head.append("applicability_scope=%s" % applicability["scope"])
            if applicability.get("applies_to_environment") is not None:
                head.append("applicability_environment=%s" % applicability["applies_to_environment"])
            if applicability.get("applies_to_version") is not None:
                head.append("applicability_version=%s" % applicability["applies_to_version"])
            if applicability.get("valid_from") is not None:
                head.append("applicability_valid_from=%s" % applicability["valid_from"])
            if applicability.get("valid_to") is not None:
                head.append("applicability_valid_to=%s" % applicability["valid_to"])
        if git_verification.get("reason_code"):
            head.append("git_verification_reason=%s" %
                        git_verification["reason_code"])
        used = sum(len(line) + 1 for line in head)
        for section in ("facts", "decisions", "friction", "verification",
                        "unresolved", "next_actions", "constraints"):
            items = receipt.get(section) or []
            if not items:
                continue
            head.append("%s:" % section)
            used += len(section) + 2
            omitted = 0
            for item in items:
                line = "- " + canonical_json(item)
                if used + len(line) + 1 > MAX_CLAIM_CHARS - 64:
                    omitted += 1
                    continue
                head.append(line)
                used += len(line) + 1
            if omitted:
                head.append("[OMITTED %d %s ITEMS; SEE RECEIPT EVIDENCE]" %
                            (omitted, section.upper()))
        return "\n".join(head)[:MAX_CLAIM_CHARS]

    def _audited_no_write(self, receipt, digest, project, scope, before,
                          ingestion_status, reason_code, transport, policy=None,
                          transport_actor=None):
        policy = self._bind_policy_actor(
            policy or self.policy.evaluate("receipt.submit", scope=scope),
            transport_actor)
        audit_receipt = self.audit.record(
            action="receipt.submit", project=project, scope=scope,
            input_reference="receipt:%s" % receipt["receipt_id"],
            policy=policy, canonical_before=before, canonical_after=before,
            result={"transport_status": TRANSPORT_OK,
                    "ingestion_status": ingestion_status,
                    "reason_code": reason_code,
                    "canonical_write": False},
            actor=self._audit_actor(transport_actor))
        body = self._base(
            receipt=receipt, digest=digest, project=project,
            canonical_revision=before["revision"],
            transport_status=TRANSPORT_OK,
            ingestion_status=ingestion_status,
            reason_code=reason_code, canonical_effect="NONE")
        body["audit_receipt"] = audit_receipt
        body["policy"] = policy
        return self._stamp_identity(
            body, receipt, transport_actor, transport, policy)

    def _audit_outcome(self, attempt, project, scope, input_ref, policy,
                       before, after, result, transport_actor=None, telemetry=None):
        try:
            outcome = self.audit.outcome(
                attempt_receipt=attempt, action="receipt.submit",
                project=project, scope=scope, input_reference=input_ref,
                policy=policy, canonical_before=before,
                canonical_after=after,
                result={"transport_status": result.get("transport_status"),
                        "ingestion_status": result.get("ingestion_status"),
                        "reason_code": result.get("reason_code"),
                        "candidate_id": result.get("candidate_id"),
                        "candidate_created": result.get("candidate_created"),
                        "canonical_effect": result.get("canonical_effect"),
                        "approved_by": result.get("approved_by"),
                        "exception_class": result.get("exception_class")},
                actor=self._audit_actor(transport_actor))
            if telemetry is not None:
                telemetry["_outcome_at"] = time.perf_counter()
            return outcome, None
        except Exception as exc:
            pending = dict(attempt)
            pending.update({"audit_pending": True,
                            "pending_reason": type(exc).__name__})
            return pending, "Audit outcome append is pending; durable intent exists."

    @staticmethod
    def _base(*, transport_status, ingestion_status, reason_code,
              receipt=None, digest=None, project=None, room=None,
              canonical_revision=None, candidate=None,
              idempotent_replay=False, canonical_effect="NONE", message=None):
        candidate = candidate or {}
        executor = None if receipt is None else {
            "actor": receipt.get("actor"),
            "actor_role": receipt.get("actor_role"),
        }
        body = {
            "receipt_gateway_version": GATEWAY_VERSION,
            "transport_status": transport_status,
            "ingestion_status": ingestion_status,
            "reason_code": reason_code,
            "receipt_id": None if receipt is None else receipt.get("receipt_id"),
            "receipt_digest": digest,
            "authenticated_transport_actor": None,
            "receipt_executor": executor,
            "policy_evaluation_principal": None,
            "tool_access_context": {
                "authentication_required": None,
                "mode": "UNSPECIFIED_TRANSPORT",
            },
            "actor": None,
            "transport_actor": None,
            "executor_actor": executor,
            "project_id": (project or {}).get("project_id") or (
                None if receipt is None else receipt.get("project_id")),
            "room_resolved": None if room is None else room.get("room_id"),
            "candidate_id": candidate.get("candidate_id"),
            "candidate_status": candidate.get("status"),
            "canonical_revision": canonical_revision,
            "canonical_effect": canonical_effect,
            "idempotent_replay": bool(idempotent_replay),
            "warnings": [],
        }
        if canonical_effect == "UNKNOWN_REQUIRES_RECONCILIATION":
            event = uncertain_candidate_event(candidate)
            if event:
                body["uncertain_event_id"] = event
        if message:
            body["message"] = str(message)[:512]
        return body
