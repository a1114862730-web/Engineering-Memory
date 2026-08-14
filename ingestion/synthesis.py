"""Deterministic Package-2 synthesis from attributed engineering materials."""
import json
import re
from dataclasses import dataclass

from runtime.jcs import canonical_json, jcs_sha256_hex

HANDOFF_FIELDS = (
    "what_happened", "current_state", "completed", "decisions", "why",
    "evidence_refs", "friction_and_adaptation", "superseded", "constraints",
    "unresolved", "next_route",
)
_ALIASES = {
    "what happened": "what_happened", "what_happened": "what_happened",
    "current state": "current_state", "current_state": "current_state",
    "completed": "completed", "decisions": "decisions", "why": "why",
    "evidence refs": "evidence_refs", "evidence_refs": "evidence_refs",
    "friction and adaptation": "friction_and_adaptation",
    "friction_and_adaptation": "friction_and_adaptation",
    "superseded": "superseded", "constraints": "constraints",
    "unresolved": "unresolved", "next route": "next_route",
    "next_route": "next_route",
}
_LABELS = {
    "what_happened": "What happened", "current_state": "Current state",
    "completed": "Completed", "decisions": "Decisions", "why": "Why",
    "evidence_refs": "Verification evidence",
    "friction_and_adaptation": "Friction and adaptation",
    "superseded": "Superseded references", "constraints": "Constraints",
    "unresolved": "Unresolved", "next_route": "Next route",
}
MAX_SYNTHESIS_CLAIM_CHARS = 16000


class SynthesisError(ValueError):
    """Safe deterministic synthesis failure."""


@dataclass
class SynthesisResult:
    claim: str
    metadata: dict
    material_set_digest: str


def _values(value):
    if value is None:
        return []
    if isinstance(value, list):
        out = []
        for item in value:
            out.extend(_values(item))
        return out
    if isinstance(value, dict):
        return [canonical_json(value)]
    text = str(value).strip()
    return [text] if text else []


def _parse_json(text):
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    found = {}
    assignments = {}
    for key, item in value.items():
        normalized = _ALIASES.get(str(key).strip().lower())
        if normalized:
            found.setdefault(normalized, []).extend(_values(item))
        elif str(key).strip().lower() == "assignments" and isinstance(item, dict):
            for assignment_key, assignment_value in item.items():
                values = _values(assignment_value)
                if values:
                    assignments[str(assignment_key).strip().lower()] = values
    if not found and not assignments:
        return None
    return found, assignments


def _parse_markdown(text):
    found = {}
    current = None
    for line in text.splitlines():
        heading = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", line)
        if heading:
            current = _ALIASES.get(heading.group(1).strip().lower())
            continue
        if current is None:
            continue
        value = re.sub(r"^\s*[-*+]\s+", "", line).strip()
        if value:
            found.setdefault(current, []).append(value)
    return found or None


