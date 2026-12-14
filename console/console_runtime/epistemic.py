"""Pure read-time epistemic assessment for EMH engineering conclusions.

This module makes evidence qualification, applicability scope, active
conflicts/supersessions, and required verification checks explicit across
Recall, Explain, Inspect, Bootstrap, and CLI diagnostics.

Invariants:
- Pure read-only derivation from existing Canonical entities and Relations;
  never writes Canonical, Candidate, or operational state.
- Never modifies Canonical Schema v0.1.
- Never collapses `authority_level` into a global scalar score; preserves
  scoped partial order (`authority_level + authority_scope + claim_domain +
  verification_status`).
- Never auto-resolves `DISPUTED` / `CONTRADICTS` conflicts (`auto_winner_selected`
  is always False).
- Never infers missing causal links, missing provenance, or unstated Owner intent.
"""
from collections import defaultdict

EPISTEMIC_ASSESSMENT_VERSION = "EMH_EPISTEMIC_ASSESSMENT_V1"
AUTHORITY_COMPARISON_RULE = "SCOPED_PARTIAL_ORDER_BY_CLAIM_DOMAIN"

PRIMARY_AUTHORITY_LEVELS = frozenset({
    "OPERATIONAL_PRIMARY",
    "AUTHORITATIVE_RULING",
})
SECONDARY_AUTHORITY_LEVELS = frozenset({
    "OPERATIONAL_SECONDARY",
    "DOCUMENTED_MEMORY",
    "AGENT_INTERPRETATION",
    "EXTERNAL_REFERENCE",
})
SYNTHETIC_AUTHORITY_LEVELS = frozenset({"SYNTHETIC"})

_NON_CURRENT_MEMORY_STATUSES = frozenset({"SUPERSEDED", "ARCHIVED"})
_NON_CURRENT_DECISION_STATUSES = frozenset({
    "SUPERSEDED", "DEPRECATED", "REJECTED", "REVOKED",
})
_INACTIVE_ROOM_STATUSES = frozenset({"CLOSED", "ARCHIVED"})

_CLAIM_OBSERVATION_KEYS = {
    "observation_observed_at": "observed_at",
    "observation_target": "target",
    "observation_target_revision": "target_revision",
}
_CLAIM_APPLICABILITY_KEYS = {
    "applicability_scope": "scope",
    "applicability_environment": "applies_to_environment",
    "applicability_version": "applies_to_version",
    "applicability_valid_from": "valid_from",
    "applicability_valid_to": "valid_to",
}

_CAUSAL_MISSING_CHECKS = {
    "QUERY_MATCH": (
        "NARROW_OR_VERIFY_QUERY_TARGET",
        "No scoped Canonical entity matched the query in active project rooms; "
        "verify the project_id, inspect CLOSED rooms explicitly if historical, "
        "or record the missing engineering fact via Receipt Gateway.",
        "emh_recall(intent='HISTORY') or emh_inspect(kind='exact_lookup')",
    ),
    "DECISION": (
        "COMPLETE_CAUSAL_CHAIN",
        "Causal explanation requires an explicit Canonical DECISION entity in "
        "the connected component; check whether the ruling was recorded only as "
        "a MEMORY or has not yet been formalized.",
        "emh_recall(intent='DECISION') or emh_inspect(kind='authority')",
    ),
    "INCIDENT": (
        "COMPLETE_CAUSAL_CHAIN",
        "Causal explanation requires an explicit Canonical INCIDENT entity in "
        "the connected component; verify whether the incident was captured via "
        "INCIDENT_HISTORY or remains unrecorded.",
        "emh_recall(intent='INCIDENT')",
    ),
    "CAUSAL_RELATION": (
        "COMPLETE_CAUSAL_CHAIN",
        "No active TRIGGERED_BY, MOTIVATED_BY, or RESOLVES Relation directly "
        "links the Decision and Incident; inspect existing relations and commit "
        "an explicit Relation only after verifying causal evidence.",
        "emh_inspect(kind='relations') or emh_relation_work",
    ),
    "CHAIN_PROVENANCE": (
        "VERIFY_CAUSAL_LINK_PROVENANCE",
        "A causal Relation exists, but it lacks scoped VERIFIED Provenance "
        "attached directly to the Relation itself; verify primary evidence for "
        "the causal link before treating the explanation as complete.",
        "emh_inspect(kind='relations') and emh_recall(intent='PROVENANCE')",
    ),
    "BUDGET_TRUNCATED": (
        "NARROW_EXPLAIN_SCOPE",
        "The WHY explanation exceeded the context budget and failed closed to "
        "EVIDENCE_GAP; re-run with a narrower query or larger budget.",
        "emh_explain with narrower query or higher budget",
    ),
}


