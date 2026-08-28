"""Protocol-independent WEB_CHATGPT Engineering Orchestrator Gateway."""
import hashlib
from pathlib import Path

from runtime.ids import ulid

from .audit import GatewayAudit
from .canonical import CanonicalSession
from .goal_ledger import GoalLedgerStore
from .goal_projection import GoalTreeProjection
from .contracts import DEFAULT_RECALL_BUDGET
from .gateway_contracts import (
    ACTOR, GatewayError, MAX_INLINE_EVIDENCE_BYTES, public_candidate,
    public_error_message, public_evidence, response, sanitize_remote,
    validate_payload_shape,
)
from .health import build_health
from .paths import canonical_root, readmodel_dir, run_dir
from .policy import PolicyEngine
from .projects import (
    ProjectResolutionError, detect_project_from_query, known_projects,
    resolve_project,
)
from .recall import RecallEngine, RecallError
from .receipt_gateway import MACHINE_CONTRACT_APPROVER, ReceiptGateway
from .relation_work import (RelationApprovalStale, RelationWork,
                            RelationWorkError, _room_scope)
from .write_loop import ApprovalBindingError, WriteLoop, WriteLoopError
from .write_frontdoor_contract import (
    CANDIDATE_REQUEST_FIELDS as _CANDIDATE_REQUEST_FIELDS,
    WRITE_ACTIONS,
    build_write_frontdoor_contract,
)


_RELATION_REQUEST_FIELDS = {
    "list": {"project_id", "actor"},
    "inspect": {"project_id", "operation_id", "actor"},
    "prepare": {
        "project_id", "from_entity_id", "to_entity_id", "relation_type",
        "provenance_refs", "valid_from", "valid_to", "actor",
    },
    "reject": {"project_id", "operation_id", "reason", "actor"},
    "commit": {
        "project_id", "operation_id", "confirm",
        "review_packet_digest_confirm", "approval_note", "actor",
    },
}

_METADATA_FIELDS = frozenset({
    "approval_note", "reason", "report_id", "source_revision",
    "source_filename", "attachment_type", "valid_from", "valid_to",
})


def _validate_closed_request(action, request, catalog):
    allowed = catalog.get(action)
    if allowed is None:
        raise GatewayError("UNKNOWN_ACTION", "unknown workflow action")
    unknown = sorted(set(request) - allowed)
    if unknown:
        raise GatewayError(
            "INVALID_FIELD", "unsupported request fields: %s" % ", ".join(unknown))
    for field in sorted(_METADATA_FIELDS & set(request)):
        value = request.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            raise GatewayError("INVALID_METADATA", "%s must be text" % field)
        if len(value) > 2048:
            raise GatewayError("INVALID_METADATA", "%s exceeds metadata limit" % field)
        if sanitize_remote(value, field) != value:
            raise GatewayError(
                "SENSITIVE_METADATA", "%s contains sensitive metadata" % field)
        if field == "source_filename" and (
                "/" in value or "\\" in value or Path(value).name != value):
            raise GatewayError(
                "SENSITIVE_METADATA", "source_filename must be a basename")


