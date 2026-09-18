"""Thin Receipt-first gateway over the existing controlled WriteLoop."""
import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from contextlib import ExitStack

from ingestion.receipt import load_receipt
from ingestion.projection_restore import measure_restore
from ingestion.sensitivity import (SEMANTIC_SECRET_BLOCKED,
                                   classify_source_content)
from runtime.jcs import canonical_json

from .canonical import CanonicalSession, ProjectRoomBindingError
from .actor_project_bindings import ActorProjectBindings
from .actor_registry import ActorRegistry, ENABLED
from .contracts import receipt_candidate_type, receipt_semantic_profile
from .goal_ledger import GoalLedgerStore
from .handoff_snapshot import HandoffSnapshotStore
from .idempotency_ledger import (
    DECISION_CLAIMED as LEDGER_DECISION_CLAIMED,
    DECISION_COMPLETED as LEDGER_DECISION_COMPLETED,
    DECISION_CONFLICT as LEDGER_DECISION_CONFLICT,
    DECISION_CONTENT_DIVERGENT as LEDGER_DECISION_CONTENT_DIVERGENT,
    DECISION_IN_PROGRESS as LEDGER_DECISION_IN_PROGRESS,
    DECISION_MISMATCH as LEDGER_DECISION_MISMATCH,
    STATE_COMPLETED as LEDGER_STATE_COMPLETED,
    ActiveClaim, IdempotencyLedger, IdempotencyLedgerError,
    finalize_exception, finalize_result, set_active_claim,
)
from .projects import (SUBMISSION_SCOPE_GLOBAL_GOVERNANCE,
                       SUBMISSION_SCOPE_PROJECT, SUBMISSION_SCOPES,
                       ProjectResolutionError,
                       resolve_global_governance_binding, resolve_project)
from .projects import validate_project_worktree
from .receipt_schema import ReceiptValidationError, normalize_receipt
from .write_loop import WriteLoopError
from .installation import (gateway_request_boundary, gateway_attempt_scope,
                           first_write_request_gate, InstallationError)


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
# Optional client-chosen logical submission identity, carried inside the
# schema's free-form extensions object.  A key must be usable as a durable
# cross-retry identity: printable, bounded, no whitespace.
_IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_INCOMPLETE_INGESTION_STATUSES = frozenset({
    "PARTIALLY_COMMITTED",
    "COMMITTED_UNCHECKPOINTED",
    "DOWNSTREAM_PROJECTION_FAILED",
})


def _telemetry_enabled():
    return os.environ.get("EMH_PIPELINE_TELEMETRY") == "1"


def _elapsed_ms(start):
    return int(round((time.perf_counter() - start) * 1000.0))


def _candidate_incomplete(candidate):
    report = (candidate or {}).get("commit_report") or {}
    return report.get("status") in _INCOMPLETE_INGESTION_STATUSES