def entity_id_of(entity):
    if not isinstance(entity, dict):
        return None
    for key in (
        "memory_id", "decision_id", "incident_id", "provenance_id",
        "relation_id", "room_id", "promotion_id", "snapshot_id", "entity_id",
    ):
        value = entity.get(key)
        if value:
            return value
    return None


def entity_type_of(entity):
    if not isinstance(entity, dict):
        return "UNKNOWN"
    explicit = entity.get("entity_type")
    if explicit:
        return explicit
    if "memory_id" in entity:
        return "MEMORY"
    if "decision_id" in entity:
        return "DECISION"
    if "incident_id" in entity:
        return "INCIDENT"
    if "provenance_id" in entity:
        return "PROVENANCE"
    if "relation_id" in entity:
        return "RELATION"
    if "room_id" in entity and "room_type" in entity:
        return "ROOM"
    return "UNKNOWN"


def _submitter_from_provenance(prov):
    source_ref = prov.get("source_ref")
    prefix = "agent-report://"
    if (prov.get("source_type") == "AGENT_REPORT"
            and isinstance(source_ref, str)
            and source_ref.startswith(prefix)):
        identity, sep, report_id = source_ref[len(prefix):].partition("/")
        if identity and sep and report_id:
            return identity
    return None


def _parse_claim_headers(claim):
    """Extract read-only derived observation/applicability headers from claim."""
    observation = {}
    applicability = {}
    if not isinstance(claim, str) or not claim:
        return observation, applicability
    for line in claim.splitlines()[:32]:
        key, sep, raw_value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = raw_value.strip()
        if not value or value == "null":
            parsed = None
        else:
            parsed = value
        if key in _CLAIM_OBSERVATION_KEYS:
            observation[_CLAIM_OBSERVATION_KEYS[key]] = parsed
        elif key in _CLAIM_APPLICABILITY_KEYS:
            applicability[_CLAIM_APPLICABILITY_KEYS[key]] = parsed
    return observation, applicability


def relation_visible(canon, relation, allowed_rooms):
    """An invisible endpoint or source must not change another room's answer."""
    if not relation.get("provenance_refs"):
        return False
    for key in ("from_entity_id", "to_entity_id"):
        entity = canon.get_entity(relation.get(key)) or {}
        if (entity.get("room_id") or entity.get("room_scope")) not in allowed_rooms:
            return False
        if entity.get("memory_id") and entity.get("sensitivity_class") not in ("PUBLIC", "INTERNAL"):
            return False
    return all((canon.get_entity(pid) or {}).get("room_scope") in allowed_rooms
               for pid in relation.get("provenance_refs") or ())


def _relation_provenance_verified(canon, relation, allowed_rooms=None):
    refs = sorted(set(relation.get("provenance_refs") or ()))
    if not refs:
        return False
    for prov_id in refs:
        prov = canon.get_entity(prov_id)
        if not isinstance(prov, dict):
            continue
        if allowed_rooms is not None and prov.get("room_scope") not in allowed_rooms:
            continue
        if (prov.get("verification_status") == "VERIFIED"
                and prov.get("authority_level") not in SYNTHETIC_AUTHORITY_LEVELS):
            return True
    return False