class OrchestratorGateway:
    def __init__(self, canonical_root_dir=None, run_dir_path=None,
                 readmodel_dir_path=None, delegation_mode=None):
        self.data_dir = str(Path(canonical_root_dir or canonical_root()).resolve())
        self.run_dir = Path(run_dir_path or run_dir())
        self.readmodel_dir = str(Path(readmodel_dir_path or readmodel_dir()).resolve())
        self.policy = PolicyEngine(delegation_mode)
        self.recall_engine = RecallEngine(self.data_dir)
        self.write_loop = WriteLoop(
            canonical_root_dir=self.data_dir, run_dir_path=str(self.run_dir),
            readmodel_dir_path=self.readmodel_dir)
        self.relations = RelationWork(
            canonical_root_dir=self.data_dir, run_dir_path=str(self.run_dir),
            readmodel_dir_path=self.readmodel_dir)
        self.audit = GatewayAudit(self.run_dir)
        self.goal_ledger = GoalLedgerStore(
            self.run_dir, canonical_root_dir=self.data_dir)
        self.goal_projection = GoalTreeProjection(self.goal_ledger)
        self.receipts = ReceiptGateway(
            data_dir=self.data_dir, run_dir=self.run_dir,
            readmodel_dir=self.readmodel_dir, write_loop=self.write_loop,
            policy=self.policy, audit=self.audit,
            goal_ledger=self.goal_ledger)

    # ------------------------------------------------------------------
    # Read surface
    # ------------------------------------------------------------------
    def write_contract(self):
        return response(
            status="OK", project={}, scope={}, canonical_revision=None,
            result=build_write_frontdoor_contract())

    def project_context(self, project_id=None):
        try:
            project, scope, snapshot, result = self._context(project_id)
            return response(status="OK", project=project, scope=scope,
                            canonical_revision=snapshot["revision"], result=result)
        except Exception as exc:
            return self._error(exc, project_id=project_id)

    def project_discover(self, *, query=None, working_dir=None):
        """Resolve one project mechanically without selecting a canonical default."""
        try:
            validate_payload_shape({"query": query, "working_dir": working_dir})
            with CanonicalSession(self.data_dir) as canon:
                candidates = sanitize_remote(known_projects(canon))
                revision = canon.canonical_revision()
                if working_dir is not None:
                    resolved = resolve_project(
                        working_dir=working_dir, canonical=canon,
                        run_dir_path=str(self.run_dir))
                elif query is not None:
                    project_id = detect_project_from_query(query)
                    if project_id is None:
                        return self._project_discovery_required(
                            candidates, revision)
                    resolved = resolve_project(project_id, canonical=canon)
                    resolved["method"] = "query_alias"
                else:
                    return self._project_discovery_required(
                        candidates, revision)
            project = {
                "project_id": resolved["project_id"],
                "method": resolved["method"],
                "verified": resolved["verified"],
            }
            return response(
                status="OK", project=project, scope={},
                canonical_revision=revision,
                result={
                    "project_id": resolved["project_id"],
                    "resolved_project_id": resolved["project_id"],
                    "resolution_method": resolved["method"],
                    "verified": resolved["verified"],
                    "known_projects": candidates,
                })
        except ProjectResolutionError:
            try:
                with CanonicalSession(self.data_dir) as canon:
                    candidates = sanitize_remote(known_projects(canon))
                    revision = canon.canonical_revision()
            except Exception:
                candidates, revision = [], None
            return self._project_discovery_required(candidates, revision)
        except Exception as exc:
            return self._error(exc)

    def recall(self, *, query, project_id=None, intent="CURRENT_CONTEXT",
               budget=DEFAULT_RECALL_BUDGET, include_history=False,
               include_provenance=False, closed_room_ids=None):
        request = {
            "query": query, "project_id": project_id, "intent": intent,
            "budget": budget, "include_history": include_history,
            "include_provenance": include_provenance,
            "closed_room_ids": closed_room_ids or [],
        }
        try:
            validate_payload_shape(request)
            if request["project_id"] is None:
                request["project_id"] = self._only_active_project_id()
            pack = self.recall_engine.recall(request)
            evidence = self._pack_evidence(pack)
            status = "OK"
            if ((pack.get("explanation") or {}).get("evidence_status")
                    == "EVIDENCE_GAP"):
                status = "EVIDENCE_GAP"
            return response(
                status=status, project=pack.get("project"), scope=pack.get("scope"),
                canonical_revision=pack.get("canonical_revision"),
                evidence=evidence, result=sanitize_remote(pack),
                warnings=list((pack.get("explanation") or {}).get("warnings") or []))
        except Exception as exc:
            return self._error(exc, project_id=project_id)

    def explain(self, *, query, project_id=None, budget=DEFAULT_RECALL_BUDGET,
                closed_room_ids=None):
        return self.recall(
            query=query, project_id=project_id, intent="WHY", budget=budget,
            include_history=True, include_provenance=True,
            closed_room_ids=closed_room_ids)

    def health(self, project_id=None):
        try:
            project, scope, snapshot, _result = self._context(project_id)
            report = build_health(
                canonical_root_dir=self.data_dir, run_dir_path=str(self.run_dir),
                readmodel_dir_path=self.readmodel_dir, store=self.write_loop.store,
                project_id=project["project_id"],
                allowed_room_ids=scope["room_ids"])
            return response(
                status="OK", project=project, scope=scope,
                canonical_revision=snapshot["revision"],
                result=sanitize_remote(report),
                warnings=[] if report.get("latest_failure") is None else [
                    "Latest ingestion attempt is available through scoped inspection."])
        except Exception as exc:
            return self._error(exc, project_id=project_id)

    def inspect(self, *, kind, project_id=None, limit=50, identifier=None):
        try:
            project, scope, snapshot, _result = self._context(project_id)
            limit = max(1, min(int(limit), 200))
            if kind == "candidates":
                if identifier:
                    item = self.write_loop.store.get(identifier)
                    if item is not None and item.get("project_id") != project["project_id"]:
                        raise GatewayError("CANDIDATE_NOT_FOUND", "candidate not found")
                    result = public_candidate(item)
                else:
                    result = [public_candidate(item) for item in
                              self.write_loop.store.all()
                              if item.get("project_id") == project["project_id"]][-limit:]
            elif kind == "receipt_candidate":
                if not identifier:
                    raise GatewayError(
                        "RECEIPT_ID_REQUIRED",
                        "receipt_candidate requires an exact receipt_id")
                matches = [item for item in
                           self.write_loop.store.by_receipt_id(identifier)
                           if item.get("project_id") == project["project_id"]]
                if not matches:
                    raise GatewayError(
                        "RECEIPT_CANDIDATE_NOT_FOUND",
                        "receipt candidate binding not found")
                if len(matches) != 1:
                    raise GatewayError(
                        "RECEIPT_CANDIDATE_CONFLICT",
                        "receipt has multiple candidate bindings")
                item = matches[0]
                refs = item.get("canonical_refs") or {}
                result = {
                    "receipt_id": identifier,
                    "candidate_id": item.get("candidate_id"),
                    "candidate_status": item.get("status"),
                    "checkpoint_id": refs.get("checkpoint_id"),
                    "canonical_revision": refs.get("canonical_revision"),
                }
            elif kind == "relation_operations":
                if identifier:
                    item = self.relations.get(identifier)
                    if item is not None and item.get("project_id") != project["project_id"]:
                        raise GatewayError(
                            "RELATION_OPERATION_NOT_FOUND",
                            "relation operation not found")
                    result = item
                else:
                    result = [item for item in self.relations.all()
                              if item.get("project_id") == project["project_id"]][-limit:]
                result = sanitize_remote(result)
            elif kind == "relations":
                allowed = set(scope["room_ids"])
                with CanonicalSession(self.data_dir) as canon:
                    rows = []
                    for relation in canon.entities_by_type("RELATION"):
                        left = canon.get_entity(relation.get("from_entity_id"))
                        right = canon.get_entity(relation.get("to_entity_id"))
                        rooms = _room_scope(left or {}) | _room_scope(right or {})
                        if rooms and rooms.issubset(allowed):
                            rows.append(relation)
                    result = sorted(rows, key=lambda row: row["relation_id"])[-limit:]
            elif kind == "audit":
                result = [item for item in self.audit.recent(200)
                          if (item.get("project") or {}).get("project_id")
                          == project["project_id"]][-limit:]
            elif kind == "authority":
                allowed = set(scope["room_ids"])
                with CanonicalSession(self.data_dir) as canon:
                    decisions = [{
                        "decision_id": item.get("decision_id"),
                        "title": item.get("title"),
                        "authority": item.get("authority"),
                        "decision_status": item.get("decision_status"),
                        "room_id": item.get("room_id"),
                        "provenance_refs": sorted(
                            item.get("provenance_refs") or []),
                        "evidence_refs": sorted(item.get("evidence_refs") or []),
                    } for item in canon.entities_by_type("DECISION")
                        if item.get("room_id") in allowed]
                    provenance = [public_evidence(item)
                                  for item in canon.entities_by_type("PROVENANCE")
                                  if item.get("room_scope") in allowed]
                result = {
                    "actor": dict(ACTOR),
                    "delegation_mode": self.policy.delegation_mode,
                    "decisions": sorted(
                        decisions, key=lambda item: item["decision_id"])[-limit:],
                    "provenance": sorted(
                        provenance,
                        key=lambda item: item["provenance_id"])[-limit:],
                }
            elif kind == "goal_current":
                result = self.goal_projection.goal_current(
                    project["project_id"])
            elif kind == "goal_history":
                if not identifier:
                    raise GatewayError(
                        "GOAL_ID_REQUIRED",
                        "goal_history requires an exact root_goal_id")
                result = self.goal_projection.goal_history(
                    project["project_id"], identifier)
            elif kind == "goal_evidence":
                if not identifier:
                    raise GatewayError(
                        "GOAL_ID_REQUIRED",
                        "goal_evidence requires an exact goal_id")
                result = self.goal_projection.goal_evidence(
                    project["project_id"], identifier)
            elif kind in ("failures", "projection"):
                report = build_health(
                    canonical_root_dir=self.data_dir, run_dir_path=str(self.run_dir),
                    readmodel_dir_path=self.readmodel_dir, store=self.write_loop.store,
                    project_id=project["project_id"],
                    allowed_room_ids=scope["room_ids"])
                if kind == "failures":
                    result = {"rejected_attempts": report.get("rejected_attempts"),
                              "latest_failure": report.get("latest_failure")}
                else:
                    result = {key: report.get(key) for key in
                              ("canonical", "sqlite", "fts", "read_model")}
            elif kind == "policy":
                result = {"delegation_mode": self.policy.delegation_mode,
                          "actor": dict(ACTOR)}
            elif kind == "handoff_snapshots":
                rows = [row for row in self.receipts.handoffs.all()
                        if row.get("project_id") == project["project_id"]]
                if identifier:
                    result = next((row for row in rows
                                   if row.get("snapshot_id") == identifier), None)
                else:
                    result = rows[-limit:]
            else:
                raise GatewayError("UNKNOWN_INSPECTION", "unknown inspect kind")
            result_status = (result.get("status")
                             if kind in (
                                 "goal_current", "goal_history", "goal_evidence")
                             and isinstance(result, dict)
                             else "OK")
            return response(status=result_status, project=project, scope=scope,
                            canonical_revision=snapshot["revision"],
                            result=sanitize_remote(result))
        except Exception as exc:
            return self._error(exc, project_id=project_id)

    # ------------------------------------------------------------------
    # Candidate workflow
    # ------------------------------------------------------------------
    def submit_engineering_receipt(self, receipt, *, transport="MCP",
                                   submission_scope="PROJECT"):
        """One external Receipt entry; never directly appends Journal events."""
        return self.receipts.submit(
            receipt, transport=transport, submission_scope=submission_scope)

    def memory_work(self, *, action, request):
        request = dict(request or {})
        attempt_receipt = None
        before = None
        project = None
        scope = None
        policy = None
        input_ref = "candidate:%s" % (request.get("candidate_id") or "new")
        try:
            validate_payload_shape(request)
            _validate_closed_request(action, request, _CANDIDATE_REQUEST_FIELDS)
            candidate = None
            if request.get("candidate_id"):
                candidate = self.write_loop.store.get(request["candidate_id"])
            if (candidate is not None and request.get("project_id") is not None
                    and request.get("project_id") != candidate.get("project_id")):
                raise GatewayError("CANDIDATE_NOT_FOUND", "candidate not found")
            project_id = request.get("project_id") or (
                candidate.get("project_id") if candidate else None)
            project, scope, before, _context = self._context(project_id)
            if (candidate is not None
                    and (candidate.get("project_id") != project["project_id"]
                         or candidate.get("room_id") not in set(scope["room_ids"]))):
                raise GatewayError("CANDIDATE_NOT_FOUND", "candidate not found")
            if action in ("inspect", "list"):
                result = (public_candidate(candidate) if action == "inspect" else
                          [public_candidate(item) for item in self.write_loop.store.all()
                           if item.get("project_id") == project["project_id"]])
                return response(status="OK", project=project, scope=scope,
                                canonical_revision=before["revision"], result=result)
            if action not in WRITE_ACTIONS:
                raise GatewayError("UNKNOWN_ACTION", "unknown memory_work action")
            policy_action = "candidate.%s" % (
                "approve" if action == "ingest" else action)
            policy = self._candidate_policy(policy_action, candidate, request, scope)
            if policy["decision"] != "ALLOW":
                return self._policy_stop(
                    policy, project, scope, before, policy_action,
                    "candidate:%s" % (request.get("candidate_id") or "new"),
                    public_candidate(candidate))
            attempt_receipt = self.audit.begin(
                action=policy_action, project=project, scope=scope,
                input_reference=input_ref, policy=policy,
                canonical_before=before)
            result, input_ref = self._apply_candidate_action(action, request, candidate)
            after = self._snapshot()
            ledger_warnings = self._emit_candidate_ledger(action, result)
            audit_receipt, audit_warnings = self._audit_outcome(
                attempt_receipt=attempt_receipt, action=policy_action,
                project=project, scope=scope, input_reference=input_ref,
                policy=policy, canonical_before=before, canonical_after=after,
                result={"status": result.get("status"),
                        "candidate_id": result.get("candidate_id")})
            return response(
                status=result.get("status") or "OK", project=project, scope=scope,
                canonical_revision=after["revision"], result=result,
                evidence=[result.get("evidence")] if result.get("evidence") else [],
                warnings=audit_warnings + ledger_warnings,
                audit_receipt=audit_receipt, policy=policy)
        except Exception as exc:
            return self._write_error(exc, action="candidate.%s" % action,
                                     request=request,
                                     attempt_receipt=attempt_receipt,
                                     canonical_before=before, project=project,
                                     scope=scope, policy=policy,
                                     input_reference=input_ref)

    def _apply_candidate_action(self, action, request, candidate):
        if action == "create":
            raw = self._inline_bytes(request)
            created = self.write_loop.intake_agent_report(
                raw, agent_name="WEB_CHATGPT",
                report_id=request.get("report_id") or ("MCP-" + ulid()),
                candidate_type=request.get("candidate_type") or "EXPLICIT_REMEMBER",
                claim=request.get("claim") or "",
                claim_domain=request.get("claim_domain") or "INTERPRETATION",
                project_id=request.get("project_id") or self._only_active_project_id(),
                source_revision=request.get("source_revision"),
                sensitivity_hint=request.get("sensitivity_hint"),
                confidence=request.get("confidence") or "MEDIUM",
                authority_level=None, verification_status=None,
                source_filename=request.get("source_filename"),
                note="WEB_CHATGPT MCP candidate")
            public = public_candidate(created)
            return public, "inline-agent-report:%s" % (
                (created.get("evidence") or {}).get("content_hash") or "accepted")
        if candidate is None:
            raise GatewayError("CANDIDATE_NOT_FOUND", "candidate not found")
        candidate_id = candidate["candidate_id"]
        if action == "revise":
            allowed = {key: request[key] for key in (
                "claim", "claim_domain", "confidence", "sensitivity_hint")
                       if key in request}
            revised = self.write_loop.revise(candidate_id, **allowed)
            return public_candidate(revised), "candidate:%s" % candidate_id
        if action == "attach_evidence":
            raw = self._inline_bytes(request)
            updated = self.write_loop.attach_evidence(
                candidate_id, raw, agent_name="WEB_CHATGPT",
                report_id=request.get("report_id") or ("MCP-" + ulid()),
                source_revision=request.get("source_revision"),
                sensitivity_hint=request.get("sensitivity_hint"),
                source_filename=request.get("source_filename"),
                attachment_type=request.get("attachment_type") or "SUPPORTING")
            return public_candidate(updated), "candidate:%s" % candidate_id
        if action == "reject":
            updated = self.write_loop.reject(candidate_id, request.get("reason") or "")
            return public_candidate(updated), "candidate:%s" % candidate_id
        if action == "prepare":
            self.write_loop.prepare(candidate_id)
            updated = self.write_loop.store.get(candidate_id)
            return public_candidate(updated), "candidate:%s" % candidate_id
        if action in ("approve", "ingest"):
            current = self.write_loop.store.get(candidate_id)
            if current is None:
                raise GatewayError("CANDIDATE_NOT_FOUND", "candidate not found")
            # This path is reachable only when policy has mechanically allowed
            # a routine write.  Caller-supplied confirm/digests never satisfy a
            # REQUIRE_CONFIRMATION decision; routine writes bind internally to
            # the exact prepared packet.
            candidate_digest_confirm = current.get("candidate_digest")
            review_digest_confirm = current.get("review_packet_digest")
            committed = self.write_loop.approve(
                candidate_id,
                candidate_digest_confirm=candidate_digest_confirm,
                review_packet_digest_confirm=review_digest_confirm,
                approved_by=MACHINE_CONTRACT_APPROVER,
                approval_note=request.get("approval_note"))
            updated = self.write_loop.store.get(candidate_id)
            return public_candidate(updated), "candidate:%s" % candidate_id
        raise GatewayError("UNKNOWN_ACTION", "unknown candidate action")

    def _emit_candidate_ledger(self, action, result):
        event_type = {
            "prepare": "CANDIDATE_READY",
            "approve": "CANDIDATE_APPROVED",
            "ingest": "CANDIDATE_APPROVED",
            "reject": "CANDIDATE_REJECTED",
        }.get(action)
        expected_status = {
            "CANDIDATE_READY": "READY_FOR_REVIEW",
            "CANDIDATE_APPROVED": "APPROVED",
            "CANDIDATE_REJECTED": "REJECTED",
        }.get(event_type)
        if event_type is None or result.get("status") != expected_status:
            return []
        candidate = self.write_loop.store.get(result.get("candidate_id"))
        if candidate is None:
            return []
        try:
            self.goal_ledger.emit(event_type, candidate=candidate)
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

    # ------------------------------------------------------------------
    # Relation workflow
    # ------------------------------------------------------------------
    def relation_work(self, *, action, request):
        request = dict(request or {})
        attempt_receipt = None
        before = None
        project = None
        scope = None
        policy = None
        input_ref = "relation-operation:%s" % (
            request.get("operation_id") or "new")
        try:
            validate_payload_shape(request)
            _validate_closed_request(action, request, _RELATION_REQUEST_FIELDS)
            operation = (self.relations.get(request.get("operation_id"))
                         if request.get("operation_id") else None)
            if (operation is not None and request.get("project_id") is not None
                    and request.get("project_id") != operation.get("project_id")):
                raise GatewayError("RELATION_OPERATION_NOT_FOUND",
                                   "relation operation not found")
            if action == "commit":
                self.relations.heal_checkpoint_for_continuation(operation)
            project_id = request.get("project_id") or (
                operation.get("project_id") if operation else None)
            project, scope, before, _context = self._context(project_id)
            if (operation is not None
                    and operation.get("project_id") != project["project_id"]):
                raise GatewayError("RELATION_OPERATION_NOT_FOUND",
                                   "relation operation not found")
            if action in ("inspect", "list"):
                result = (operation if action == "inspect" else [
                    item for item in self.relations.all()
                    if item.get("project_id") == project["project_id"]])
                return response(status="OK", project=project, scope=scope,
                                canonical_revision=before["revision"],
                                result=sanitize_remote(result))
            policy_action = "relation.%s" % action
            trusted_confirmation = None
            if action == "prepare":
                policy = self.policy.evaluate(policy_action, scope=scope)
            elif action == "reject":
                policy = self.policy.evaluate("relation.prepare", scope=scope)
                policy_action = "relation.reject"
            elif action == "commit":
                if operation is None:
                    raise GatewayError("RELATION_OPERATION_NOT_FOUND",
                                       "relation operation not found")
                relation = operation["relation"]
                trusted_confirmation = self.relations.trusted_confirmation(
                    operation["operation_id"])
                bound = trusted_confirmation is not None
                policy = self.policy.evaluate(
                    "relation.commit", scope={
                        "authority_scope": ("GLOBAL" if any(
                            room_id.startswith("ROOM-") and room_id == scope.get("global_room_id")
                            for room_id in operation.get("scope", {}).get("room_ids", []))
                                            else "ROOM")},
                    authority_impact=("HIGH" if relation.get("relation_type")
                                      in ("SUPERSEDES", "CONTRADICTS", "RESOLVES")
                                      else "ROUTINE"),
                    evidence_complete=self._relation_evidence_complete(
                        relation.get("provenance_refs") or []),
                    relation_type=relation.get("relation_type"),
                    bound_confirmation=bound)
            else:
                raise GatewayError("UNKNOWN_ACTION", "unknown relation_work action")
            if policy["decision"] != "ALLOW":
                return self._policy_stop(
                    policy, project, scope, before, policy_action,
                    "relation-operation:%s" % (request.get("operation_id") or "new"),
                    sanitize_remote(operation))
            attempt_receipt = self.audit.begin(
                action=policy_action, project=project, scope=scope,
                input_reference=input_ref, policy=policy,
                canonical_before=before)
            if action == "prepare":
                result = self.relations.prepare(
                    project_id=project["project_id"],
                    from_entity_id=request.get("from_entity_id"),
                    to_entity_id=request.get("to_entity_id"),
                    relation_type=request.get("relation_type"),
                    provenance_refs=request.get("provenance_refs") or [],
                    valid_from=request.get("valid_from"), valid_to=request.get("valid_to"))
                input_ref = "relation:%s" % result["relation"]["relation_id"]
            elif action == "reject":
                result = self.relations.reject(
                    request.get("operation_id"), request.get("reason") or "")
                input_ref = "relation-operation:%s" % request.get("operation_id")
            else:
                # Both trusted-local and delegated routine commits are bound to
                # the immutable prepared digest internally.  The MCP caller's
                # public digest is never an approval credential.
                review_digest = operation.get("review_packet_digest")
                confirmation_id = (
                    trusted_confirmation.get("confirmation_id")
                    if policy.get("confirmation_used")
                    and trusted_confirmation is not None else None)
                result = self.relations.commit(
                    request.get("operation_id"),
                    review_packet_digest_confirm=review_digest,
                    approved_by="WEB_CHATGPT",
                    approval_note=request.get("approval_note"),
                    confirmation_id=confirmation_id)
                input_ref = "relation-operation:%s" % request.get("operation_id")
            if result.get("status") == "COMMITTED_UNCHECKPOINTED":
                after = {
                    "revision": None,
                    "sequence": before.get("sequence") + len(
                        result.get("event_ids") or []),
                    "state_digest": None,
                    "checkpoint_status": "JOURNAL_AHEAD",
                }
            else:
                after = self._snapshot()
            audit_receipt, audit_warnings = self._audit_outcome(
                attempt_receipt=attempt_receipt, action=policy_action,
                project=project, scope=scope, input_reference=input_ref,
                policy=policy, canonical_before=before, canonical_after=after,
                result={"status": result.get("status"),
                        "operation_id": result.get("operation_id"),
                        "relation_id": (result.get("relation") or {}).get("relation_id")})
            return response(
                status=result.get("status") or "OK", project=project, scope=scope,
                canonical_revision=after["revision"], result=sanitize_remote(result),
                evidence=[{"provenance_id": ref} for ref in
                          (result.get("relation") or {}).get("provenance_refs", [])],
                warnings=audit_warnings, audit_receipt=audit_receipt, policy=policy)
        except Exception as exc:
            return self._write_error(exc, action="relation.%s" % action,
                                     request=request,
                                     attempt_receipt=attempt_receipt,
                                     canonical_before=before, project=project,
                                     scope=scope, policy=policy,
                                     input_reference=input_ref)

    # ------------------------------------------------------------------
    # Shared mechanics
    # ------------------------------------------------------------------
    def _context(self, project_id):
        with CanonicalSession(self.data_dir) as canon:
            if project_id is None:
                project_id = self._only_active_project_id(canon)
            resolved = resolve_project(project_id, canonical=canon)
            if not resolved["verified"]:
                raise ProjectResolutionError("PROJECT_CONTEXT_REQUIRED")
            active = canon.active_project_room(resolved["project_id"])
            if active is None:
                raise ProjectResolutionError("PROJECT_CONTEXT_REQUIRED: no ACTIVE room")
            global_room = canon.global_room()
            room_ids = [active["room_id"]]
            rooms = [{key: active.get(key) for key in
                      ("room_id", "title", "status", "room_type", "project_id")}]
            if global_room is not None:
                room_ids.append(global_room["room_id"])
                rooms.append({key: global_room.get(key) for key in
                              ("room_id", "title", "status", "room_type", "project_id")})
            closed = [{key: room.get(key) for key in
                       ("room_id", "title", "status", "room_type", "project_id")}
                      for room in canon.rooms()
                      if room.get("project_id") == resolved["project_id"]
                      and room.get("status") in ("CLOSED", "ARCHIVED")]
            snapshot = {
                "revision": canon.canonical_revision(), "sequence": canon.sequence(),
                "state_digest": canon.state_digest(),
            }
            project = {"project_id": resolved["project_id"],
                       "method": resolved["method"], "title": active.get("title")}
            scope = {"room_ids": sorted(set(room_ids)),
                     "global_room_id": None if global_room is None else global_room["room_id"],
                     "active_project_room_id": active["room_id"],
                     "closed_detail_default": "EXCLUDED"}
            result = {"rooms": sorted(rooms, key=lambda room: room["room_id"]),
                      "discoverable_closed_rooms": sorted(
                          closed, key=lambda room: room["room_id"]),
                      "canonical": snapshot,
                      "delegation_mode": self.policy.delegation_mode}
            return project, scope, snapshot, result

    def _only_active_project_id(self, canon=None):
        owned = canon is None
        if owned:
            canon = CanonicalSession(self.data_dir)
            canon.open()
        try:
            ids = sorted({room.get("project_id") for room in canon.rooms()
                          if room.get("room_type") == "PROJECT"
                          and room.get("status") == "ACTIVE"
                          and room.get("default_detail_search")
                          and room.get("project_id")})
            if len(ids) != 1:
                raise ProjectResolutionError(
                    "PROJECT_CONTEXT_REQUIRED: active project is not unique")
            return ids[0]
        finally:
            if owned:
                canon.close()

    @staticmethod
    def _project_discovery_required(candidates, canonical_revision):
        return response(
            status="PROJECT_CONTEXT_REQUIRED", project={}, scope={},
            canonical_revision=canonical_revision,
            result={
                "project_id": None,
                "resolved_project_id": None,
                "resolution_method": None,
                "known_projects": candidates,
            })

    def _snapshot(self):
        with CanonicalSession(self.data_dir) as canon:
            return {"revision": canon.canonical_revision(),
                    "sequence": canon.sequence(),
                    "state_digest": canon.state_digest()}

    def _candidate_policy(self, action, candidate, request, scope):
        if action != "candidate.approve":
            return self.policy.evaluate(action, scope=scope)
        if candidate is None:
            raise GatewayError("CANDIDATE_NOT_FOUND", "candidate not found")
        high = self._candidate_high_impact(candidate)
        verification = (candidate.get("normalize_params") or {}).get(
            "verification_status")
        return self.policy.evaluate(
            action, scope={"authority_scope": (
                "GLOBAL" if candidate.get("room_id") == scope.get("global_room_id")
                else "ROOM")},
            authority_impact="HIGH" if high else "ROUTINE",
            evidence_complete=bool((candidate.get("evidence") or {}).get("content_hash"))
            and verification == "VERIFIED",
            # MCP requests are inside one caller trust boundary.  Public
            # digests plus confirm=true are not an out-of-band approval.
            bound_confirmation=False)

    @staticmethod
    def _candidate_high_impact(candidate):
        proposal = candidate.get("authority_proposal") or {}
        authority = proposal.get("authority_level")
        if isinstance(authority, dict):
            authority = authority.get("value")
        elif isinstance(authority, (tuple, list)):
            authority = authority[0] if authority else None
        # Content importance is not write-action risk.  DECISION/TASK_CLOSEOUT
        # labels and policy-shaped prose remain ordinary append-only records;
        # only an explicit authority-changing proposal is high impact here.
        return authority == "AUTHORITATIVE_RULING"

    def _relation_evidence_complete(self, provenance_refs):
        if not provenance_refs:
            return False
        with CanonicalSession(self.data_dir) as canon:
            rows = [canon.get_entity(ref) for ref in provenance_refs]
        return all(
            row is not None
            and row.get("provenance_id") in provenance_refs
            and row.get("verification_status") == "VERIFIED"
            for row in rows)

    @staticmethod
    def _inline_bytes(request):
        text = request.get("evidence_text")
        if not isinstance(text, str) or not text:
            raise GatewayError("EVIDENCE_REQUIRED", "evidence_text is required")
        raw = text.encode("utf-8")
        if len(raw) > MAX_INLINE_EVIDENCE_BYTES:
            raise GatewayError("INPUT_TOO_LARGE", "inline evidence exceeds 1 MiB")
        return raw

    def _policy_stop(self, policy, project, scope, before, action, input_ref, result):
        receipt = self.audit.record(
            action=action, project=project, scope=scope,
            input_reference=input_ref, policy=policy,
            canonical_before=before, canonical_after=before,
            result={"status": policy["decision"], "canonical_write": False})
        return response(
            status=policy["decision"], project=project, scope=scope,
            canonical_revision=before["revision"], result=result or {},
            warnings=[policy["reason"]], audit_receipt=receipt, policy=policy)

    def _pack_evidence(self, pack):
        rows = []
        rows.extend(pack.get("provenance") or [])
        rows.extend((pack.get("historical") or {}).get("provenance") or [])
        rows.extend((pack.get("explanation") or {}).get("provenance") or [])
        unique = {}
        for row in rows:
            if row and row.get("provenance_id"):
                unique[row["provenance_id"]] = public_evidence(row)
        return [unique[key] for key in sorted(unique)]

    def _audit_outcome(self, *, attempt_receipt, action, project, scope,
                       input_reference, policy, canonical_before,
                       canonical_after, result):
        """Finish a durable audit intent without changing workflow truth."""
        try:
            return self.audit.outcome(
                attempt_receipt=attempt_receipt, action=action,
                project=project, scope=scope,
                input_reference=input_reference, policy=policy,
                canonical_before=canonical_before,
                canonical_after=canonical_after, result=result), []
        except Exception as primary:
            try:
                receipt = self.audit.continuation(
                    attempt_receipt=attempt_receipt, action=action,
                    project=project, scope=scope,
                    input_reference=input_reference, policy=policy,
                    canonical_before=canonical_before,
                    canonical_after=canonical_after, result=result,
                    failed_phase=type(primary).__name__)
                return receipt, [
                    "Primary audit outcome append failed; append-only "
                    "continuation recorded."]
            except Exception as continuation:
                # The INTENT is already durable.  Surface exact sanitized
                # before/after snapshots and a mechanical pending flag without
                # relabeling the underlying workflow result.
                pending = dict(attempt_receipt)
                pending.update({
                    "audit_pending": True,
                    "phase": "INTENT",
                    "canonical_before": sanitize_remote(canonical_before),
                    "canonical_after": sanitize_remote(canonical_after),
                    "outcome_status": result.get("status"),
                    "pending_reason": type(continuation).__name__,
                })
                return pending, [
                    "Audit outcome append is pending; durable intent and "
                    "response snapshots preserve the write result."]

    def _write_error(self, exc, *, action, request, attempt_receipt=None,
                     canonical_before=None, project=None, scope=None,
                     policy=None, input_reference=None):
        if (attempt_receipt is not None and canonical_before is not None
                and project is not None and scope is not None):
            try:
                canonical_after = self._snapshot()
            except Exception as snapshot_exc:
                canonical_after = {
                    "revision": None, "sequence": None, "state_digest": None,
                    "snapshot_status": "UNAVAILABLE:%s"
                    % type(snapshot_exc).__name__,
                }
            effective_policy = policy or {
                "decision": "ALLOW", "reason": "write attempt started",
                "action": action, "actor": dict(ACTOR),
                "delegation_mode": self.policy.delegation_mode,
            }
            receipt, audit_warnings = self._audit_outcome(
                attempt_receipt=attempt_receipt, action=action,
                project=project, scope=scope,
                input_reference=input_reference or "request:write-attempt",
                policy=effective_policy,
                canonical_before=canonical_before,
                canonical_after=canonical_after,
                result={"status": "ERROR",
                        "error_code": type(exc).__name__})
            body = self._error(
                exc, project_id=(project or {}).get("project_id"))
            body["audit_receipt"] = receipt
            body["policy"] = effective_policy
            body["warnings"] = list(body.get("warnings") or []) + audit_warnings
            return body
        try:
            before = self._snapshot()
            project_id = request.get("project_id")
            project, scope, _snapshot, _result = self._context(project_id)
            policy = {"decision": "DENY", "reason": type(exc).__name__,
                      "action": action, "actor": dict(ACTOR),
                      "delegation_mode": self.policy.delegation_mode}
            receipt = self.audit.record(
                action=action, project=project, scope=scope,
                input_reference=(input_reference or
                                 ("candidate:" + str(request.get("candidate_id"))
                                  if request.get("candidate_id")
                                  else "request:rejected")),
                policy=policy, canonical_before=before, canonical_after=before,
                result={"status": "ERROR", "error_code": type(exc).__name__})
            body = self._error(exc, project_id=project_id)
            body["audit_receipt"] = receipt
            body["policy"] = policy
            return body
        except Exception:
            return self._error(exc, project_id=request.get("project_id"))

    def _error(self, exc, project_id=None):
        status = getattr(exc, "status", "ERROR")
        code = getattr(exc, "code", type(exc).__name__)
        snapshot = None
        try:
            snapshot = self._snapshot()
        except Exception:
            snapshot = {"revision": None}
        return response(
            status=status, project={"project_id": project_id} if project_id else {},
            scope={}, canonical_revision=snapshot.get("revision"),
            result={"error_code": code,
                    "message": public_error_message(exc)},
            warnings=list(getattr(exc, "warnings", []) or []))
