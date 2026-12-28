"""Protocol-independent Engineering Memory Hub Orchestrator Gateway."""
import hashlib
import json
import os
import re
from threading import Lock
from pathlib import Path

from runtime.ids import ulid

from .actor_project_bindings import ActorProjectBindings
from .actor_registry import ActorRegistry, ActorRegistryError, ENABLED
from .audit import GatewayAudit
from .candidate_store import CandidateStore
from .canonical import CanonicalProjectionStaleError, CanonicalSession
from .goal_ledger import GoalLedgerStore
from .goal_projection import GoalTreeProjection
from .goal_projection import canonical_sequences
from .contracts import DEFAULT_RECALL_BUDGET
from .gateway_contracts import (
    ACTOR, EMBEDDED_MEMORY_REF, GatewayError, MAX_INLINE_EVIDENCE_BYTES, public_candidate,
    public_error_message, public_evidence, response, sanitize_remote, ScopedMemoryReferences,
    scoped_projection,
    validate_payload_shape,
)
from .health import build_health, build_projection_health
from .canonical import bootstrap_read_scope
from .paths import ResolvedEmhRoots, canonical_root, readmodel_dir, run_dir
from .policy import PolicyEngine
from .projects import (
    ProjectResolutionError, detect_project_from_query, known_projects,
    load_registry, resolve_project,
)
from .recall import RecallEngine, RecallError, discovery_warnings
from .recall import (
    DEFAULT_BUDGET_8000_REPLAY_MAX_CHARS,
    GENERAL_RECALL_MAX_SERIALIZED_CHARS,
)
from .receipt_gateway import MACHINE_CONTRACT_APPROVER, ReceiptGateway, uncertain_candidate_event
from .relation_work import (RelationApprovalStale, RelationWork,
                            RelationWorkError, _room_scope)