class EpistemicIndex:
    """Single-pass relation index for O(1) per-entity epistemic lookups."""

    def __init__(self, canon, *, allowed_rooms=None):
        self._canon = canon
        self._allowed_rooms = (
            frozenset(allowed_rooms) if allowed_rooms is not None else None
        )
        self.contradicts_by_entity = defaultdict(list)
        self.superseded_by_entity = defaultdict(list)
        self.supersedes_by_entity = defaultdict(list)
        self.invalidated_by_entity = defaultdict(list)
        self.validated_by_entity = defaultdict(list)
        self.active_contradiction_relations = []
        self.visible_relation_ids = set()
        self._build()

    @classmethod
    def from_canonical(cls, canon, *, allowed_rooms=None):
        return cls(canon, allowed_rooms=allowed_rooms)

    def _build(self):
        relations = sorted(
            self._canon.entities_by_type("RELATION"),
            key=lambda rel: rel.get("relation_id") or "",
        )
        for rel in relations:
            if rel.get("status") != "ACTIVE":
                continue
            if self._allowed_rooms is not None and not relation_visible(self._canon, rel, self._allowed_rooms):
                continue
            rtype = rel.get("relation_type")
            rel_id = rel.get("relation_id")
            self.visible_relation_ids.add(rel_id)
            from_id = rel.get("from_entity_id")
            from_type = rel.get("from_entity_type")
            to_id = rel.get("to_entity_id")
            to_type = rel.get("to_entity_type")
            prov_refs = sorted(set(rel.get("provenance_refs") or ()))
            prov_verified = _relation_provenance_verified(
                self._canon, rel, self._allowed_rooms)

            if rtype == "CONTRADICTS":
                self.active_contradiction_relations.append({
                    "relation_id": rel_id,
                    "from_entity_id": from_id,
                    "from_entity_type": from_type,
                    "to_entity_id": to_id,
                    "to_entity_type": to_type,
                    "relation_provenance_verified": prov_verified,
                    "provenance_refs": prov_refs,
                })
                if from_id and to_id:
                    self.contradicts_by_entity[from_id].append({
                        "relation_id": rel_id,
                        "counterpart_entity_id": to_id,
                        "counterpart_entity_type": to_type,
                        "relation_provenance_verified": prov_verified,
                        "provenance_refs": prov_refs,
                    })
                    self.contradicts_by_entity[to_id].append({
                        "relation_id": rel_id,
                        "counterpart_entity_id": from_id,
                        "counterpart_entity_type": from_type,
                        "relation_provenance_verified": prov_verified,
                        "provenance_refs": prov_refs,
                    })
            elif rtype == "SUPERSEDES":
                # Direction in Canonical v0.1 is strictly new -> old.
                if to_id and from_id:
                    self.superseded_by_entity[to_id].append({
                        "relation_id": rel_id,
                        "successor_entity_id": from_id,
                        "successor_entity_type": from_type,
                        "relation_provenance_verified": prov_verified,
                        "provenance_refs": prov_refs,
                    })
                    self.supersedes_by_entity[from_id].append({
                        "relation_id": rel_id,
                        "target_entity_id": to_id,
                        "target_entity_type": to_type,
                        "relation_provenance_verified": prov_verified,
                        "provenance_refs": prov_refs,
                    })
            elif rtype == "INVALIDATES" and to_id and from_id:
                self.invalidated_by_entity[to_id].append({
                    "relation_id": rel_id,
                    "source_entity_id": from_id,
                    "source_entity_type": from_type,
                    "relation_provenance_verified": prov_verified,
                    "provenance_refs": prov_refs,
                })
            elif rtype == "VALIDATES" and to_id and from_id:
                self.validated_by_entity[to_id].append({
                    "relation_id": rel_id,
                    "source_entity_id": from_id,
                    "source_entity_type": from_type,
                    "relation_provenance_verified": prov_verified,
                    "provenance_refs": prov_refs,
                })

    def assess_entity(self, entity):
        """Produce deterministic EMH_EPISTEMIC_ASSESSMENT_V1 for one entity."""
        eid = entity_id_of(entity)
        etype = entity_type_of(entity)
        evidence = self._assess_evidence(entity)
        conflicts = self._assess_conflicts(eid, entity)
        applicability = self._assess_applicability(entity, etype, conflicts)
        required_checks = self._required_checks(
            eid, etype, entity, evidence, applicability, conflicts)
        conclusion_readiness = self._conclusion_readiness(
            conflicts, applicability, required_checks)
        return {
            "assessment_version": EPISTEMIC_ASSESSMENT_VERSION,
            "is_derived_assessment": True,
            "canonical_mutation": "NONE",
            "entity_id": eid,
            "entity_type": etype,
            "conclusion_readiness": conclusion_readiness,
            "evidence_qualification": evidence,
            "applicability": applicability,
            "conflicts": conflicts,
            "required_checks": required_checks,
        }

    def _assess_evidence(self, entity):
        raw_refs = sorted(set(
            list(entity.get("provenance_refs") or ())
            + list(entity.get("evidence_refs") or ())
        ))
        resolved = []
        unresolved_refs = []
        for ref in raw_refs:
            prov = self._canon.get_entity(ref)
            if isinstance(prov, dict) and entity_type_of(prov) == "PROVENANCE":
                resolved.append(prov)
            else:
                unresolved_refs.append(ref)

        authority_levels = sorted({
            p.get("authority_level") for p in resolved if p.get("authority_level")
        })
        claim_domains = sorted({
            p.get("claim_domain") for p in resolved if p.get("claim_domain")
        })
        source_types = sorted({
            p.get("source_type") for p in resolved if p.get("source_type")
        })
        verification_statuses = sorted({
            p.get("verification_status") for p in resolved
            if p.get("verification_status")
        })
        submitters = sorted({
            s for s in (_submitter_from_provenance(p) for p in resolved) if s
        })

        synthetic_count = 0
        verified_count = 0
        unverified_count = 0
        partial_count = 0
        failed_count = 0
        for prov in resolved:
            is_synth = (
                prov.get("verification_status") == "SYNTHETIC"
                or prov.get("authority_level") in SYNTHETIC_AUTHORITY_LEVELS
                or prov.get("source_type") == "SYNTHETIC_FIXTURE"
            )
            if is_synth:
                synthetic_count += 1
                continue
            vstat = prov.get("verification_status")
            if vstat == "VERIFIED":
                verified_count += 1
            elif vstat == "PARTIAL":
                partial_count += 1
            elif vstat == "FAILED":
                failed_count += 1
            else:
                unverified_count += 1

        if not resolved:
            verification_summary = "NO_PROVENANCE"
        elif synthetic_count == len(resolved):
            verification_summary = "SYNTHETIC_ONLY"
        elif failed_count > 0 and verified_count == 0:
            verification_summary = "FAILED"
        elif verified_count > 0 and failed_count == 0 and unverified_count == 0 and partial_count == 0:
            verification_summary = "VERIFIED"
        elif verified_count > 0 or partial_count > 0:
            verification_summary = "PARTIAL"
        else:
            verification_summary = "UNVERIFIED"

        non_synthetic_authorities = [
            a for a in authority_levels if a not in SYNTHETIC_AUTHORITY_LEVELS
        ]
        has_primary_or_ruling = any(
            a in PRIMARY_AUTHORITY_LEVELS for a in non_synthetic_authorities
        )
        return {
            "authority_comparison_rule": AUTHORITY_COMPARISON_RULE,
            "verification_summary": verification_summary,
            "has_verified_evidence": verified_count > 0,
            "has_primary_or_ruling_evidence": has_primary_or_ruling,
            "authority_levels": authority_levels,
            "claim_domains": claim_domains,
            "source_types": source_types,
            "verification_statuses": verification_statuses,
            "submitters": submitters,
            "provenance_ids": [p["provenance_id"] for p in resolved],
            "unresolved_provenance_refs": unresolved_refs,
            "counts": {
                "total_resolved": len(resolved),
                "verified": verified_count,
                "unverified": unverified_count,
                "partial": partial_count,
                "failed": failed_count,
                "synthetic": synthetic_count,
                "unresolved": len(unresolved_refs),
            },
        }

    def _assess_conflicts(self, eid, entity):
        contradictions = list(self.contradicts_by_entity.get(eid) or ())
        superseded_by = list(self.superseded_by_entity.get(eid) or ())
        supersedes = list(self.supersedes_by_entity.get(eid) or ())
        invalidated_by = list(self.invalidated_by_entity.get(eid) or ())
        validated_by = list(self.validated_by_entity.get(eid) or ())

        lifecycle_status = entity.get("status") or entity.get("decision_status")
        is_disputed = bool(contradictions) or lifecycle_status == "DISPUTED"
        return {
            "conflict_status": "DISPUTED" if is_disputed else "NONE",
            "auto_winner_selected": False,
            "contradictions": contradictions,
            "superseded_by": superseded_by,
            "supersedes": supersedes,
            "invalidated_by": invalidated_by,
            "validated_by": validated_by,
        }

    def _assess_applicability(self, entity, etype, conflicts):
        room_id = entity.get("room_id")
        room = self._canon.get_entity(room_id) if room_id else None
        room_type = room.get("room_type") if isinstance(room, dict) else None
        room_status = room.get("status") if isinstance(room, dict) else None
        authority_scope = entity.get("authority_scope")
        lifecycle_status = entity.get("status") or entity.get("decision_status")
        freshness_status = entity.get("freshness_status")

        if etype == "MEMORY":
            temporal = {
                "observed_at": entity.get("observed_at"),
                "valid_from": entity.get("valid_from"),
                "valid_to": entity.get("valid_to"),
                "last_verified_at": entity.get("last_verified_at"),
                "stale_since": entity.get("stale_since"),
            }
            obs_header, app_header = _parse_claim_headers(entity.get("claim"))
        elif etype == "DECISION":
            temporal = {
                "decided_at": entity.get("decided_at"),
                "effective_from": entity.get("effective_from"),
                "effective_to": entity.get("effective_to"),
                "reviewed_at": entity.get("reviewed_at"),
            }
            obs_header, app_header = {}, {}
        elif etype == "INCIDENT":
            temporal = {
                "started_at": entity.get("started_at"),
                "detected_at": entity.get("detected_at"),
                "resolved_at": entity.get("resolved_at"),
            }
            obs_header, app_header = {}, {}
        else:
            temporal = {}
            obs_header, app_header = {}, {}

        ext = entity.get("extensions") or {}
        if isinstance(ext.get("applicability"), dict):
            for k, v in ext["applicability"].items():
                if k not in app_header:
                    app_header[k] = v

        has_observation_target = bool(obs_header.get("target"))
        has_declared_applicability = any(
            app_header.get(k) is not None
            for k in ("scope", "applies_to_environment", "applies_to_version",
                      "valid_from", "valid_to")
        )
        is_superseded = (
            bool(conflicts["superseded_by"])
            or bool(conflicts["invalidated_by"])
            or (etype == "MEMORY" and lifecycle_status in _NON_CURRENT_MEMORY_STATUSES)
            or (etype == "DECISION" and lifecycle_status in _NON_CURRENT_DECISION_STATUSES)
        )

        if conflicts["conflict_status"] == "DISPUTED":
            status = "DISPUTED"
        elif is_superseded:
            status = "SUPERSEDED"
        elif freshness_status == "STALE" or temporal.get("stale_since"):
            status = "STALE"
        elif room_status in _INACTIVE_ROOM_STATUSES:
            status = "ROOM_INACTIVE"
        elif freshness_status in ("NEEDS_REVERIFY", "UNKNOWN"):
            status = "NEEDS_REVERIFY"
        elif etype == "MEMORY":
            if (authority_scope == "GLOBAL"
                    or has_observation_target
                    or has_declared_applicability
                    or temporal.get("valid_from") is not None):
                status = "BOUNDED_CURRENT"
            else:
                status = "UNSCOPED_CURRENT"
        elif etype in ("DECISION", "INCIDENT"):
            status = "BOUNDED_CURRENT"
        else:
            status = "UNKNOWN"

        return {
            "applicability_status": status,
            "authority_scope": authority_scope,
            "room_id": room_id,
            "room_type": room_type,
            "room_status": room_status,
            "lifecycle_status": lifecycle_status,
            "freshness_status": freshness_status,
            "temporal": temporal,
            "observation_binding": obs_header or None,
            "declared_applicability": app_header or None,
            "has_observation_target": has_observation_target,
            "has_declared_applicability": has_declared_applicability,
        }

    def _required_checks(self, eid, etype, entity, evidence, applicability, conflicts):
        checks = []

        def add(check_code, reason_code, what_to_check, suggested_action):
            checks.append({
                "check_code": check_code,
                "reason_code": reason_code,
                "what_to_check": what_to_check,
                "suggested_action": suggested_action,
                "can_auto_resolve": False,
            })

        # 1. Conflicts (highest priority; never auto-resolved)
        if conflicts["contradictions"]:
            counterparts = ", ".join(
                "%s (%s)" % (c["counterpart_entity_id"], c["relation_id"])
                for c in conflicts["contradictions"]
            )
            add(
                "RESOLVE_CONTRADICTION",
                "ACTIVE_CONTRADICTS_RELATION",
                "Active CONTRADICTS relation(s) with %s; compare provenance, "
                "claim_domain, and applicability scope of both claims before "
                "concluding, then record an explicit SUPERSEDES relation or "
                "Owner ruling." % counterparts,
                "emh_inspect(kind='epistemic', identifier=<counterpart_id>) "
                "and emh_relation_work",
            )
        elif conflicts["conflict_status"] == "DISPUTED":
            add(
                "RESOLVE_CONTRADICTION",
                "ENTITY_DISPUTED_STATUS",
                "Entity %s is marked DISPUTED without an auto-selected winner; "
                "inspect conflicting evidence and obtain explicit resolution."
                % eid,
                "emh_inspect(kind='relations') and emh_recall(intent='PROVENANCE')",
            )

        # 2. Supersession / Invalidation
        if conflicts["superseded_by"]:
            successors = ", ".join(
                "%s (%s)" % (s["successor_entity_id"], s["relation_id"])
                for s in conflicts["superseded_by"]
            )
            add(
                "CHECK_SUPERSEDING_SUCCESSOR",
                "ACTIVE_SUPERSEDES_RELATION",
                "Entity %s is superseded by %s; inspect the superseding entity "
                "instead of treating this record as current truth."
                % (eid, successors),
                "emh_inspect(kind='epistemic', identifier=<successor_id>)",
            )
        elif applicability["applicability_status"] == "SUPERSEDED":
            add(
                "CHECK_SUPERSEDING_SUCCESSOR",
                "ENTITY_NON_CURRENT_STATUS",
                "Entity %s has non-current lifecycle status %s; check newer "
                "active records in this project before relying on it."
                % (eid, applicability["lifecycle_status"]),
                "emh_recall(intent='HISTORY')",
            )

        if conflicts["invalidated_by"]:
            sources = ", ".join(
                "%s (%s)" % (i["source_entity_id"], i["relation_id"])
                for i in conflicts["invalidated_by"]
            )
            add(
                "CHECK_INVALIDATING_EVIDENCE",
                "ACTIVE_INVALIDATES_RELATION",
                "Entity %s is invalidated by %s; inspect the invalidating "
                "record before using this conclusion." % (eid, sources),
                "emh_inspect(kind='relations')",
            )

        # 3. Evidence qualification
        vsummary = evidence["verification_summary"]
        if vsummary == "NO_PROVENANCE":
            add(
                "ATTACH_OR_VERIFY_PROVENANCE",
                "NO_PROVENANCE",
                "Entity %s has no resolvable Canonical Provenance; verify the "
                "primary source before relying on this conclusion." % eid,
                "emh_recall(intent='PROVENANCE')",
            )
        elif vsummary == "SYNTHETIC_ONLY":
            add(
                "CONFIRM_SYNTHETIC_NON_PRODUCTION",
                "SYNTHETIC_PROVENANCE_ONLY",
                "Entity %s is backed only by SYNTHETIC fixture provenance "
                "(absolute authority floor); do not treat as production truth."
                % eid,
                "Verify against live production runtime or Git evidence",
            )
        elif vsummary == "FAILED":
            add(
                "REVERIFY_FAILED_EVIDENCE",
                "FAILED_PROVENANCE",
                "Attached provenance for %s has verification_status=FAILED; "
                "re-run primary verification before drawing conclusions." % eid,
                "emh_recall(intent='PROVENANCE')",
            )
        elif vsummary == "UNVERIFIED":
            add(
                "VERIFY_PROVENANCE_EVIDENCE",
                "UNVERIFIED_PROVENANCE_ONLY",
                "All attached provenance for %s is UNVERIFIED (%s); verify "
                "against primary code, test, or runtime evidence before "
                "treating as confirmed truth."
                % (eid, ", ".join(evidence["source_types"]) or "UNKNOWN"),
                "Inspect primary artifact/runtime or emh_recall(intent='PROVENANCE')",
            )
        elif vsummary == "PARTIAL":
            add(
                "VERIFY_PROVENANCE_EVIDENCE",
                "PARTIAL_PROVENANCE_VERIFICATION",
                "Provenance for %s is only partially verified; check the "
                "unverified/partial provenance records before generalizing."
                % eid,
                "emh_recall(intent='PROVENANCE')",
            )

        if evidence["unresolved_provenance_refs"]:
            add(
                "ATTACH_OR_VERIFY_PROVENANCE",
                "UNRESOLVED_PROVENANCE_REF",
                "Entity %s references unresolved provenance ID(s): %s."
                % (eid, ", ".join(evidence["unresolved_provenance_refs"])),
                "emh_health and emh_inspect(kind='authority')",
            )

        if (vsummary not in ("NO_PROVENANCE", "SYNTHETIC_ONLY")
                and not evidence["has_primary_or_ruling_evidence"]
                and etype == "MEMORY"
                and entity.get("memory_type") != "POLICY"):
            add(
                "VERIFY_SECONDARY_REPORT",
                "SECONDARY_AUTHORITY_ONLY",
                "Evidence for %s comes only from secondary authority (%s / %s), "
                "not OPERATIONAL_PRIMARY or AUTHORITATIVE_RULING; corroborate "
                "with direct machine evidence or Owner ruling."
                % (
                    eid,
                    ", ".join(evidence["authority_levels"]) or "UNKNOWN",
                    ", ".join(evidence["claim_domains"]) or "UNKNOWN",
                ),
                "Verify primary machine evidence or request Owner ruling",
            )

        # 4. Applicability & freshness
        freshness = applicability["freshness_status"]
        if freshness == "STALE":
            add(
                "REVERIFY_FRESHNESS",
                "FRESHNESS_STALE",
                "Entity %s has freshness_status=STALE; re-verify current host, "
                "code, or runtime state before assuming it still holds." % eid,
                "Verify live target state and submit updated Receipt",
            )
        elif freshness == "NEEDS_REVERIFY":
            add(
                "REVERIFY_FRESHNESS",
                "FRESHNESS_NEEDS_REVERIFY",
                "Entity %s has freshness_status=NEEDS_REVERIFY; confirm whether "
                "the conclusion still applies to the current revision." % eid,
                "Verify live target state and submit updated Receipt",
            )
        elif freshness == "UNKNOWN" and etype == "MEMORY":
            add(
                "REVERIFY_FRESHNESS",
                "FRESHNESS_UNKNOWN",
                "Entity %s has freshness_status=UNKNOWN (unconfirmed currentness); "
                "check observed_at and verify current target state before "
                "treating as current." % eid,
                "Check observed_at and live target state",
            )

        if (etype == "MEMORY"
                and entity.get("memory_type") in ("FACT", "EVENT")
                and applicability["authority_scope"] != "GLOBAL"
                and not applicability["has_observation_target"]
                and not applicability["has_declared_applicability"]):
            add(
                "CONFIRM_TARGET_APPLICABILITY",
                "OBSERVATION_TARGET_UNSPECIFIED",
                "Entity %s has no explicit observation_target or declared "
                "applicability scope; verify which host, commit, or runtime "
                "generation it applies to before generalizing." % eid,
                "Inspect original Receipt via emh_inspect(kind='exact_lookup')",
            )

        if applicability["room_status"] in _INACTIVE_ROOM_STATUSES:
            add(
                "CHECK_CLOSED_OR_ARCHIVED_ROOM",
                "ROOM_NOT_ACTIVE",
                "Entity %s resides in %s room %s; confirm whether its scope "
                "has been superseded in the active project room."
                % (eid, applicability["room_status"], applicability["room_id"]),
                "emh_project_context and emh_recall(intent='CURRENT_CONTEXT')",
            )

        checks.sort(key=lambda item: (item["check_code"], item["reason_code"]))
        return checks

    @staticmethod
    def _conclusion_readiness(conflicts, applicability, required_checks):
        if conflicts["conflict_status"] == "DISPUTED":
            return "DISPUTED_CONFLICT"
        if applicability["applicability_status"] == "SUPERSEDED":
            return "SUPERSEDED_OR_INVALIDATED"
        if required_checks:
            return "EVIDENCE_INSUFFICIENT"
        return "ESTABLISHED"