def _extract_idempotency_key(receipt):
    """Return the optional logical submission identity from extensions.

    The key is the only signal that survives a client regenerating the
    receipt content (the receipt_id is content-addressed, so any content
    change produces a new identity invisible to content-hash dedup).
    """
    extensions = receipt.get("extensions") or {}
    if "idempotency_key" not in extensions:
        return None
    value = extensions["idempotency_key"]
    if not isinstance(value, str) or not _IDEMPOTENCY_KEY_PATTERN.fullmatch(
            value):
        raise ReceiptValidationError(
            "IDEMPOTENCY_KEY_INVALID",
            "extensions.idempotency_key must match"
            " ^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
    return value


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


class ReceiptGateway:
    """Validate, bind and commit routine engineering receipts through WriteLoop."""

    def __init__(self, *, data_dir, run_dir, readmodel_dir, write_loop,
                 policy, audit, goal_ledger=None, actor_registry=None,
                 actor_project_bindings=None, config_root=None,
                 handoff_store_root=None, handoff_lock_root=None,
                 goal_ledger_path=None, goal_ledger_lock_root=None,
                 candidate_store_path=None, idempotency_ledger_path=None):
        self.data_dir = str(Path(data_dir).resolve())
        self.run_dir = Path(run_dir)
        self.config_root = Path(config_root or self.run_dir)
        self.readmodel_dir = str(Path(readmodel_dir).resolve())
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
        # Durable idempotency ledger lives next to the candidate store so it
        # shares the exact cross-instance visibility contract of every other
        # dedup fact the gateway already relies on.
        if isinstance(idempotency_ledger_path, IdempotencyLedger):
            self._idempotency_ledger_instance = idempotency_ledger_path
            self.idempotency_ledger_path = idempotency_ledger_path.path
        else:
            self._idempotency_ledger_instance = None
            self.idempotency_ledger_path = (
                Path(idempotency_ledger_path) if idempotency_ledger_path
                else self.run_dir / "idempotency-ledger.sqlite3")

    @gateway_request_boundary
    def submit(self, raw_receipt, *, transport="MCP",
               submission_scope=SUBMISSION_SCOPE_PROJECT,
               transport_actor=None, working_dir=None):
        if not _telemetry_enabled():
            return self._submit_with_ledger_finalize(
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
            result = self._submit_with_ledger_finalize(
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
        return result

    def _submit_with_ledger_finalize(self, *args, **kwargs):
        """Run _submit and settle any idempotency claim held by this attempt.

        The claim holder is passed through a ContextVar (per thread/task),
        never instance state, so concurrent submissions on one gateway never
        cross-contaminate.  Terminal responses are recorded as the key's
        outcome; retryable transports and exceptions leave the claim open so
        the next retry reconciles from durable facts.
        """
        try:
            result = self._submit(*args, **kwargs)
        except BaseException:
            finalize_exception()
            raise
        warning = finalize_result(result)
        if warning and isinstance(result, dict):
            warnings = result.setdefault("warnings", [])
            if isinstance(warnings, list):
                warnings.append(warning)
        return result

    def _submit(self, raw_receipt, *, transport="MCP",
                submission_scope=SUBMISSION_SCOPE_PROJECT,
                transport_actor=None, working_dir=None,
                _replay_counters=None, _telemetry=None):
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
            self._validate_registered_actor(receipt)
            self._validate_transport_actor(transport_actor, transport)
            observation = self._validate_observation(receipt)
            idempotency_key = _extract_idempotency_key(receipt)
        except ReceiptValidationError as exc:
            body = self._base(
                receipt=receipt, digest=digest,
                transport_status=TRANSPORT_OK,
                ingestion_status=INGESTION_REJECTED,
                reason_code=exc.code,
                message=str(exc))
            body["candidate_created"] = False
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
        if idempotency_key is not None:
            stage_started = time.perf_counter()
            ledger_response = self._idempotency_admit(
                idempotency_key, receipt, digest, payload_hash,
                project, room, scope, before, transport, transport_actor)
            if telemetry is not None:
                telemetry["timing_ms"]["idempotency_claim_ms"] = \
                    _elapsed_ms(stage_started)
            if ledger_response is not None:
                if telemetry is not None:
                    telemetry["early_return_reason"] = \
                        ledger_response.get("reason_code") or "EARLY_RETURN"
                    _finalize_timing_hierarchy(
                        telemetry, _elapsed_ms(submit_started))
                    ledger_response["telemetry"] = telemetry
                return ledger_response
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
            telemetry["timing_ms"]["audit_intent_ms"] = \
                _elapsed_ms(stage_started)
        candidate = None
        sensitivity_diagnostic = None
        attempt_scope = ExitStack()
        try:
            attempt_scope.enter_context(gateway_attempt_scope(
                self.write_loop.store._path, attempt, payload_hash, receipt["receipt_id"]))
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
                        authority_impact="ROUTINE",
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
            after = self._snapshot()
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
                transport_actor=transport_actor)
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
                transport_actor=transport_actor)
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
                message=type(exc).__name__)
            body["audit_receipt"], warning = self._audit_outcome(
                attempt, project, scope, input_ref, policy, before, after, body,
                transport_actor=transport_actor)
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
                ingestion_status=INGESTION_REJECTED,
                reason_code=reason,
                message="receipt failed controlled intake")
            if reason == "SECRET_BLOCKED" and sensitivity_diagnostic is not None:
                body["diagnostic"] = {
                    "field_path": sensitivity_diagnostic["field_path"],
                    "rule_id": sensitivity_diagnostic["rule_id"],
                }
            body["audit_receipt"], warning = self._audit_outcome(
                attempt, project, scope, input_ref, policy, before, after, body,
                transport_actor=transport_actor)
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
                transport_actor=transport_actor)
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
        same_id = []
        candidates_read = 0
        for candidate in self.write_loop.store.all():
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
                bytes_read += path.stat().st_size
                receipt = load_receipt(str(root), path.stem)
                envelope = (receipt or {}).get("envelope") or {}
                attempted_room = ((receipt or {}).get("admission") or {}).get("room_id") \
                    or envelope.get("requested_room_id")
                if (envelope.get("source_content_hash") == payload_hash
                        and attempted_room == room_id):
                    found = {"ingestion_id": path.stem,
                             "status": (receipt or {}).get("status")}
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

    def _idempotency_ledger(self):
        if self._idempotency_ledger_instance is None:
            self._idempotency_ledger_instance = IdempotencyLedger(
                self.idempotency_ledger_path)
        return self._idempotency_ledger_instance

    @staticmethod
    def _actor_binding(transport_actor, transport):
        if transport_actor is not None:
            return "actor:%s" % transport_actor
        return "transport:%s" % str(transport).upper()

    def _idempotency_admit(self, key, receipt, digest, payload_hash,
                           project, room, scope, before, transport,
                           transport_actor):
        """Ledger admission for keyed submissions.

        Returns None when this attempt holds the durable claim and the
        pipeline may proceed; otherwise returns a terminal response (exact
        replay, fail-closed mismatch/conflict, or retryable in-progress).
        """
        ledger = self._idempotency_ledger()
        project_id = project["project_id"]
        actor_binding = self._actor_binding(transport_actor, transport)
        try:
            decision = ledger.claim(
                key=key, project_id=project_id,
                actor_binding=actor_binding, normalized_digest=digest,
                first_receipt_id=receipt["receipt_id"],
                first_payload_hash=payload_hash)
        except (IdempotencyLedgerError, OSError) as exc:
            # Fail closed: a keyed submission must never reach the pipeline
            # while the ledger that protects it cannot be trusted.
            return self._ledger_error_response(
                key, receipt, digest, project, room, scope, before,
                transport, transport_actor, exc)
        if decision.kind == LEDGER_DECISION_CLAIMED:
            set_active_claim(ActiveClaim(
                ledger=ledger, key=key, project_id=project_id,
                owner=decision.owner))
            return None
        if decision.kind == LEDGER_DECISION_CONFLICT:
            return self._ledger_conflict_response(
                key, receipt, digest, project, room, scope, before,
                transport, transport_actor, decision.record)
        if decision.kind == LEDGER_DECISION_MISMATCH:
            return self._ledger_mismatch_response(
                key, receipt, digest, project, room, scope, before,
                transport, transport_actor, decision.record,
                decision.outcome)
        if decision.kind == LEDGER_DECISION_COMPLETED:
            return self._ledger_completed_response(
                ledger, decision.record, key, receipt, digest, project,
                room, scope, before, transport, transport_actor)
        # The key is held by an unsettled attempt (concurrent submission or
        # a crashed holder): bounded wait plus durable-fact recovery.
        return self._idempotency_wait_or_recover(
            ledger, decision, key, receipt, digest, project, room, scope,
            before, transport, transport_actor)

    def _idempotency_wait_or_recover(self, ledger, decision, key, receipt,
                                     digest, project, room, scope, before,
                                     transport, transport_actor):
        project_id = project["project_id"]
        record = decision.record
        started = time.monotonic()
        scan_at = started + ledger.recovery_scan_after_seconds
        deadline = started + ledger.poll_timeout_seconds
        effect = None
        while True:
            if (record is not None
                    and record.get("state") == LEDGER_STATE_COMPLETED):
                return self._ledger_completed_response(
                    ledger, record, key, receipt, digest, project, room,
                    scope, before, transport, transport_actor)
            now = time.monotonic()
            if effect is None and now >= scan_at:
                effect = self._ledger_recovery_scan(record, room)
                if effect is None:
                    scan_at = now + ledger.recovery_scan_after_seconds
                else:
                    break
            if now >= deadline:
                if effect is None:
                    effect = self._ledger_recovery_scan(record, room)
                break
            time.sleep(ledger.poll_interval_seconds)
            try:
                record = ledger.fetch_record(key, project_id)
            except (IdempotencyLedgerError, OSError) as exc:
                return self._ledger_error_response(
                    key, receipt, digest, project, room, scope, before,
                    transport, transport_actor, exc)
        if effect is not None:
            # Durable facts prove the first attempt's authoritative effect;
            # bind it to the key so future retries replay without rescan.
            effect = dict(effect)
            effect["recovered"] = True
            try:
                ledger.complete_recovered(
                    key=key, project_id=project_id, record=record,
                    outcome=effect)
                refreshed = ledger.fetch_record(key, project_id)
            except (IdempotencyLedgerError, OSError) as exc:
                return self._ledger_error_response(
                    key, receipt, digest, project, room, scope, before,
                    transport, transport_actor, exc)
            if (refreshed is not None
                    and refreshed.get("state") == LEDGER_STATE_COMPLETED):
                return self._ledger_completed_response(
                    ledger, refreshed, key, receipt, digest, project, room,
                    scope, before, transport, transport_actor)
            return self._ledger_in_progress_response(
                key, receipt, digest, project, room, scope, before,
                transport, transport_actor, record)
        # No authoritative effect exists for this key.
        if decision.kind == LEDGER_DECISION_CONTENT_DIVERGENT:
            # Never fork different content under one key.  After the stale
            # threshold a terminal rejection un-bricks the client without
            # re-execution; the rejection is deliberately NOT recorded as
            # the key outcome so a late-settling holder stays truthful.
            if (record is not None
                    and ledger.record_age_seconds(record)
                    > ledger.stale_claim_seconds):
                return self._ledger_mismatch_response(
                    key, receipt, digest, project, room, scope, before,
                    transport, transport_actor, record, None, stale=True)
            return self._ledger_in_progress_response(
                key, receipt, digest, project, room, scope, before,
                transport, transport_actor, record)
        if (record is not None
                and ledger.record_age_seconds(record)
                > ledger.stale_claim_seconds):
            try:
                new_owner = ledger.take_over(
                    key=key, project_id=project_id, record=record)
            except (IdempotencyLedgerError, OSError) as exc:
                return self._ledger_error_response(
                    key, receipt, digest, project, room, scope, before,
                    transport, transport_actor, exc)
            if new_owner is not None:
                set_active_claim(ActiveClaim(
                    ledger=ledger, key=key, project_id=project_id,
                    owner=new_owner))
                return None
        return self._ledger_in_progress_response(
            key, receipt, digest, project, room, scope, before,
            transport, transport_actor, record)

    def _ledger_recovery_scan(self, record, room):
        """Determine from durable facts whether the first attempt produced
        an authoritative effect.  Mirrors the gateway's existing dedup
        scans: the candidate store (report_id / evidence content_hash) and
        the historical ingestion envelopes (written before the canonical
        commit, so their presence proves a completed commit even when the
        holder crashed before marking the candidate APPROVED)."""
        first_receipt_id = record["first_receipt_id"]
        first_payload_hash = record["first_payload_hash"]
        project_id = record["project_id"]
        candidate = None
        for item in self.write_loop.store.all():
            if item.get("project_id") != project_id:
                continue
            fetch = (item.get("intake_source") or {}).get("fetch") or {}
            evidence_hash = (item.get("evidence") or {}).get("content_hash")
            if (fetch.get("report_id") == first_receipt_id
                    or (item.get("room_id") == room["room_id"]
                        and evidence_hash == first_payload_hash)):
                if item.get("status") == "APPROVED":
                    candidate = item
                    break
                if candidate is None:
                    candidate = item
        if (candidate is not None
                and candidate.get("status") == "APPROVED"
                and not _candidate_incomplete(candidate)):
            return self._ledger_effect_outcome(
                record, ingestion_status=INGESTION_ACCEPTED,
                candidate=candidate, canonical_effect="EXISTING_CANONICAL",
                reason_code="IDEMPOTENT_REPLAY")
        historical, _unused = self._historical_ingestion(
            first_payload_hash, room["room_id"])
        if historical is not None:
            status = historical.get("status")
            if status in ("COMMITTED_CHECKPOINTED", "IDEMPOTENT_REPLAY",
                          "DUPLICATE_SOURCE"):
                return self._ledger_effect_outcome(
                    record, ingestion_status=INGESTION_ACCEPTED,
                    candidate=candidate,
                    canonical_effect="EXISTING_HISTORICAL_INGESTION",
                    reason_code="IDEMPOTENT_REPLAY",
                    ingestion_id=historical.get("ingestion_id"),
                    ingestion_status_label=status)
            if status in _INCOMPLETE_INGESTION_STATUSES:
                return self._ledger_effect_outcome(
                    record, ingestion_status=INGESTION_CONFLICT,
                    candidate=candidate,
                    canonical_effect="UNKNOWN_REQUIRES_RECONCILIATION",
                    reason_code="HISTORICAL_INGESTION_INCOMPLETE",
                    ingestion_id=historical.get("ingestion_id"),
                    ingestion_status_label=status)
        if candidate is not None and _candidate_incomplete(candidate):
            return self._ledger_effect_outcome(
                record, ingestion_status=INGESTION_CONFLICT,
                candidate=candidate,
                canonical_effect="UNKNOWN_REQUIRES_RECONCILIATION",
                reason_code="CANDIDATE_INCOMPLETE_RECONCILIATION")
        # A non-approved candidate (DETECTED / READY_FOR_REVIEW / STALE /
        # FAILED / PREPARED-without-envelope) carries no canonical effect.
        return None

    @staticmethod
    def _ledger_effect_outcome(record, *, ingestion_status, candidate,
                               canonical_effect, reason_code,
                               ingestion_id=None,
                               ingestion_status_label=None):
        outcome = {
            "transport_status": TRANSPORT_OK,
            "ingestion_status": ingestion_status,
            "reason_code": reason_code,
            "receipt_id": record["first_receipt_id"],
            "receipt_digest": record["normalized_digest"],
            "candidate_id": (candidate or {}).get("candidate_id"),
            "candidate_status": (candidate or {}).get("status"),
            "canonical_effect": canonical_effect,
            "canonical_revision": None,
            "approved_by": (candidate or {}).get("approved_by"),
        }
        if ingestion_id is not None:
            outcome["existing_ingestion_id"] = ingestion_id
            outcome["existing_ingestion_status"] = ingestion_status_label
        return outcome

    def _ledger_completed_response(self, ledger, record, key, receipt,
                                   digest, project, room, scope, before,
                                   transport, transport_actor):
        try:
            outcome = ledger.decode_outcome(record)
        except IdempotencyLedgerError as exc:
            return self._ledger_error_response(
                key, receipt, digest, project, room, scope, before,
                transport, transport_actor, exc)
        if record["normalized_digest"] != digest:
            return self._ledger_mismatch_response(
                key, receipt, digest, project, room, scope, before,
                transport, transport_actor, record, outcome)
        return self._ledger_replay_response(
            key, receipt, digest, project, room, scope, before, transport,
            transport_actor, outcome, source="LEDGER", recovered=False)

    def _ledger_replay_response(self, key, receipt, digest, project, room,
                                scope, before, transport, transport_actor,
                                outcome, *, source, recovered):
        body = self._base(
            receipt=receipt, digest=digest, project=project, room=room,
            canonical_revision=(outcome.get("canonical_revision")
                                or before["revision"]),
            transport_status=(outcome.get("transport_status")
                              or TRANSPORT_OK),
            ingestion_status=outcome.get("ingestion_status"),
            reason_code="IDEMPOTENT_REPLAY",
            candidate={"candidate_id": outcome.get("candidate_id"),
                       "status": outcome.get("candidate_status")},
            idempotent_replay=True,
            canonical_effect=(outcome.get("canonical_effect") or "NONE"))
        if outcome.get("handoff_snapshot") is not None:
            body["handoff_snapshot"] = outcome["handoff_snapshot"]
        if outcome.get("approved_by"):
            body["approved_by"] = outcome["approved_by"]
        if outcome.get("existing_ingestion_id") is not None:
            body["existing_ingestion_id"] = outcome["existing_ingestion_id"]
            body["existing_ingestion_status"] = outcome.get(
                "existing_ingestion_status")
        body["idempotency"] = {
            "key": key,
            "source": source,
            "state": "COMPLETED",
            "original_receipt_id": outcome.get("receipt_id"),
            "original_receipt_digest": outcome.get("receipt_digest"),
        }
        if recovered or outcome.get("recovered"):
            body["idempotency"]["recovered"] = True
        body["candidate_created"] = False
        return self._ledger_finalize_body(
            body, receipt, project, scope, before, transport,
            transport_actor, canonical_write=False)

    def _ledger_mismatch_response(self, key, receipt, digest, project, room,
                                  scope, before, transport, transport_actor,
                                  record, outcome, stale=False):
        if stale:
            reason_code = "IDEMPOTENCY_KEY_STALE_CONTENT_MISMATCH"
            message = ("the unsettled first attempt for this key used "
                       "different content and left no authoritative effect; "
                       "submit the new content under a new key")
            original = {"receipt_id": record["first_receipt_id"],
                        "state": "CLAIMED_NO_EFFECT"}
        else:
            reason_code = "IDEMPOTENCY_PAYLOAD_MISMATCH"
            message = ("this idempotency key was already completed with "
                       "different content; the original effect stands; use "
                       "a new key for new content")
            original = outcome or {"receipt_id": record["first_receipt_id"]}
        body = self._base(
            receipt=receipt, digest=digest, project=project, room=room,
            canonical_revision=before["revision"],
            transport_status=TRANSPORT_OK,
            ingestion_status=INGESTION_REJECTED,
            reason_code=reason_code,
            canonical_effect="NONE",
            message=message)
        body["idempotency"] = {
            "key": key,
            "state": record.get("state"),
            "original_outcome": original,
        }
        body["candidate_created"] = False
        return self._ledger_finalize_body(
            body, receipt, project, scope, before, transport,
            transport_actor, canonical_write=False)

    def _ledger_conflict_response(self, key, receipt, digest, project, room,
                                  scope, before, transport, transport_actor,
                                  record):
        body = self._base(
            receipt=receipt, digest=digest, project=project, room=room,
            canonical_revision=before["revision"],
            transport_status=TRANSPORT_OK,
            ingestion_status=INGESTION_REJECTED,
            reason_code="IDEMPOTENCY_KEY_CONFLICT",
            canonical_effect="NONE",
            message=("this idempotency key is bound to a different actor "
                     "binding; the first submission wins"))
        body["idempotency"] = {
            "key": key,
            "state": record.get("state"),
            "bound_actor_binding": record["actor_binding"],
        }
        body["candidate_created"] = False
        return self._ledger_finalize_body(
            body, receipt, project, scope, before, transport,
            transport_actor, canonical_write=False)

    def _ledger_in_progress_response(self, key, receipt, digest, project,
                                     room, scope, before, transport,
                                     transport_actor, record):
        body = self._base(
            receipt=receipt, digest=digest, project=project, room=room,
            canonical_revision=before["revision"],
            transport_status=TRANSPORT_RETRYABLE,
            ingestion_status=None,
            reason_code="SUBMISSION_IN_PROGRESS",
            canonical_effect="NONE",
            message=("another attempt holds this idempotency key and has "
                     "not settled; the effect, if any, will be reconciled "
                     "from durable facts on retry"))
        body["idempotency"] = {
            "key": key,
            "source": "LEDGER",
            "state": (record or {}).get("state", "CLAIMED"),
        }
        body["candidate_created"] = False
        return self._ledger_finalize_body(
            body, receipt, project, scope, before, transport,
            transport_actor, canonical_write=False)

    def _ledger_error_response(self, key, receipt, digest, project, room,
                               scope, before, transport, transport_actor,
                               exc):
        body = self._base(
            receipt=receipt, digest=digest, project=project, room=room,
            canonical_revision=before["revision"],
            transport_status=TRANSPORT_RETRYABLE,
            ingestion_status=None,
            reason_code="IDEMPOTENCY_LEDGER_UNAVAILABLE",
            canonical_effect="NONE",
            message="idempotency ledger unavailable: %s" % (exc,))
        body["idempotency"] = {"key": key, "state": "UNAVAILABLE"}
        body["candidate_created"] = False
        return self._ledger_finalize_body(
            body, receipt, project, scope, before, transport,
            transport_actor, canonical_write=False)

    def _ledger_finalize_body(self, body, receipt, project, scope, before,
                              transport, transport_actor, canonical_write):
        policy = self._bind_policy_actor(
            self.policy.evaluate("receipt.submit", scope=scope),
            transport_actor)
        body["policy"] = policy
        result = {
            "transport_status": body.get("transport_status"),
            "ingestion_status": body.get("ingestion_status"),
            "reason_code": body.get("reason_code"),
            "candidate_id": body.get("candidate_id"),
            "canonical_write": canonical_write,
            "idempotency_key": (body.get("idempotency") or {}).get("key"),
        }
        try:
            body["audit_receipt"] = self.audit.record(
                action="receipt.submit", project=project, scope=scope,
                input_reference="receipt:%s" % receipt["receipt_id"],
                policy=policy, canonical_before=before,
                canonical_after=before, result=result,
                actor=self._audit_actor(transport_actor))
        except Exception as exc:
            body["warnings"].append(
                "Ledger audit append pending (%s)." % type(exc).__name__)
        return self._stamp_identity(
            body, receipt, transport_actor, transport, policy)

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

    def _validate_registered_actor(self, receipt):
        partner = self.actor_registry.show(receipt.get("actor"))
        if partner["onboarding_status"] != ENABLED:
            raise ReceiptValidationError(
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
        observation = (receipt.get("extensions") or {}).get("observation")
        if observation is not None:
            head.extend([
                "observation_observed_at=%s" % observation["observed_at"],
                "observation_target=%s" % observation["target"],
                "observation_target_revision=%s" % (
                    observation["target_revision"]
                    if observation["target_revision"] is not None else "null"),
            ])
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
                       before, after, result, transport_actor=None):
        try:
            return self.audit.outcome(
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
                actor=self._audit_actor(transport_actor)), None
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
        if message:
            body["message"] = str(message)[:512]
        return body