from .write_loop import ApprovalBindingError, WriteLoop, WriteLoopError
from .write_frontdoor_contract import (
    CANDIDATE_REQUEST_FIELDS as _CANDIDATE_REQUEST_FIELDS,
    WRITE_ACTIONS, WRITE_CONTRACT_SECTIONS,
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

INSPECT_KINDS = (
    "candidates", "receipt_candidate", "relation_operations", "relations",
    "audit", "authority", "goal_current", "goal_history", "goal_evidence",
    "failures", "projection", "policy", "handoff_snapshots", "exact_lookup", "receipt_content",
)
EXACT_LOOKUP_VERSION = "EMH_EXACT_LOOKUP_V1"
EXACT_LOOKUP_MAX_SERIALIZED_CHARS = 32768
_EXACT_LOOKUP_RELATED_LIMIT = 64
_EXACT_LOOKUP_DEEP_HISTORY_GUIDANCE = (
    "Use goal_evidence or recall HISTORY with the exact goal_id for deep "
    "history.")


def _visible_history_refs(canon, allowed_rooms, text):
    return ScopedMemoryReferences(canon, allowed_rooms).safe(text)


class _ProjectionInputSnapshot:
    """Expose one already-materialized Goal Ledger snapshot to a projection."""

    def __init__(self, records, sequence_by_revision=None):
        self.records = records
        self.sequence_by_revision = sequence_by_revision or {}

    def projection_inputs(self, _project_id=None):
        return self.records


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


def incident_fragment_fts(record):
    fts = record.get("fts") if isinstance(record, dict) else None
    if isinstance(fts, dict) and fts.get("query_source") == "query_fragment":
        return fts


# Only literal public engineering terms can exceed the opaque segment limit.
# Never learn exemptions from receipt text or from the caller's search input.
_LONG_TASK_TERMS = frozenset({
    "APPLICABILITY", "CONFIGURATION", "CONSTRUCTION", "DISTRIBUTION",
    "IMPLEMENTATION", "INITIALIZATION", "RECONCILIATION", "REGISTRATION",
    "VERIFICATION",
})


def _safe_bound_task_id(task):
    """Screen a structured task field. The caller must still verify its binding."""
    # The SK- in TASK- triggers the generic credential screen. Ignore that
    # prefix only, keeping the entire suffix subject to the original checks.
    if (not isinstance(task, str) or len(task) > 256 or EMBEDDED_MEMORY_REF.search(task)
            or not re.fullmatch(r"TASK-[A-Z0-9]+(?:[-_][A-Z0-9]+){2,}", task)):
        return False
    suffix = task.removeprefix("TASK-")
    if any(len(part) >= 12 and part not in _LONG_TASK_TERMS for part in re.split("[-_]", suffix)):
        return False
    if (sanitize_remote(suffix) != suffix or re.search(
            r"(?:^|[-_])(?:SK|PK|GH[POU]|GLPAT|XOX[BAPRS]|GITHUB[-_]PAT|BEARER|"
            r"API[-_]?KEY|ACCESS[-_]?KEY|SECRET|PASSWORD|PASSWD|TOKEN|CONFIDENTIAL|RESTRICTED)"
            r"(?:[-_]|$)", suffix)):
        return False
    try:
        from ingestion.sensitivity import (
            INTERNAL, PUBLIC_SAFE, SEMANTIC_SAFE, UNKNOWN_REVIEW_REQUIRED,
            classify_structured_source,
        )
        safety = classify_structured_source(suffix)
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return False
    return (isinstance(safety, dict) and safety.get("decision") == SEMANTIC_SAFE
            and safety.get("classification") in (PUBLIC_SAFE, INTERNAL, UNKNOWN_REVIEW_REQUIRED))


def _public_recall_pack(pack):
    public = sanitize_remote(pack)
    if public.get("intent") != "INCIDENT":
        return public
    query = public.get("query")
    reasons = public.get("why_recalled")
    reasons = reasons if isinstance(reasons, dict) else {}
    items = {item["entity_id"]: item for bucket in (public.get("included") or {}).values()
             for item in bucket if isinstance(item, dict) and "entity_id" in item}

    def plain(value):
        return (isinstance(value, str) and value != "[REDACTED]"
                and not value.startswith("local-ref:sha256:"))

    for entity_id in items.keys() | reasons.keys():
        item = items.get(entity_id, {})
        proof = incident_fragment_fts(reasons.get(entity_id))
        item_hit = incident_fragment_fts(item)
        if not (proof or item_hit):
            continue
        phrase = proof.get("matched_phrase") if proof else None
        visible = (item.get("recall_semantic") == "INCIDENT" and plain(query) and plain(phrase)
                   and 0 < len(phrase) <= 64 and phrase in query
                   and any(plain(value) and phrase in value for value in
                           (item.get("title"), item.get("description"), item.get("claim"))))
        # FTS snippets can span fields. Expose only the phrase corroborated after scrubbing.
        for hit in (proof, item_hit):
            if hit is None:
                continue
            if not visible:
                hit.pop("matched_phrase", None)
                hit.pop("query_source", None)
            if "excerpt" in hit:
                hit["excerpt"] = phrase if visible else ""
    return public


def _public_epistemic(value):
    """Apply receipt screening only to already bound declarations."""
    public = sanitize_remote(value)
    if "assessment" in value:
        pairs = [(value["assessment"], public["assessment"])]
    else:
        pairs = zip(value.get("notes", ()), public.get("notes", ()))
    for source, target in pairs:
        conditions = source.get("source_conditions") or {}
        if (conditions.get("status") != "VERIFIED"
                or conditions.get("verification_scope") != "SOURCE_BINDING_ONLY"):
            continue
        # Generic screening can misread the SK- inside a task identifier.
        # Never present altered content as a verified declaration.
        checked = sanitize_remote(conditions["applicability"], receipt_item=True)
        if checked != conditions["applicability"]:
            target["source_conditions"] = {"status": "NOT_VERIFIED"}
            continue
        target["source_conditions"]["applicability"] = checked
        # The identifier view also shows a subset parsed from claim headers.
        declared = source.get("applicability", {}).get("declared_applicability") or {}
        for key, item in declared.items():
            if key in checked and checked[key] == item:
                target["applicability"]["declared_applicability"][key] = checked[key]
    return public


class OrchestratorGateway:
    def bootstrap_read_scope(self, project_id, *, actor_id=None):
        return bootstrap_read_scope(
            self.data_dir, project_id, actor_id=actor_id, extra_paths=(
                self.config_root / "project-registry.json",
                Path(self.readmodel_dir) / "manifest.json",
                Path(self.readmodel_dir) / "catalog" / "catalog.json"),
            # CandidateStore atomically publishes a detached snapshot. Observe
            # its file identity without adding two full 36 MB reads to Bootstrap.
            metadata_paths=(self.candidate_store_path,))

    def __init__(self, canonical_root_dir=None, run_dir_path=None,
                 readmodel_dir_path=None, delegation_mode=None, *,
                 read_only=False, root_routes=None):
        if root_routes is not None and not isinstance(root_routes, ResolvedEmhRoots):
            raise TypeError("root_routes must be ResolvedEmhRoots")
        if root_routes is not None and any(
                value is not None for value in (
                    canonical_root_dir, run_dir_path, readmodel_dir_path)):
            raise ValueError("root_routes cannot be combined with legacy path inputs")
        self.root_routes = root_routes
        if root_routes is None:
            self.data_dir = str(Path(
                canonical_root_dir or canonical_root()).resolve())
            self.run_dir = Path(run_dir_path or run_dir())
            self.readmodel_dir = str(Path(
                readmodel_dir_path or readmodel_dir()).resolve())
            self.config_root = self.run_dir
            self.candidate_store_path = self.run_dir / "candidates.jsonl"
            self.candidate_lock_root = None
            self.goal_ledger_path = None
            self.goal_ledger_lock_root = None
        else:
            self.data_dir = str(root_routes.canonical_root)
            self.run_dir = root_routes.run_root
            self.readmodel_dir = str(root_routes.readmodel_root)
            self.config_root = root_routes.config_root
            self.candidate_store_path = root_routes.candidate_store_path
            self.candidate_lock_root = root_routes.lock_path("candidates")
            self.goal_ledger_path = root_routes.goal_ledger_path
            self.goal_ledger_lock_root = root_routes.lock_path("goal-ledger")
        self.read_only = bool(read_only)
        self._source_lookup_lock = Lock()
        self.policy = PolicyEngine(delegation_mode)
        self.recall_engine = RecallEngine(self.data_dir, client_view=True)
        self._write_loop = None
        self._receipts = None
        self.relations = RelationWork(
            canonical_root_dir=self.data_dir, run_dir_path=str(self.run_dir),
            readmodel_dir_path=self.readmodel_dir,
            store_root=(None if root_routes is None else root_routes.relation_root),
            lock_root=(None if root_routes is None else
                       root_routes.lock_path("relation-work")),
            project_registry_root=self.config_root)
        self.audit = GatewayAudit(
            self.run_dir,
            store_root=(None if root_routes is None else root_routes.audit_root),
            lock_root=(None if root_routes is None else
                       root_routes.lock_path("gateway-audit")))
        self.actors = ActorRegistry(
            self.run_dir, config_root=self.config_root,
            lock_root=(None if root_routes is None else
                       root_routes.lock_path("actor-registry")))
        self.actor_project_bindings = ActorProjectBindings(
            self.run_dir, config_root=self.config_root,
            lock_root=(None if root_routes is None else
                       root_routes.lock_path("actor-project-bindings")))
        self.goal_ledger = GoalLedgerStore(
            self.run_dir, canonical_root_dir=self.data_dir,
            path=self.goal_ledger_path,
            candidates_path=self.candidate_store_path,
            lock_root=self.goal_ledger_lock_root)
        self.goal_projection = GoalTreeProjection(self.goal_ledger)

    @property
    def write_loop(self):
        """Resolve the existing writer only when a write-capable path asks."""
        if self._write_loop is None:
            if self.read_only:
                raise GatewayError(
                    "READ_ONLY_GATEWAY", "WriteLoop is unavailable for read intent")
            self._write_loop = WriteLoop(
                canonical_root_dir=self.data_dir, run_dir_path=str(self.run_dir),
                readmodel_dir_path=self.readmodel_dir,
                candidate_store_path=self.candidate_store_path,
                candidate_lock_root=self.candidate_lock_root,
                project_registry_root=self.config_root)
        return self._write_loop

    @property
    def receipts(self):
        if self._receipts is None:
            if self.read_only:
                raise GatewayError(
                    "READ_ONLY_GATEWAY", "ReceiptGateway is unavailable for read intent")
            self._receipts = ReceiptGateway(
                data_dir=self.data_dir, run_dir=self.run_dir,
                readmodel_dir=self.readmodel_dir, write_loop=self.write_loop,
                policy=self.policy, audit=self.audit,
                goal_ledger=self.goal_ledger, actor_registry=self.actors,
                actor_project_bindings=self.actor_project_bindings,
                config_root=self.config_root,
                handoff_store_root=(None if self.root_routes is None else
                                    self.root_routes.handoff_root),
                handoff_lock_root=(None if self.root_routes is None else
                                   self.root_routes.lock_path("handoff")),
                goal_ledger_path=self.goal_ledger_path,
                goal_ledger_lock_root=self.goal_ledger_lock_root,
                candidate_store_path=self.candidate_store_path)
        return self._receipts

    def read_candidate_store(self):
        """Return an observational Candidate reader with no WriterLock traffic."""
        return CandidateStore(
            self.candidate_store_path, read_only=True,
            lock_root=self.candidate_lock_root)

    # ------------------------------------------------------------------
    # Read surface
    # ------------------------------------------------------------------
    def write_contract(self, section="INDEX", *, example_actor=None):
        if section not in WRITE_CONTRACT_SECTIONS:
            body = response(
                status="REJECTED", project={}, scope={}, canonical_revision=None,
                result={
                    "result": "REJECTED",
                    "reason_code": "UNKNOWN_WRITE_CONTRACT_SECTION",
                    "selected_section": section,
                    "available_sections": list(WRITE_CONTRACT_SECTIONS),
                })
        else:
            body = response(
                status="OK", project={}, scope={}, canonical_revision=None,
                result=build_write_frontdoor_contract(section, example_actor=example_actor))
        body["tool_access_context"] = {
            "mode": "CONTEXT_FREE_PUBLIC_READ",
            "authentication_required": False,
            "identity_meaning": (
                "This access label is not a Receipt executor or policy principal."),
        }
        return body

    def actor_context(self, actor_id):
        """Return one authenticated Actor's identity and current memberships."""
        actor = self.actors.show(actor_id)
        if not actor["registered"]:
            raise GatewayError("ACTOR_NOT_REGISTERED", "actor is not registered")
        return response(
            status="OK", project={}, scope={}, canonical_revision=None,
            result={
                "actor": actor,
                "project_bindings": self.actor_project_bindings.list_for_actor(
                    actor["actor_id"]),
                "identity_semantics": "IDENTITY_ONLY",
                "persistent_session": False,
            })

    def authenticate_actor(self, credential):
        try:
            return self.actors.authenticate(credential)
        except ActorRegistryError as exc:
            raise GatewayError(exc.code, str(exc)) from exc

    def require_project_access(self, actor_id, project_id, *,
                               allow_sole_binding=False):
        """Resolve and authorize one project without guessing across bindings."""
        actor = self.actors.show(actor_id)
        if not actor["registered"]:
            raise GatewayError("ACTOR_NOT_REGISTERED", "actor is not registered")
        if actor["onboarding_status"] != ENABLED:
            raise GatewayError("ACTOR_DISABLED", "actor is disabled")
        if project_id is None:
            bindings = self.actor_project_bindings.list_for_actor(
                actor["actor_id"])
            project_ids = sorted({
                item.get("project_id") for item in bindings
                if isinstance(item.get("project_id"), str)
            })
            if not allow_sole_binding or len(project_ids) != 1:
                details = {
                    "actor_id": actor["actor_id"],
                    "binding_count": len(project_ids),
                    "next_action": (
                        "PROJECT_DISCOVER_OR_OWNER_BIND"
                        if not project_ids else "PROVIDE_EXPLICIT_PROJECT_ID"),
                }
                if len(project_ids) > 1:
                    details["authorized_project_ids"] = project_ids[:32]
                    details["omitted_project_id_count"] = max(
                        0, len(project_ids) - 32)
                raise GatewayError(
                    "PROJECT_CONTEXT_REQUIRED",
                    "project_id cannot be resolved from actor bindings",
                    details=details)
            project_id = project_ids[0]
            resolution_method = "SOLE_AUTHORIZED_ACTOR_BINDING"
        else:
            resolution_method = "EXPLICIT_PROJECT_ID"
        try:
            with CanonicalSession(self.data_dir) as canon:
                resolved = resolve_project(project_id, canonical=canon,
                                           run_dir_path=str(self.config_root))
        except ProjectResolutionError as exc:
            raise GatewayError("PROJECT_NOT_FOUND", "project is not resolved") from exc
        if not resolved["verified"]:
            raise GatewayError("PROJECT_NOT_FOUND", "project is not resolved")
        if not self.actor_project_bindings.check(actor["actor_id"], project_id):
            raise GatewayError("ACTOR_NOT_BOUND", "actor is not bound to project")
        return {
            "actor": actor,
            "project": resolved,
            "project_id": resolved["project_id"],
            "membership": "BOUND",
            "resolution_method": resolution_method,
            "binding_count": len(
                self.actor_project_bindings.list_for_actor(actor["actor_id"])),
        }

    def bind_actor_project(self, actor_id, project_id):
        actor = self.actors.show(actor_id)
        if not actor["registered"]:
            raise GatewayError("ACTOR_NOT_REGISTERED", "actor is not registered")
        if actor["onboarding_status"] != ENABLED:
            raise GatewayError("ACTOR_DISABLED", "actor is disabled")
        with CanonicalSession(self.data_dir) as canon:
            resolved = resolve_project(
                project_id, canonical=canon, run_dir_path=str(self.config_root))
        if not resolved["verified"]:
            raise GatewayError("PROJECT_NOT_FOUND", "project is not resolved")
        return self.actor_project_bindings.bind(actor["actor_id"], project_id)

    def unbind_actor_project(self, actor_id, project_id):
        actor = self.actors.show(actor_id)
        if not actor["registered"]:
            raise GatewayError("ACTOR_NOT_REGISTERED", "actor is not registered")
        return self.actor_project_bindings.unbind(actor["actor_id"], project_id)

    def list_project_actors(self, project_id):
        with CanonicalSession(self.data_dir) as canon:
            resolved = resolve_project(
                project_id, canonical=canon, run_dir_path=str(self.config_root))
        if not resolved["verified"]:
            raise GatewayError("PROJECT_NOT_FOUND", "project is not resolved")
        return self.actor_project_bindings.list_for_project(project_id)

    def project_context(self, project_id=None):
        try:
            project, scope, snapshot, result = self._context(project_id)
            return response(status="OK", project=project, scope=scope,
                            canonical_revision=snapshot["revision"], result=result)
        except Exception as exc:
            return self._error(exc, project_id=project_id)

    def project_discover(self, *, project_id=None, query=None, working_dir=None,
                         transport_actor=None):
        """Resolve one project mechanically without selecting a canonical default."""
        try:
            validate_payload_shape({"project_id": project_id, "query": query,
                                    "working_dir": working_dir})
            with CanonicalSession(self.data_dir) as canon:
                canon.require_current_projection()
                candidates = sanitize_remote(self._known_projects(canon))
                revision = canon.canonical_revision()
                explicit = None
                if project_id is not None:
                    explicit = resolve_project(
                        project_id, canonical=canon,
                        run_dir_path=str(self.config_root))
                workspace = None
                if working_dir is not None:
                    workspace = self._resolve_workspace_project(
                        working_dir, canon, candidates)
                query_resolved = None
                if query is not None:
                    query_project_id = detect_project_from_query(query)
                    if query_project_id is not None:
                        query_resolved = resolve_project(
                            query_project_id, canonical=canon,
                            run_dir_path=str(self.config_root))
                        query_resolved["method"] = "query_alias"
                resolved_options = [item for item in (
                    explicit, workspace, query_resolved) if item is not None]
                if not resolved_options:
                    return self._project_discovery_required(
                        candidates, revision, resolution_status="NOT_FOUND")
                if len({item["project_id"] for item in resolved_options}) != 1:
                    return self._project_discovery_required(
                        candidates, revision, resolution_status="CONFLICT")
                resolved = explicit or workspace or query_resolved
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
                    "resolution_status": "RESOLVED",
                    "workspace_match_policy": (
                        "LONGEST" if resolved["method"] == "project_registry"
                        else None),
                    "verified": resolved["verified"],
                    "membership": None if transport_actor is None else (
                        "BOUND" if self.actor_project_bindings.check(
                            transport_actor, resolved["project_id"])
                        else "NOT_BOUND"),
                    "known_projects": candidates,
                })
        except ProjectResolutionError as exc:
            try:
                with CanonicalSession(self.data_dir) as canon:
                    candidates = sanitize_remote(self._known_projects(canon))
                    revision = canon.canonical_revision()
            except Exception:
                candidates, revision = [], None
            status = "AMBIGUOUS" if "多个项目" in str(exc) else "NOT_FOUND"
            return self._project_discovery_required(
                candidates, revision, resolution_status=status)
        except Exception as exc:
            return self._error(exc)

    def recall(self, *, query, project_id=None, intent="CURRENT_CONTEXT",
               budget=DEFAULT_RECALL_BUDGET, include_history=False,
               include_provenance=False, closed_room_ids=None, history_filter=None):
        request = {
            "query": query, "project_id": project_id, "intent": intent,
            "budget": budget, "include_history": include_history,
            "include_provenance": include_provenance,
            "closed_room_ids": closed_room_ids or [],
        }
        if history_filter is not None:
            request["history_filter"] = history_filter
        try:
            validate_payload_shape(request)
            if request["project_id"] is None:
                request["project_id"] = self._only_active_project_id()
            pack = self.recall_engine.recall(request)
            evidence = self._pack_evidence(pack)
            status = "OK"
            if ((pack.get("explanation") or {}).get("evidence_status")
                    == "EVIDENCE_GAP" or pack.get("status") == "EVIDENCE_GAP"):
                status = "EVIDENCE_GAP"
            body = response(
                status=status, project=pack.get("project"), scope=pack.get("scope"),
                canonical_revision=pack.get("canonical_revision"),
                evidence=evidence, result=_public_recall_pack(pack),
                warnings=[*discovery_warnings(pack),
                          *((pack.get("explanation") or {}).get("warnings") or [])])
            hard_limit = (DEFAULT_BUDGET_8000_REPLAY_MAX_CHARS
                          if budget == DEFAULT_RECALL_BUDGET
                          else GENERAL_RECALL_MAX_SERIALIZED_CHARS)
            if self._serialized_chars(body) > hard_limit:
                # Gateway evidence repeats provenance already present in the
                # Context Pack.  Remove that secondary duplicate first.
                body["evidence"] = []
            if self._serialized_chars(body) > hard_limit:
                bounded = self.recall_engine._response_bound_gap(pack, hard_limit)
                body = response(
                    status="EVIDENCE_GAP", project=bounded.get("project"),
                    scope=bounded.get("scope"),
                    canonical_revision=bounded.get("canonical_revision"),
                    evidence=[], result=_public_recall_pack(bounded),
                    warnings=[*discovery_warnings(bounded),
                              "Recall response exceeded the structured hard bound."])
            return body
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
            project, scope, snapshot, _result = self._context(
                project_id, require_current=False)
            report = build_health(
                canonical_root_dir=self.data_dir, run_dir_path=str(self.run_dir),
                readmodel_dir_path=self.readmodel_dir,
                store=self.read_candidate_store(),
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

    def _bound_report(self, canon, mid, room, project_id, *, conditions_blocked=False, approval=None):
        """Bind one current memory to its unique candidate and exact normalized receipt."""
        from .receipt_readback import load_source_json, verify_source_commit
        from ingestion.envelope import payload_to_bytes, validate_envelope
        from ingestion.ids import ING_ID_RE
        from ingestion.normalizer import memory_candidate_id, provenance_candidate_id
        from ingestion.provenance_check import check_provenance_entity
        from ingestion.receipt import _envelope_dir
        from ingestion.sensitivity import (
            INTERNAL, PUBLIC_SAFE, UNKNOWN_REVIEW_REQUIRED,
        )
        from runtime.jcs import canonical_json
        from .receipt_schema import normalize_receipt

        mem = canon.get_entity(mid)
        if (not mem or mem["room_id"] != room or mem["sensitivity_class"] not in ("PUBLIC", "INTERNAL")
                or len(mem["provenance_refs"]) != 1):
            return None
        conditions_blocked = conditions_blocked or mem["authority_scope"] != "ROOM" or mem["status"] != "ACTIVE"
        if conditions_blocked and approval is None:
            return None
        pid, = mem["provenance_refs"]
        prov = canon.get_entity(pid)
        if (not prov or prov.get("source_type") != "AGENT_REPORT"
                or prov.get("room_scope") != room or not prov.get("source_revision")):
            return None
        rid = prov["source_revision"]
        # Avoid simultaneous cold decodes. Each reader still checks all bytes
        # against the store's snapshot and makes its own authorization decision.
        with self._source_lookup_lock:
            rows = self.read_candidate_store().by_receipt_id(rid)
        if len(rows) != 1:
            return None
        candidate = rows[0]
        refs = candidate.get("canonical_refs") or {}
        report = candidate.get("commit_report") or {}
        checkpoint = report.get("checkpoint") or {}
        source = candidate.get("intake_source") or {}
        admitted = candidate.get("sensitivity") or {}
        ingestion_id = (source.get("fetch") or {}).get("ingestion_id")
        if (candidate.get("status") != "APPROVED" or candidate.get("project_id") != project_id
                or candidate.get("room_id") != room or candidate.get("claim") != mem["claim"]
                or report.get("status") != "COMMITTED_CHECKPOINTED"
                or any(not refs.get(k) or refs[k] != checkpoint.get(k)
                       for k in ("checkpoint_id", "canonical_revision"))
                or refs.get("memory_id") != mid or refs.get("provenance_ids") != [pid]
                or refs.get("provenance_id") != pid or refs.get("ingestion_id") != ingestion_id
                or source.get("source_content_hash") != prov["content_hash"]
                or admitted.get("canonical") != mem["sensitivity_class"]
                or admitted.get("class") not in (PUBLIC_SAFE, INTERNAL, UNKNOWN_REVIEW_REQUIRED)
                or not isinstance(ingestion_id, str) or not ING_ID_RE.fullmatch(ingestion_id)):
            return None

        if approval is not None:
            approval.update(status="APPROVED", candidate_id=candidate["candidate_id"],
                            receipt_id=rid, scope="CANDIDATE_STORE_BINDING_ONLY")
        if conditions_blocked:
            return None

        # Bound the read and check actual bytes even when file metadata is unchanged.
        path = Path(_envelope_dir(Path(self.data_dir).resolve() / "ingestion")) / (ingestion_id + ".json")
        bound = 4 * 1024 * 1024
        try:
            if path.resolve(strict=True) != path or not path.is_file():
                return None
            with path.open("rb") as stream:
                data = stream.read(bound + 1)
            if len(data) > bound:
                return None
            env = load_source_json(data)
            validate_envelope(env)
            check_provenance_entity(prov, env, room)
            if (env["ingestion_id"] != ingestion_id or env["requested_room_id"] != room
                    or memory_candidate_id(env) != mid or provenance_candidate_id(env) != pid):
                return None
            payload = payload_to_bytes(env["payload"])
            receipt, digest = normalize_receipt(json.loads(payload))
            if (canonical_json(receipt).encode("utf-8") != payload
                    or receipt["project_id"] != project_id or receipt["receipt_id"] != rid
                    or env["source_ref"] != "agent-report://%s/%s" % (receipt["actor"], rid)):
                return None
            verify_source_commit(Path(self.data_dir).resolve() / "ingestion", canon, candidate, prov, receipt)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return None
        return receipt, digest, candidate, prov

    def _source_conditions(self, canon, assessment, project_id, *, approval=None):
        """Verify one approved source, never the truth or currency of its claims."""
        from .receipt_readback import _checked_text, _report_safety

        gap = {"status": "NOT_VERIFIED"}
        app = assessment["applicability"]
        conflicts = assessment["conflicts"]
        conditions_blocked = (not app["has_declared_applicability"] or app["room_type"] != "PROJECT"
                or app["room_status"] != "ACTIVE" or conflicts["conflict_status"] != "NONE"
                or conflicts["superseded_by"] or conflicts["invalidated_by"])
        if conditions_blocked and approval is None:
            return gap
        mid, room = assessment["entity_id"], app["room_id"]
        bound = self._bound_report(canon, mid, room, project_id,
                                   conditions_blocked=conditions_blocked, approval=approval)
        if not bound:
            return gap
        receipt, _, candidate, prov = bound
        rid, pid = receipt["receipt_id"], prov["provenance_id"]
        admitted = candidate["sensitivity"]
        try:
            conditions = receipt["extensions"].get("applicability")
            if not conditions or any(conditions.get(k) != v for k, v in app["declared_applicability"].items()):
                return gap
            _checked_text(canon, room, conditions, admitted, report_safety=_report_safety(receipt, admitted))
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return gap
        return {"status": "VERIFIED", "verification_scope": "SOURCE_BINDING_ONLY",
                "receipt_id": rid, "provenance_id": pid,
                "applicability": conditions}

    def _history_catalog(self, canon, allowed_rooms):
        """List authorized project targets and known receipt types from headers only."""
        from .contracts import LEGACY_RECEIPT_SEMANTIC_OVERRIDES, RECEIPT_SEMANTIC_PROFILES
        from .recall import _history_header, _history_rows, _observation_instant

        targets = set()
        receipt_types = set()
        has_unknown_type = False
        has_undated_observed = False
        has_untargeted_notes = False
        memory_count = 0
        for mem in _history_rows(canon):
            if (mem.get("room_id") not in allowed_rooms
                    or mem.get("sensitivity_class") not in ("PUBLIC", "INTERNAL")):
                continue
            memory_count += 1
            fields = _history_header(mem)
            if fields is None:
                has_unknown_type = True
                has_undated_observed = True
                has_untargeted_notes = True
                receipt_types.add("UNKNOWN")
                continue
            kind = LEGACY_RECEIPT_SEMANTIC_OVERRIDES.get(
                mem["memory_id"], fields.get("receipt_type"))
            if kind not in RECEIPT_SEMANTIC_PROFILES:
                kind = "UNKNOWN"
                has_unknown_type = True
            receipt_types.add(kind)
            target = fields.get("observation_target")
            if (isinstance(target, str) and target.strip() and target == target.strip()
                    and len(target) <= 1024 and _visible_history_refs(canon, allowed_rooms, target)):
                targets.add(target)
            else:
                has_untargeted_notes = True
            if _observation_instant(fields.get("observation_observed_at")) is None:
                has_undated_observed = True
        sorted_targets = sorted(targets)
        return {
            "targets": sorted_targets[:64],
            "targets_truncated": len(sorted_targets) > 64,
            "receipt_types": sorted(receipt_types),
            "has_unknown_type": has_unknown_type,
            "has_undated_observed": has_undated_observed,
            "has_untargeted_notes": has_untargeted_notes,
            "memory_count": memory_count,
        }

    def _decision_history(self, canon, allowed_rooms, project_id, query, filters, *, clues=None):
        """Follow explicit links in both directions. Search dates only constrain seeds."""
        from graphlib import CycleError, TopologicalSorter
        from .contracts import LEGACY_RECEIPT_SEMANTIC_OVERRIDES, RECEIPT_SEMANTIC_PROFILES
        from .epistemic import EpistemicIndex
        from .recall import (
            _history_header, _history_ids, _observation_instant,
            _validate_history_filter, validate_recall_request,
        )

        validated_filters = _validate_history_filter(filters) if filters is not None else {}
        validated_clues = []
        if clues is not None:
            if (not isinstance(clues, list) or not 1 <= len(clues) <= 3
                    or any(not isinstance(c, str) or not c.strip() or len(c.strip()) > 160
                           or any(ord(ch) < 32 or ord(ch) == 127 for ch in c) for c in clues)):
                raise GatewayError("INVALID_HISTORY_QUERY", "history_clues must be 1 to 3 short printable strings")
            validated_clues = list(dict.fromkeys(c.strip() for c in clues))

        literal_query = ""
        if query is not None:
            if not isinstance(query, str):
                raise GatewayError("INVALID_HISTORY_QUERY", "history_query must be a string")
            if query.strip():
                req = validate_recall_request(dict(
                    query=query, intent="WHY", include_history=True,
                    **({"history_filter": validated_filters} if validated_filters else {})))
                literal_query = req["query"]
            elif not validated_filters and not validated_clues:
                raise GatewayError("INVALID_HISTORY_QUERY", "history_query requires a query, history_filter, or history_clues")
        elif not validated_filters and not validated_clues:
            raise GatewayError("INVALID_HISTORY_QUERY", "invalid history request")

        terms = list(dict.fromkeys(([literal_query] if literal_query else []) + validated_clues))
        eligible = _history_ids(canon, allowed_rooms, validated_filters)
        if not eligible and "target" in validated_filters:
            # Structured notes with a DIFFERENT observation_target stay strictly excluded;
            # only legacy untargeted notes (observation_target missing) that literally match
            # the requested target text may qualify.
            non_target_filters = {k: v for k, v in validated_filters.items() if k != "target"}
            base_eligible = _history_ids(canon, allowed_rooms, non_target_filters)
            untargeted_ids = frozenset(
                eid for eid in base_eligible
                if not ((_history_header(canon.get_entity(eid) or {}) or {}).get("observation_target"))
            )
            if untargeted_ids:
                target_hits = canon.fts.search_many(
                    [validated_filters["target"]], sorted(allowed_rooms), ["MEMORY"], 6,
                    eligible_ids=untargeted_ids)
                matched_legacy = set()
                for hit in target_hits:
                    if hit["index_state"]["health"] != "CURRENT_AT_PROJECTION":
                        raise GatewayError("DISCOVERY_NOT_CURRENT", "historical search index is not current")
                    for cand in hit["candidates"]:
                        if cand["entity_id"] in untargeted_ids:
                            matched_legacy.add(cand["entity_id"])
                if matched_legacy:
                    eligible = frozenset(matched_legacy)

        def _sort_key(eid):
            mem = canon.get_entity(eid) or {}
            fields = _history_header(mem) or {}
            stamp = fields.get("observation_observed_at") or mem.get("created_at") or ""
            inst = _observation_instant(stamp)
            ts = inst[0].timestamp() if inst is not None else -1.0
            return (-ts, eid)

        gaps = set()
        if terms:
            hits = canon.fts.search_many(terms, sorted(allowed_rooms), ["MEMORY"], 6,
                                         eligible_ids=eligible)
            scored = {}
            for hit in hits:
                if hit["index_state"]["health"] != "CURRENT_AT_PROJECTION":
                    raise GatewayError("DISCOVERY_NOT_CURRENT", "historical search index is not current")
                seen_in_term = set()
                for cand in hit["candidates"]:
                    eid = cand["entity_id"]
                    if eid not in eligible or eid in seen_in_term:
                        continue
                    seen_in_term.add(eid)
                    score = float(cand.get("score", 0.0))
                    prev = scored.get(eid)
                    if prev is None:
                        scored[eid] = [1, score]
                    else:
                        prev[0] += 1
                        prev[1] = min(prev[1], score)
            seeds = [eid for eid, _ in sorted(
                scored.items(), key=lambda pair: (-pair[1][0], pair[1][1], pair[0]))]
            # When structured history_filter already narrowed eligible records and no strict
            # literal history_query was given, history_clues ranks eligible records rather than
            # discarding paraphrased matches inside the exact target/window.
            if not literal_query and validated_filters and eligible:
                seen_seeds = set(seeds)
                seeds.extend(eid for eid in sorted(eligible, key=_sort_key) if eid not in seen_seeds)
            if not seeds:
                gaps.add("NO_LITERAL_MATCH")
        else:
            seeds = sorted(eligible, key=_sort_key)
            if not seeds:
                gaps.add("NO_LITERAL_MATCH")
        if len(seeds) > 3:
            gaps.add("MORE_MATCHES")
        ids = seeds[:3]
        references = ScopedMemoryReferences(canon, allowed_rooms)

        links = {}
        for rel in canon.entities_by_type("RELATION"):
            if rel["status"] == "ACTIVE" and rel["relation_type"] == "SUPERSEDES":
                for end in (rel["from_entity_id"], rel["to_entity_id"]):
                    links.setdefault(end, []).append(rel)
        edges, successors = {}, {}
        # The growing list is also a bounded traversal queue.
        for mid in ids:
            for rel in links.get(mid, ()):
                new, old = rel["from_entity_id"], rel["to_entity_id"]
                other = old if mid == new else new
                if not references.visible(other):
                    continue
                if not rel.get("provenance_refs"):
                    gaps.add("LINK_NOT_VERIFIED")
                    continue
                if any((canon.get_entity(p) or {}).get("room_scope") not in allowed_rooms
                       for p in rel["provenance_refs"]):
                    continue
                if other not in ids:
                    if len(ids) >= 6:
                        gaps.add("CHAIN_LIMIT")
                        continue
                    ids.append(other)
                edges[new, old] = dict(relation_id=rel["relation_id"], relation_type="SUPERSEDES",
                                       from_entity_id=new, to_entity_id=old,
                                       cross_room=canon.get_entity(new)["room_id"] != canon.get_entity(old)["room_id"])
                successors.setdefault(old, set()).add(new)
        if any(len(v) > 1 for v in successors.values()):
            gaps.add("BRANCH")
        try:
            TopologicalSorter(successors).prepare()
        except CycleError:
            gaps.add("CYCLE")

        index = EpistemicIndex.from_canonical(canon, allowed_rooms=allowed_rooms)
        notes = []
        # Spend spare bytes from short notes on longer ones. Count UTF-8 bytes,
        # so Chinese excerpts share the same response bound as English.
        available = 9000
        linked = {mid for pair in edges for mid in pair}
        for mid in sorted(ids, key=lambda key: (key not in linked, len(canon.get_entity(key)["claim"]))):
            mem = canon.get_entity(mid)
            assessment = index.assess_entity(mem)
            conflicts = assessment["conflicts"]
            if conflicts["invalidated_by"] or conflicts["conflict_status"] != "NONE":
                gaps.add("CONFLICT_OR_INVALIDATION")
            approval = {"status": "UNKNOWN"}
            conditions = self._source_conditions(canon, assessment, project_id, approval=approval)
            if approval["status"] == "UNKNOWN":
                gaps.add("APPROVAL_UNKNOWN")
            if not references.safe(json.dumps(conditions)):
                conditions = {"status": "NOT_VERIFIED"}
            claim = references.claim(mem["claim"])
            cap = available // (len(ids) - len(notes))
            full = claim.encode("utf-8")
            if len(full) > cap:
                claim = full[:cap].decode("utf-8", errors="ignore")
                # Avoid reclassifying a partial task token as a secret on egress.
                claim = re.sub(r"TASK-[A-Z0-9_-]*\Z", "", claim)
            available -= len(claim.encode("utf-8"))
            if claim != mem["claim"]:
                gaps.add("INCOMPLETE_TEXT")
            header = _history_header(mem) or {}
            observed = header.get("observation_observed_at")
            kind = LEGACY_RECEIPT_SEMANTIC_OVERRIDES.get(mid, header.get("receipt_type"))
            if kind not in RECEIPT_SEMANTIC_PROFILES:
                kind = "UNKNOWN"
            obs_target = header.get("observation_target") or None
            if obs_target and not references.safe(obs_target):
                obs_target = None
                gaps.add("INCOMPLETE_TEXT")
            notes.append(dict(entity_id=mid, scope=mem["authority_scope"], stored_status=mem["status"],
                              receipt_type=kind, observation_target=obs_target,
                              observed_at=observed if _observation_instant(observed) else None,
                              replaced_by=sorted(successors.get(mid, ())),
                              outside_filter=mid not in eligible, created_at=mem["created_at"],
                              claim=claim, text_complete=claim == mem["claim"], approval=approval,
                              source_conditions=conditions, conflict_status=conflicts["conflict_status"],
                              verification=assessment["evidence_qualification"]["verification_summary"],
                              freshness=mem.get("freshness_status")))
        return dict(notes=notes, relations=list(edges.values()), gaps=sorted(gaps),
                    time_window={k: validated_filters[k] for k in ("after", "before") if k in validated_filters},
                    time_basis=validated_filters.get("time_basis", "observed")
                    if ("after" in validated_filters or "before" in validated_filters) else None,
                    coverage="LITERAL_MATCHES_AND_EXPLICIT_LINKS_ONLY" if terms else "FILTER_MATCHES_AND_EXPLICIT_LINKS_ONLY",
                    present_applicability="NEEDS_REVERIFY", action_permission="NONE",
                    auto_winner_selected=False,
                    checks=["Check unlinked project and visible global rules, current conditions and permission.",
                            "A cross-room replacement does not transfer authority between scopes."])

    def inspect(self, *, kind, project_id=None, limit=50, identifier=None,
                transport_actor=None, history_query=None, history_filter=None,
                history_clues=None, section=None, cursor=None):
        has_history_args = (history_query is not None or history_filter is not None
                            or history_clues is not None)
        paged = kind == "epistemic" and section == "timeline"
        if paged and (history_query is not None or history_clues is not None):
            return self._error(GatewayError("INVALID_TIMELINE", "use an exact filter or memory ID"), project_id)
        if has_history_args and (kind != "epistemic" or identifier is not None or not transport_actor):
            return self._error(GatewayError("INVALID_HISTORY_QUERY", "invalid history request"), project_id)
        if not paged and kind != "receipt_content" and (section is not None or cursor is not None):
            return self._error(GatewayError("INVALID_PAGE", "unexpected receipt page"), project_id)
        if (paged or kind == "receipt_content") and (not transport_actor or not project_id):
            return self._error(GatewayError("PROJECT_ACCESS_DENIED", "authenticated project required"), project_id)
        if kind in ("epistemic", "receipt_content") and transport_actor:
            try:
                # Reuse the authenticated request snapshot. Actor registries
                # can change independently of the canonical revision.
                def access_stamp():
                    stamps = []
                    for path in (self.actors.path, self.actor_project_bindings.path):
                        try:
                            st = path.stat()
                        except FileNotFoundError:
                            stamps.append(None)
                            continue
                        stamps.append((st.st_ino, st.st_mtime_ns, st.st_ctime_ns,
                                       hashlib.sha256(path.read_bytes()).digest()))
                    return stamps

                with self.bootstrap_read_scope(project_id):
                    before = access_stamp()
                    self.require_project_access(transport_actor, project_id)
                    if paged or kind == "receipt_content":
                        project, scope, snapshot, _ = self._context(project_id, authority_scope=True)
                        with CanonicalSession(self.data_dir) as canon:
                            canon.require_current_projection()
                            if canon.canonical_revision() != snapshot["revision"]:
                                raise GatewayError("RECEIPT_VIEW_CHANGED", "read snapshot changed")
                            if paged:
                                from .history_timeline import timeline
                                result = timeline(canon, project["project_id"], scope["active_project_room_id"],
                                                  transport_actor, identifier=identifier, filters=history_filter,
                                                  cursor=cursor, limit=limit)
                            else:
                                from .receipt_readback import read_section
                                result = read_section(self, canon, project_id, scope["active_project_room_id"],
                                                      identifier, section, cursor)
                        body = response(status="EVIDENCE_GAP" if result.get("gaps") else "OK",
                                        project=project, scope=scope,
                                        canonical_revision=snapshot["revision"], result=result)
                    elif not has_history_args:
                        body = self._inspect(kind, project_id, limit, identifier, transport_actor)
                    else:
                        project, scope, snapshot, _ = self._context(project_id)
                        with CanonicalSession(self.data_dir) as canon:
                            canon.require_current_projection()
                            history = self._decision_history(
                                canon, set(scope["room_ids"]),
                                project["project_id"], history_query, history_filter,
                                clues=history_clues)
                        body = response(status="EVIDENCE_GAP" if history["gaps"] else "OK",
                                        project=project, scope=scope, canonical_revision=snapshot["revision"],
                                        result={"decision_history": _public_epistemic(history)})
                        if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > 16000:
                            raise GatewayError("HISTORY_RESPONSE_LIMIT", "narrow the history query")
                    self.require_project_access(transport_actor, project_id)
                    if access_stamp() != before:
                        raise GatewayError("PROJECT_ACCESS_CHANGED", "project access changed during inspection")
                    return body
            except Exception as exc:
                return self._error(exc, project_id=project_id)
        return self._inspect(kind, project_id, limit, identifier, transport_actor)

    def _inspect(self, kind, project_id, limit, identifier, transport_actor):
        try:
            project, scope, snapshot, _result = self._context(project_id)
            limit = max(1, min(int(limit), 200))
            if kind == "exact_lookup":
                result = self._exact_lookup(
                    project["project_id"], identifier, limit=limit)
            elif kind == "candidates":
                if identifier:
                    item = self.read_candidate_store().get(identifier)
                    if item is not None and item.get("project_id") != project["project_id"]:
                        raise GatewayError("CANDIDATE_NOT_FOUND", "candidate not found")
                    result = public_candidate(item)
                else:
                    store = self.read_candidate_store()
                    if hasattr(store, "recent_for_project"):
                        recent_items = store.recent_for_project(
                            project["project_id"], limit)
                    else:
                        recent_items = [
                            item for item in store.all()
                            if item.get("project_id") == project["project_id"]
                        ][-limit:]
                    result = [public_candidate(item) for item in recent_items]
            elif kind == "receipt_candidate":
                if not identifier:
                    raise GatewayError(
                        "RECEIPT_ID_REQUIRED",
                        "receipt_candidate requires an exact receipt_id")
                matches = [item for item in
                           self.read_candidate_store().by_receipt_id(identifier)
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
                event = uncertain_candidate_event(item, data_dir=self.data_dir)
                if event:
                    result["uncertain_event_id"] = event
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
                from .epistemic import relation_visible
                allowed = set(scope["room_ids"])
                with CanonicalSession(self.data_dir) as canon:
                    canon.require_current_projection()
                    rows = []
                    for relation in canon.entities_by_type("RELATION"):
                        if relation_visible(canon, relation, allowed):
                            rows.append(relation)
                    result = sorted(rows, key=lambda row: row["relation_id"])[-limit:]
            elif kind == "epistemic":
                from .epistemic import inspect_project_epistemic
                allowed = set(scope["room_ids"])
                with CanonicalSession(self.data_dir) as canon:
                    canon.require_current_projection()
                    epistemic_result = inspect_project_epistemic(
                        canon,
                        allowed_rooms=allowed,
                        project_id=project["project_id"],
                        identifier=identifier,
                        limit=limit,
                    )
                    if identifier and epistemic_result:
                        assessment = epistemic_result["assessment"]
                        if assessment["entity_type"] == "MEMORY":
                            assessment["source_conditions"] = (
                                self._source_conditions(canon, assessment, project["project_id"])
                                if transport_actor else {"status": "NOT_VERIFIED"})
                    elif not identifier and epistemic_result and transport_actor:
                        epistemic_result["history_catalog"] = self._history_catalog(canon, allowed)
                    if epistemic_result:
                        epistemic_result = ScopedMemoryReferences(canon, allowed).project(epistemic_result)
                if epistemic_result is None:
                    raise GatewayError(
                        "ENTITY_NOT_FOUND",
                        "scoped entity not found for epistemic inspection")
                result = epistemic_result
            elif kind == "audit":
                result = [item for item in self.audit.recent(200)
                          if (item.get("project") or {}).get("project_id")
                          == project["project_id"]][-limit:]
            elif kind == "authority":
                allowed = set(scope["room_ids"])
                with CanonicalSession(self.data_dir) as canon:
                    canon.require_current_projection()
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
                    "actor": (self._transport_audit_actor(transport_actor)
                              or dict(ACTOR)),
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
            elif kind == "projection":
                report = build_projection_health(self.data_dir, self.readmodel_dir)
                result = {key: report.get(key) for key in
                          ("canonical", "sqlite", "fts", "read_model")}
            elif kind == "failures":
                report = build_health(
                    canonical_root_dir=self.data_dir, run_dir_path=str(self.run_dir),
                    readmodel_dir_path=self.readmodel_dir,
                    store=self.read_candidate_store(),
                    project_id=project["project_id"],
                    allowed_room_ids=scope["room_ids"])
                result = {"rejected_attempts": report.get("rejected_attempts"),
                          "latest_failure": report.get("latest_failure")}
            elif kind == "policy":
                result = {"delegation_mode": self.policy.delegation_mode,
                          "actor": (self._transport_audit_actor(transport_actor)
                                    or dict(ACTOR))}
            elif kind == "handoff_snapshots":
                if identifier:
                    row = self.receipts.handoffs.get(identifier)
                    result = (row if isinstance(row, dict)
                              and row.get("project_id") == project["project_id"]
                              else None)
                elif hasattr(self.receipts.handoffs, "recent_for_project"):
                    result = self.receipts.handoffs.recent_for_project(
                        project["project_id"], limit=limit)
                else:
                    rows = [row for row in self.receipts.handoffs.all()
                            if row.get("project_id") == project["project_id"]]
                    result = rows[-limit:]
            else:
                raise GatewayError("UNKNOWN_INSPECTION", "unknown inspect kind")
            if kind in ("goal_current", "goal_history", "goal_evidence"):
                result = scoped_projection(result, self.data_dir, scope["room_ids"], snapshot["revision"])
            result_status = (result.get("status")
                             if kind in (
                                 "goal_current", "goal_history", "goal_evidence")
                             and isinstance(result, dict)
                             else "OK")
            if kind == "exact_lookup":
                public = self._public_exact_lookup(result, project["project_id"], scope["room_ids"])
            else:
                public = _public_epistemic(result) if kind == "epistemic" else sanitize_remote(result)
            body = response(status=result_status, project=project, scope=scope,
                            canonical_revision=snapshot["revision"], result=public)
            if kind == "exact_lookup":
                body = self._bound_exact_lookup_response(body)
            return body
        except Exception as exc:
            return self._error(exc, project_id=project_id)

    def _public_exact_lookup(self, result, project_id, rooms):
        """Restore only a single approved receipt's task field and its exact aliases."""
        public = sanitize_remote(result)
        target = public.get("target") or {}
        kind = result.get("identity_type")
        if (result.get("match_status") != "FOUND" or kind not in ("TASK", "RECEIPT", "CANDIDATE")
                or target.get("task_id") != "[REDACTED]" or target.get("candidate_status") != "APPROVED"):
            return public
        task = result["target"]["task_id"]
        rid, cid = target.get("receipt_id"), target.get("candidate_id")
        if (not rid or not cid or not _safe_bound_task_id(task)
                or result["identifier"] != {"TASK": task, "RECEIPT": rid, "CANDIDATE": cid}[kind]):
            return public
        # Candidate lookup can otherwise fall back to a *different* candidate
        # carrying the same receipt ID. Never use that fallback to lift a mask.
        with self._source_lookup_lock:
            rows = self.read_candidate_store().by_receipt_id(rid)
        if len(rows) != 1:
            return public
        candidate = rows[0]
        sensitivity = candidate.get("sensitivity") or {}
        if (candidate.get("project_id") != project_id or candidate.get("room_id") not in rooms
                or candidate.get("candidate_id") != cid or candidate.get("status") != "APPROVED"
                or sensitivity.get("canonical") not in ("PUBLIC", "INTERNAL")
                or sensitivity.get("class") not in ("PUBLIC_SAFE", "INTERNAL", "UNKNOWN_REVIEW_REQUIRED")):
            return public
        receipt = self.goal_ledger._resolve_receipt(candidate, require_goal=False)
        if (not receipt or receipt.get("receipt_id") != rid or receipt.get("project_id") != project_id
                or receipt.get("task_id") != task):
            return public
        target["task_id"] = task
        if kind == "TASK":
            public["identifier"] = task
        for index, value in enumerate(public["related_locators"]):
            if value == "[REDACTED]" and result["related_locators"][index] == "task:" + task:
                public["related_locators"][index] = "task:" + task
        return public

    def _exact_lookup(self, project_id, identifier, limit=50):
        if (not isinstance(identifier, str) or not identifier
                or identifier != identifier.strip() or len(identifier) > 256):
            raise GatewayError(
                "EXACT_IDENTIFIER_REQUIRED",
                "exact_lookup requires one bounded stable identifier")
        if identifier.startswith("GOAL-"):
            ledger = self.goal_ledger
            use_slim = (
                hasattr(ledger, "projection_inputs_for_forest")
                and "projection_inputs" not in vars(ledger)
                and getattr(type(ledger).projection_inputs, "__qualname__", None)
                    == "GoalLedgerStore.projection_inputs"
            )
            if use_slim:
                records = ledger.projection_inputs_for_forest(project_id)
            else:
                records = ledger.projection_inputs(project_id)
            evidence = GoalTreeProjection(
                _ProjectionInputSnapshot(
                    records, canonical_sequences(self.data_dir))).goal_evidence(
                    project_id, identifier)
            return self._exact_goal_lookup_result(
                identifier, evidence, limit=limit)

        ledger = self.goal_ledger
        native_receipt_inputs = (
            type(ledger) is GoalLedgerStore
            and "receipt_inputs" not in vars(ledger)
            and getattr(type(ledger).receipt_inputs, "__qualname__", None)
                == "GoalLedgerStore.receipt_inputs"
        )

        if native_receipt_inputs and identifier.startswith("EFR-"):
            identity_type = "RECEIPT"
            bound = [item for item in
                     self.read_candidate_store().by_receipt_id(identifier)
                     if item.get("project_id") == project_id]
            if not bound:
                return self._exact_lookup_result(identifier, identity_type)
            if len(bound) > 1:
                locators = ["candidate:%s" % item["candidate_id"]
                            for item in bound if item.get("candidate_id")]
                return self._exact_lookup_result(
                    identifier, identity_type, match_status="AMBIGUOUS",
                    related_locators=locators)
            candidate = bound[0]
            receipt = ledger._resolve_receipt(candidate, require_goal=False)
            target = self._exact_receipt_target(receipt, candidate)
            return self._exact_lookup_result(
                identifier, identity_type, target=target,
                related_locators=self._exact_related_locators(receipt, candidate))

        if native_receipt_inputs and identifier.startswith("CAND-"):
            identity_type = "CANDIDATE"
            candidate = self.read_candidate_store().get(identifier)
            if candidate is None or candidate.get("project_id") != project_id:
                return self._exact_lookup_result(identifier, identity_type)
            receipt = ledger._resolve_receipt(candidate, require_goal=False)
            if receipt is None:
                receipt_id = (((candidate.get("intake_source") or {}).get("fetch")
                               or {}).get("report_id"))
                if isinstance(receipt_id, str) and receipt_id.startswith("EFR-"):
                    for other in self.read_candidate_store().by_receipt_id(receipt_id):
                        if other.get("project_id") == project_id:
                            resolved = ledger._resolve_receipt(
                                other, require_goal=False)
                            if resolved is not None:
                                receipt = resolved
                                break
            target = self._exact_receipt_target(receipt, candidate)
            target["locator"] = "candidate:%s" % identifier
            return self._exact_lookup_result(
                identifier, identity_type, target=target,
                related_locators=self._exact_related_locators(receipt, candidate))

        records = ledger.receipt_inputs(project_id)
        receipts = {}
        for record in records:
            receipt = record.get("receipt")
            if isinstance(receipt, dict) and receipt.get("receipt_id"):
                receipts[receipt["receipt_id"]] = receipt

        if identifier.startswith("EFR-"):
            identity_type = "RECEIPT"
            receipt = receipts.get(identifier)
            bound = [item for item in
                     self.read_candidate_store().by_receipt_id(identifier)
                     if item.get("project_id") == project_id]
            if receipt is None and not bound:
                return self._exact_lookup_result(identifier, identity_type)
            if len(bound) > 1:
                locators = ["candidate:%s" % item["candidate_id"]
                            for item in bound if item.get("candidate_id")]
                return self._exact_lookup_result(
                    identifier, identity_type, match_status="AMBIGUOUS",
                    related_locators=locators)
            candidate = bound[0] if bound else None
            target = self._exact_receipt_target(receipt, candidate)
            return self._exact_lookup_result(
                identifier, identity_type, target=target,
                related_locators=self._exact_related_locators(receipt, candidate))

        if identifier.startswith("CAND-"):
            identity_type = "CANDIDATE"
            candidate = self.read_candidate_store().get(identifier)
            if candidate is None or candidate.get("project_id") != project_id:
                return self._exact_lookup_result(identifier, identity_type)
            receipt_id = (((candidate.get("intake_source") or {}).get("fetch")
                           or {}).get("report_id"))
            receipt = receipts.get(receipt_id)
            target = self._exact_receipt_target(receipt, candidate)
            target["locator"] = "candidate:%s" % identifier
            return self._exact_lookup_result(
                identifier, identity_type, target=target,
                related_locators=self._exact_related_locators(receipt, candidate))

        identity_type = "TASK"
        matching_receipts = sorted(
            (receipt for receipt in receipts.values()
             if receipt.get("task_id") == identifier),
            key=lambda item: item["receipt_id"])
        if not matching_receipts:
            return self._exact_lookup_result(identifier, identity_type)
        if len(matching_receipts) > 1:
            return self._exact_lookup_result(
                identifier, identity_type, match_status="AMBIGUOUS",
                related_locators=[
                    "receipt:%s" % receipt["receipt_id"]
                    for receipt in matching_receipts])
        receipt = matching_receipts[0]
        bound = [item for item in
                 self.read_candidate_store().by_receipt_id(receipt["receipt_id"])
                 if item.get("project_id") == project_id]
        if len(bound) > 1:
            return self._exact_lookup_result(
                identifier, identity_type, match_status="AMBIGUOUS",
                related_locators=[
                    "candidate:%s" % item["candidate_id"] for item in bound])
        candidate = bound[0] if bound else None
        return self._exact_lookup_result(
            identifier, identity_type,
            target=self._exact_receipt_target(receipt, candidate),
            related_locators=self._exact_related_locators(receipt, candidate))

    @staticmethod
    def _exact_receipt_target(receipt, candidate):
        receipt = receipt or {}
        candidate = candidate or {}
        receipt_id = receipt.get("receipt_id") or (
            ((candidate.get("intake_source") or {}).get("fetch") or {}).get(
                "report_id"))
        canonical_refs = candidate.get("canonical_refs") or {}
        return {
            "locator": "receipt:%s" % receipt_id if receipt_id else None,
            "receipt_id": receipt_id,
            "candidate_id": candidate.get("candidate_id"),
            "task_id": receipt.get("task_id"),
            "goal_id": receipt.get("goal_id"),
            "candidate_status": candidate.get("status"),
            "canonical_refs": {
                key: canonical_refs.get(key) for key in (
                    "canonical_revision", "checkpoint_id", "memory_id",
                    "provenance_id", "provenance_ids")
                if canonical_refs.get(key) is not None
            },
            "executor": {
                "actor": receipt.get("actor"),
                "actor_role": receipt.get("actor_role"),
            } if receipt else None,
            "receipt_type": receipt.get("receipt_type"),
            "outcome": receipt.get("outcome"),
        }

    @staticmethod
    def _exact_related_locators(receipt, candidate):
        locators = []
        if receipt and receipt.get("receipt_id"):
            locators.append("receipt:%s" % receipt["receipt_id"])
        if candidate and candidate.get("candidate_id"):
            locators.append("candidate:%s" % candidate["candidate_id"])
        if receipt and receipt.get("task_id"):
            locators.append("task:%s" % receipt["task_id"])
        if receipt and receipt.get("goal_id"):
            locators.append("goal:%s" % receipt["goal_id"])
        return locators

    @classmethod
    def _exact_goal_lookup_result(cls, identifier, evidence, *, limit):
        identity_type = "GOAL"
        if (not isinstance(evidence, dict)
                or evidence.get("status") == "NOT_FOUND"):
            return cls._exact_lookup_result(identifier, identity_type)

        receipt_refs = sorted(set(evidence.get("receipt_refs") or []))
        candidate_refs = sorted(set(evidence.get("candidate_refs") or []))
        canonical_refs = sorted(set(
            evidence.get("canonical_revisions") or []))
        evidence_gaps = sorted(set(evidence.get("evidence_gaps") or []))
        target = {
            "locator": "goal:%s" % identifier,
            "receipt_id": None,
            "candidate_id": None,
            "task_id": None,
            "goal_id": identifier,
            "candidate_status": None,
            "canonical_refs": canonical_refs[:limit],
            "executor": None,
            "receipt_type": None,
            "outcome": None,
            "goal_projection": {
                "status": evidence.get("status"),
                "receipt_refs": receipt_refs[:limit],
                "candidate_refs": candidate_refs[:limit],
                "canonical_revisions": canonical_refs[:limit],
                "evidence_gaps": evidence_gaps[:limit],
            },
        }
        result = cls._exact_lookup_result(
            identifier, identity_type, target=target,
            related_locators=receipt_refs + candidate_refs,
            related_limit=limit, type_balanced=True)
        projection = target["goal_projection"]
        collection_totals = {
            "canonical_refs": len(canonical_refs),
            "receipt_refs": len(receipt_refs),
            "candidate_refs": len(candidate_refs),
            "canonical_revisions": len(canonical_refs),
            "evidence_gaps": len(evidence_gaps),
        }
        bounded = result["omitted_related_count"] > 0 or any(
            total > limit for total in collection_totals.values())
        if not bounded:
            return result

        result.update({
            "bounded": True,
            "reason_code": "EXACT_LOOKUP_RESPONSE_BOUNDED",
            "deep_history_guidance": _EXACT_LOOKUP_DEEP_HISTORY_GUIDANCE,
        })
        target["history_summary"] = {
            "receipt_count": len(receipt_refs),
            "candidate_count": len(candidate_refs),
            "canonical_revision_count": len(canonical_refs),
        }
        target["canonical_refs_omitted_count"] = (
            len(canonical_refs) - len(target["canonical_refs"]))
        for field, total in (
                ("receipt_refs", len(receipt_refs)),
                ("candidate_refs", len(candidate_refs)),
                ("canonical_revisions", len(canonical_refs)),
                ("evidence_gaps", len(evidence_gaps))):
            projection["%s_omitted_count" % field] = (
                total - len(projection[field]))
        return result

    @staticmethod
    def _type_balanced_related_locators(related_locators):
        unique = sorted(set(related_locators or []))
        receipts = [item for item in unique if item.startswith("receipt:")]
        candidates = [item for item in unique if item.startswith("candidate:")]
        others = [item for item in unique if item not in receipts
                  and item not in candidates]
        balanced = []
        width = max(len(receipts), len(candidates))
        for index in range(width):
            if index < len(receipts):
                balanced.append(receipts[index])
            if index < len(candidates):
                balanced.append(candidates[index])
        return balanced + others

    @classmethod
    def _exact_lookup_result(cls, identifier, identity_type, *,
                             match_status=None, target=None,
                             related_locators=None,
                             related_limit=_EXACT_LOOKUP_RELATED_LIMIT,
                             type_balanced=False):
        related = (cls._type_balanced_related_locators(related_locators)
                   if type_balanced else
                   sorted(set(related_locators or [])))
        returned = related[:related_limit]
        return {
            "lookup_version": EXACT_LOOKUP_VERSION,
            "identifier": identifier,
            "match_status": match_status or ("FOUND" if target else "NOT_FOUND"),
            "identity_type": identity_type,
            "target": target,
            "related_locators": returned,
            "omitted_related_count": len(related) - len(returned),
        }

    @staticmethod
    def _serialized_chars(value):
        return len(json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")))

    def _bound_exact_lookup_response(self, body):
        result = body.get("result") or {}
        if (result.get("identity_type") == "GOAL"
                and result.get("match_status") == "FOUND"):
            if result.get("bounded"):
                body["status"] = "OK"
                body["warnings"] = [
                    "Exact Goal identity is complete; history collections are "
                    "bounded. " + _EXACT_LOOKUP_DEEP_HISTORY_GUIDANCE]
            return body
        related = result.get("related_locators") or []
        while related and self._serialized_chars(body) > \
                EXACT_LOOKUP_MAX_SERIALIZED_CHARS:
            related.pop()
            result["omitted_related_count"] = \
                int(result.get("omitted_related_count") or 0) + 1
        if self._serialized_chars(body) <= EXACT_LOOKUP_MAX_SERIALIZED_CHARS:
            return body
        target = result.get("target") or {}
        outcome = target.get("outcome") or {}
        target["outcome"] = {
            "result": outcome.get("result"),
            "resulting_state": {
                "status": "EVIDENCE_GAP",
                "reason_code": "EXACT_LOOKUP_RESPONSE_BOUND_EXCEEDED",
                "locator": "%s#/outcome/resulting_state"
                           % (target.get("locator") or "exact_lookup"),
            },
        }
        body["status"] = "EVIDENCE_GAP"
        body["warnings"] = ["Exact lookup secondary state exceeded response bound."]
        if self._serialized_chars(body) <= EXACT_LOOKUP_MAX_SERIALIZED_CHARS:
            return body
        # Last-resort structured diagnostic retains the stable target and all
        # identity bindings, while omitting only oversized secondary detail.
        compact_target = {
            key: target.get(key) for key in (
                "locator", "receipt_id", "candidate_id", "task_id", "goal_id",
                "candidate_status", "canonical_refs", "executor",
                "receipt_type", "outcome")
        }
        body["result"] = {
            "lookup_version": result.get("lookup_version"),
            "identifier": result.get("identifier"),
            "match_status": result.get("match_status"),
            "identity_type": result.get("identity_type"),
            "target": compact_target,
            "related_locators": [],
            "omitted_related_count": (
                int(result.get("omitted_related_count") or 0)
                + len(result.get("related_locators") or [])),
            "reason_code": "EXACT_LOOKUP_RESPONSE_BOUND_EXCEEDED",
        }
        body["evidence"] = []
        return body

    # ------------------------------------------------------------------
    # Candidate workflow
    # ------------------------------------------------------------------
    def submit_engineering_receipt(self, receipt, *, transport="MCP",
                                   submission_scope="PROJECT",
                                   transport_actor=None, working_dir=None):
        """One external Receipt entry; never directly appends Journal events."""
        body = self.receipts.submit(
            receipt, transport=transport, submission_scope=submission_scope,
            transport_actor=transport_actor, working_dir=working_dir)
        if transport_actor is not None:
            body["transport_actor"] = {
                "actor_id": transport_actor, "role": "MCP_CLIENT"}
        return body

    def memory_work(self, *, action, request, transport_actor=None):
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
            project, scope, before, _context = self._context(
                project_id, require_current=False, authority_scope=True)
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
            policy = self._bind_policy_actor(policy, transport_actor)
            if policy["decision"] != "ALLOW":
                return self._policy_stop(
                    policy, project, scope, before, policy_action,
                    "candidate:%s" % (request.get("candidate_id") or "new"),
                    public_candidate(candidate),
                    actor=self._transport_audit_actor(transport_actor))
            attempt_receipt = self.audit.begin(
                action=policy_action, project=project, scope=scope,
                input_reference=input_ref, policy=policy,
                canonical_before=before,
                actor=self._transport_audit_actor(transport_actor))
            result, input_ref = self._apply_candidate_action(
                action, request, candidate, transport_actor=transport_actor)
            after = self._snapshot()
            ledger_warnings = self._emit_candidate_ledger(action, result)
            audit_receipt, audit_warnings = self._audit_outcome(
                attempt_receipt=attempt_receipt, action=policy_action,
                project=project, scope=scope, input_reference=input_ref,
                policy=policy, canonical_before=before, canonical_after=after,
                result={"status": result.get("status"),
                        "candidate_id": result.get("candidate_id")},
                actor=self._transport_audit_actor(transport_actor))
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
                                     input_reference=input_ref,
                                     actor=self._transport_audit_actor(
                                         transport_actor))

    def _apply_candidate_action(self, action, request, candidate,
                                transport_actor=None):
        if action == "create":
            raw = self._inline_bytes(request)
            created = self.write_loop.intake_agent_report(
                raw, agent_name=transport_actor or "WEB_CHATGPT",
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
                note="Authenticated MCP candidate")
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
                candidate_id, raw,
                agent_name=transport_actor or "WEB_CHATGPT",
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
    def relation_work(self, *, action, request, transport_actor=None):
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
            project, scope, before, _context = self._context(
                project_id, require_current=False, authority_scope=True)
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
            policy = self._bind_policy_actor(policy, transport_actor)
            if policy["decision"] != "ALLOW":
                return self._policy_stop(
                    policy, project, scope, before, policy_action,
                    "relation-operation:%s" % (request.get("operation_id") or "new"),
                    sanitize_remote(operation),
                    actor=self._transport_audit_actor(transport_actor))
            attempt_receipt = self.audit.begin(
                action=policy_action, project=project, scope=scope,
                input_reference=input_ref, policy=policy,
                canonical_before=before,
                actor=self._transport_audit_actor(transport_actor))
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
                    approved_by=transport_actor or "WEB_CHATGPT",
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
                        "relation_id": (result.get("relation") or {}).get("relation_id")},
                actor=self._transport_audit_actor(transport_actor))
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
                                     input_reference=input_ref,
                                     actor=self._transport_audit_actor(
                                         transport_actor))

    # ------------------------------------------------------------------
    # Shared mechanics
    # ------------------------------------------------------------------
    def _context(self, project_id, *, require_current=True, authority_scope=False):
        """Project context。

        `require_current`：读侧调用方（recall / context / inspect / discover / API）
        必须保持默认 True——它们把实体与 revision **一起**呈现给使用者，代次不一致
        就是"旧数据 + 新标签"（RC-13）。写侧（memory_work / relation_work）与 health
        必须传 False：

          * 写路径正要**修复**一次落后的投影（例如 relation commit 的 checkpoint
            续跑），若在这里因落后而拒绝，就变成"因为要修，所以不许修"；
          * health 的职责正是**报告**落后，不应因落后而抛错。

        `authority_scope`（IR-C1-F06，Correction #2）：写路径还必须传 True。豁免
        "必须与 Journal 同代"**不等于**"派生状态可以随便写"：project / Room / scope
        的解析结果会决定候选与关系的**归属**，因此它必须来自有权威依据的状态。这里
        用 `CanonicalSession.projection_binding_consistency()` 把两种情况分开：

          * **合法落后**（写路径要修的正是这种）：投影行仍与其自声明来源状态自洽；
          * **语义伪造**：行被改成 Journal 里并不存在的状态（例如把一个 CLOSED Room
            改成 ACTIVE），于是"需要 ACTIVE scope"的路径会接受一个假 scope。

        默认 False 保持诊断/恢复路径可用；它不代替 `read_gate`，也不把上下文层
        证明升级成"内容等于 Journal 权威状态"。
        """
        with CanonicalSession(self.data_dir) as canon:
            # 共用读门（RC-13）：读侧强制，写侧/health 豁免（见 docstring）。
            if require_current:
                canon.require_current_projection()
            if authority_scope:
                consistency = canon.projection_binding_consistency()
                if not consistency["consistent"]:
                    raise CanonicalProjectionStaleError(
                        "CANONICAL_PROJECTION_NOT_CURRENT: %s"
                        % consistency["reason"], detail=consistency)
            if project_id is None:
                project_id = self._only_active_project_id(canon)
            resolved = resolve_project(
                project_id, canonical=canon,
                run_dir_path=str(self.config_root))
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

    def _resolve_workspace_project(self, working_dir, canon, candidates):
        resolved = resolve_project(
            working_dir=working_dir, canonical=canon,
            run_dir_path=str(self.config_root))
        known_ids = {item.get("project_id") for item in candidates}
        if resolved["project_id"] not in known_ids:
            raise ProjectResolutionError("PROJECT_CONTEXT_REQUIRED")
        return resolved

    def _known_projects(self, canon):
        projects = {item["project_id"]: dict(item)
                    for item in known_projects(canon)}
        for project_id, entry in load_registry(str(self.config_root)).items():
            projects[project_id] = {
                "project_id": project_id,
                "title": entry.get("title", project_id),
                "directories": list(entry.get("directories") or []),
            }
        return [projects[key] for key in sorted(projects)]

    @staticmethod
    def _project_discovery_required(candidates, canonical_revision,
                                    resolution_status="NOT_FOUND"):
        return response(
            status="PROJECT_CONTEXT_REQUIRED", project={}, scope={},
            canonical_revision=canonical_revision,
            result={
                "project_id": None,
                "resolved_project_id": None,
                "resolution_method": None,
                "resolution_status": resolution_status,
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

    def _policy_stop(self, policy, project, scope, before, action, input_ref,
                     result, actor=None):
        receipt = self.audit.record(
            action=action, project=project, scope=scope,
            input_reference=input_ref, policy=policy,
            canonical_before=before, canonical_after=before,
            result={"status": policy["decision"], "canonical_write": False},
            actor=actor)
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

    @staticmethod
    def _transport_audit_actor(actor_id):
        if actor_id is None:
            return None
        return {"actor_id": actor_id, "role": "MCP_CLIENT"}

    def _bind_policy_actor(self, policy, actor_id):
        if actor_id is None:
            return policy
        bound = dict(policy)
        bound["actor"] = self._transport_audit_actor(actor_id)
        return bound

    def _audit_outcome(self, *, attempt_receipt, action, project, scope,
                       input_reference, policy, canonical_before,
                       canonical_after, result, actor=None):
        """Finish a durable audit intent without changing workflow truth."""
        try:
            return self.audit.outcome(
                attempt_receipt=attempt_receipt, action=action,
                project=project, scope=scope,
                input_reference=input_reference, policy=policy,
                canonical_before=canonical_before,
                canonical_after=canonical_after, result=result,
                actor=actor), []
        except Exception as primary:
            try:
                receipt = self.audit.continuation(
                    attempt_receipt=attempt_receipt, action=action,
                    project=project, scope=scope,
                    input_reference=input_reference, policy=policy,
                    canonical_before=canonical_before,
                    canonical_after=canonical_after, result=result,
                    failed_phase=type(primary).__name__, actor=actor)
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
                     policy=None, input_reference=None, actor=None):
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
            if actor is not None:
                effective_policy = dict(effective_policy)
                effective_policy["actor"] = actor
            receipt, audit_warnings = self._audit_outcome(
                attempt_receipt=attempt_receipt, action=action,
                project=project, scope=scope,
                input_reference=input_reference or "request:write-attempt",
                policy=effective_policy,
                canonical_before=canonical_before,
                canonical_after=canonical_after,
                result={"status": "ERROR",
                        "error_code": type(exc).__name__}, actor=actor)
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
            if actor is not None:
                policy["actor"] = actor
            receipt = self.audit.record(
                action=action, project=project, scope=scope,
                input_reference=(input_reference or
                                 ("candidate:" + str(request.get("candidate_id"))
                                  if request.get("candidate_id")
                                  else "request:rejected")),
                policy=policy, canonical_before=before, canonical_after=before,
                result={"status": "ERROR", "error_code": type(exc).__name__},
                actor=actor)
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