def causal_gap_required_checks(missing_elements):
    """Turn WHY missing_chain_elements into explicit, actionable checks."""
    checks = []
    for element in sorted(set(missing_elements or ())):
        spec = _CAUSAL_MISSING_CHECKS.get(element)
        if spec is None:
            continue
        check_code, what_to_check, suggested_action = spec
        checks.append({
            "check_code": check_code,
            "reason_code": "MISSING_%s" % element,
            "what_to_check": what_to_check,
            "suggested_action": suggested_action,
            "can_auto_resolve": False,
        })
    return checks


def compact_epistemic_for_wire(assessment):
    """Bounded, secret-free epistemic summary for EMH_MODEL_VISIBLE_RECALL_VIEW_V1."""
    if not isinstance(assessment, dict):
        return None
    ev = assessment.get("evidence_qualification") or {}
    app = assessment.get("applicability") or {}
    conf = assessment.get("conflicts") or {}
    checks = assessment.get("required_checks") or []
    compact = {
        "conclusion_readiness": assessment.get("conclusion_readiness"),
        "verification": ev.get("verification_summary"),
        "authority_levels": list(ev.get("authority_levels") or ())[:4],
        "claim_domains": list(ev.get("claim_domains") or ())[:4],
        "applicability_status": app.get("applicability_status"),
        "conflict_status": conf.get("conflict_status"),
        "required_check_codes": sorted({
            c.get("check_code") for c in checks
            if isinstance(c, dict) and c.get("check_code")
        })[:6],
    }
    contradicted_by = sorted({
        c.get("counterpart_entity_id")
        for c in (conf.get("contradictions") or ())
        if isinstance(c, dict) and c.get("counterpart_entity_id")
    })[:4]
    if contradicted_by:
        compact["contradicted_by"] = contradicted_by
    superseded_by = sorted({
        s.get("successor_entity_id")
        for s in (conf.get("superseded_by") or ())
        if isinstance(s, dict) and s.get("successor_entity_id")
    })[:4]
    if superseded_by:
        compact["superseded_by"] = superseded_by
    return compact