class MemorySynthesizer:
    """Reconcile explicit material statements without causal invention."""

    def synthesize(self, materials, *, explicit_claim=None):
        if not materials:
            raise SynthesisError("NO_ACCEPTED_MATERIAL")
        ordered = sorted(materials, key=lambda item: (
            item.source_content_hash, item.source_ref,
            item.source_revision or ""))
        material_identity = [{
            "source_type": item.source_type,
            "source_ref": item.source_ref,
            "source_revision": item.source_revision,
            "source_content_hash": item.source_content_hash,
        } for item in ordered]
        material_set_digest = jcs_sha256_hex(material_identity)
        if explicit_claim is not None:
            claim = explicit_claim.strip()
            if not claim:
                raise SynthesisError("EXPLICIT_CLAIM_EMPTY")
            return SynthesisResult(
                claim=claim,
                material_set_digest=material_set_digest,
                metadata={
                    "synthesis_contract_version": "EMH_MEMORY_SYNTHESIS_V1",
                    "mode": "EXPLICIT_CLAIM",
                    "sources": material_identity,
                    "conflicts": [], "evidence_gaps": [],
                    "causality_inferred": False,
                })

        statements = {field: [] for field in HANDOFF_FIELDS}
        observations = []
        assignment_values = {}
        for item in ordered:
            try:
                text = item.exact_source_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SynthesisError("UNSUPPORTED_SOURCE_ENCODING") from exc
            parsed_json = _parse_json(text)
            if parsed_json is not None:
                parsed, structured_assignments = parsed_json
            else:
                parsed = _parse_markdown(text)
                structured_assignments = {}
            if parsed or structured_assignments:
                for field, values in parsed.items():
                    for value in values:
                        statements[field].append({
                            "value": value, "source_ref": item.source_ref,
                            "source_revision": item.source_revision,
                            "source_content_hash": item.source_content_hash})
                for key, values in structured_assignments.items():
                    for value in values:
                        assignment_values.setdefault(key, []).append({
                            "value": value, "source_ref": item.source_ref,
                            "source_revision": item.source_revision,
                            "source_content_hash": item.source_content_hash})
            else:
                compact = " ".join(line.strip() for line in text.splitlines()
                                   if line.strip())
                if compact:
                    observations.append({
                        "value": compact, "source_ref": item.source_ref,
                        "source_revision": item.source_revision,
                        "source_content_hash": item.source_content_hash})

        conflicts = []
        for field in HANDOFF_FIELDS:
            alternatives = _field_alternatives(statements[field])
            if len(alternatives) > 1:
                conflicts.append({"field": field,
                                  "alternatives": alternatives})
        for key, entries in sorted(assignment_values.items()):
            alternatives = _value_alternatives(entries)
            if len(alternatives) > 1:
                conflicts.append({"field": "assignment:%s" % key,
                                  "alternatives": alternatives})

        conflicting_fields = {item["field"] for item in conflicts}
        evidence_gaps = []
        lines = []
        for field in HANDOFF_FIELDS:
            entries = statements[field]
            if not entries:
                continue
            if field in conflicting_fields:
                lines.append("%s: EVIDENCE_GAP (conflicting attributed sources)"
                             % _LABELS[field])
                evidence_gaps.append("conflicting_%s" % field)
                continue
            values = []
            for entry in entries:
                if entry["value"] not in values:
                    values.append(entry["value"])
            if len(values) == 1:
                lines.append("%s: %s" % (_LABELS[field], values[0]))
            else:
                lines.append("%s:\n%s" % (
                    _LABELS[field],
                    "\n".join("- %s" % value for value in values)))
        if observations:
            values = []
            for entry in observations:
                if entry["value"] not in values:
                    values.append(entry["value"])
            if len(values) == 1:
                lines.append("Attributed observations: %s" % values[0])
            else:
                lines.append("Attributed observations:\n%s" %
                             "\n".join("- %s" % value for value in values))
        for conflict in conflicts:
            if conflict["field"].startswith("assignment:"):
                lines.append("Structured %s: EVIDENCE_GAP (conflicting "
                             "attributed sources)" % conflict["field"])
                evidence_gaps.append("conflicting_%s" % conflict["field"])
        if not statements["current_state"]:
            evidence_gaps.append("current_state_not_explicit")
            lines.append("Current state: EVIDENCE_GAP (not explicitly supplied)")
        if not statements["why"]:
            evidence_gaps.append("causality_not_explicit")
        if not lines:
            raise SynthesisError("NO_SYNTHESIZABLE_STATEMENT")
        claim = "\n".join(lines)
        if len(claim) > MAX_SYNTHESIS_CLAIM_CHARS:
            raise SynthesisError("SYNTHESIS_OUTPUT_OVERSIZE")
        metadata = {
            "synthesis_contract_version": "EMH_MEMORY_SYNTHESIS_V1",
            "mode": "DETERMINISTIC_RECONCILIATION",
            "sources": material_identity,
            "statements": statements,
            "observations": observations,
            "conflicts": conflicts,
            "evidence_gaps": sorted(set(evidence_gaps)),
            "causality_inferred": False,
        }
        return SynthesisResult(claim=claim, metadata=metadata,
                               material_set_digest=material_set_digest)


def _entry_provenance(entry):
    return {
        "source_ref": entry["source_ref"],
        "source_revision": entry.get("source_revision"),
        "source_content_hash": entry["source_content_hash"],
    }


def _value_alternatives(entries):
    grouped = {}
    for entry in entries:
        grouped.setdefault(entry["value"], []).append(_entry_provenance(entry))
    return [{
        "value": value,
        "sources": sorted({item["source_ref"] for item in provenance}),
        "provenance": sorted(provenance, key=lambda item: (
            item["source_ref"], item.get("source_revision") or "",
            item["source_content_hash"])),
    } for value, provenance in sorted(grouped.items())]


def _field_alternatives(entries):
    """Group each source's full field value list before comparing alternatives."""
    by_source = {}
    for entry in entries:
        identity = (entry["source_ref"], entry.get("source_revision"),
                    entry["source_content_hash"])
        values = by_source.setdefault(identity, [])
        if entry["value"] not in values:
            values.append(entry["value"])
    grouped = {}
    for identity, values in by_source.items():
        value = values[0] if len(values) == 1 else list(values)
        key = canonical_json(value)
        grouped.setdefault(key, {"value": value, "provenance": []})[
            "provenance"].append({
                "source_ref": identity[0], "source_revision": identity[1],
                "source_content_hash": identity[2]})
    alternatives = []
    for key in sorted(grouped):
        alternative = grouped[key]
        provenance = sorted(alternative["provenance"], key=lambda item: (
            item["source_ref"], item.get("source_revision") or "",
            item["source_content_hash"]))
        alternatives.append({
            "value": alternative["value"],
            "sources": [item["source_ref"] for item in provenance],
            "provenance": provenance,
        })
    return alternatives