def summarize_epistemic_assessments(assessments):
    """Summarize epistemic status across a set of assessed entities."""
    disputed_ids = []
    superseded_ids = []
    established_count = 0
    insufficient_count = 0
    unverified_only_count = 0
    freshness_unknown_count = 0
    check_counts = defaultdict(int)

    for item in assessments:
        if not isinstance(item, dict):
            continue
        eid = item.get("entity_id")
        readiness = item.get("conclusion_readiness")
        if readiness == "DISPUTED_CONFLICT":
            if eid:
                disputed_ids.append(eid)
        elif readiness == "SUPERSEDED_OR_INVALIDATED":
            if eid:
                superseded_ids.append(eid)
        elif readiness == "ESTABLISHED":
            established_count += 1
        else:
            insufficient_count += 1

        ev = item.get("evidence_qualification") or {}
        if ev.get("verification_summary") in ("UNVERIFIED", "NO_PROVENANCE"):
            unverified_only_count += 1
        app = item.get("applicability") or {}
        if app.get("freshness_status") in ("UNKNOWN", "NEEDS_REVERIFY", "STALE"):
            freshness_unknown_count += 1
        for check in item.get("required_checks") or ():
            code = check.get("check_code") if isinstance(check, dict) else None
            if code:
                check_counts[code] += 1

    return {
        "assessment_version": EPISTEMIC_ASSESSMENT_VERSION,
        "assessed_count": len(assessments),
        "established_count": established_count,
        "evidence_insufficient_count": insufficient_count,
        "disputed_entity_ids": sorted(set(disputed_ids)),
        "superseded_entity_ids": sorted(set(superseded_ids)),
        "unverified_or_missing_provenance_count": unverified_only_count,
        "freshness_needs_attention_count": freshness_unknown_count,
        "required_check_counts": dict(sorted(check_counts.items())),
        "auto_winner_selected": False,
    }


def inspect_project_epistemic(canon, *, allowed_rooms, project_id,
                              identifier=None, limit=50):
    """Read-only project-scoped or entity-scoped epistemic inspection."""
    allowed = set(allowed_rooms)
    index = EpistemicIndex.from_canonical(canon, allowed_rooms=allowed)

    if identifier:
        entity = canon.get_entity(identifier)
        if not isinstance(entity, dict):
            return None
        etype = entity_type_of(entity)
        if etype not in ("MEMORY", "DECISION", "INCIDENT"):
            return None
        if entity.get("room_id") not in allowed:
            return None
        assessment = index.assess_entity(entity)
        return {
            "assessment_version": EPISTEMIC_ASSESSMENT_VERSION,
            "project_id": project_id,
            "scope": "ENTITY",
            "canonical_revision": canon.canonical_revision(),
            "assessment": assessment,
        }

    scoped_entities = []
    for etype in ("DECISION", "INCIDENT", "MEMORY"):
        for entity in canon.entities_by_type(etype):
            if entity.get("room_id") in allowed:
                scoped_entities.append(entity)
    scoped_entities.sort(key=lambda e: entity_id_of(e) or "")

    assessments = [index.assess_entity(e) for e in scoped_entities]
    summary = summarize_epistemic_assessments(assessments)
    disputed_items = [
        a for a in assessments if a["conclusion_readiness"] == "DISPUTED_CONFLICT"
    ][:limit]
    attention_items = [
        {
            "entity_id": a["entity_id"],
            "entity_type": a["entity_type"],
            "conclusion_readiness": a["conclusion_readiness"],
            "verification_summary": a["evidence_qualification"]["verification_summary"],
            "applicability_status": a["applicability"]["applicability_status"],
            "conflict_status": a["conflicts"]["conflict_status"],
            "required_check_codes": [
                c["check_code"] for c in a["required_checks"]
            ],
        }
        for a in assessments
        if a["conclusion_readiness"] != "ESTABLISHED"
    ][:limit]

    return {
        "assessment_version": EPISTEMIC_ASSESSMENT_VERSION,
        "project_id": project_id,
        "scope": "PROJECT_SUMMARY",
        "canonical_revision": canon.canonical_revision(),
        "summary": summary,
        "active_contradictions": index.active_contradiction_relations[:limit],
        "disputed_assessments": disputed_items,
        "attention_items": attention_items,
        "auto_winner_selected": False,
    }
