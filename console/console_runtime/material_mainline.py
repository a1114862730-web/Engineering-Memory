"""Post-hoc Material Intake -> Synthesis -> Candidate orchestration."""
from runtime.jcs import jcs_sha256_hex

from ingestion.batch import MaterialBatchDriver
from ingestion.receipt import save_envelope
from ingestion.sensitivity import (SEMANTIC_INVALID_INPUT,
                                   SEMANTIC_SECRET_BLOCKED,
                                   inspect_semantic_content)
from ingestion.synthesis import MemorySynthesizer, SynthesisError

from .candidate_store import evidence_from_envelope
from .write_loop import (WriteLoop, WriteLoopError, build_normalize_params)

_SOURCE_PRIORITY = {"CHAT_RECORD": 0, "AGENT_REPORT": 1, "DOCUMENT": 2,
                    "TEST_RESULT": 3, "GIT_COMMIT": 4, "GIT_FILE": 5}


def _safe_reason(exc):
    message = str(exc)
    for code in ("SECRET_BLOCKED", "ROOM_ADMISSION_DENIED",
                 "UNSUPPORTED_SOURCE_ENCODING", "SENSITIVITY_NOT_EVALUATED"):
        if code in message:
            return code
    return "MATERIAL_PREFLIGHT_FAILED"


def _stored_intake_source(envelope):
    return {
        "adapter_id": envelope["adapter_id"],
        "adapter_version": envelope["adapter_version"],
        "source_type": envelope["source_type"],
        "source_store": "INGESTION_ENVELOPE_STORE",
        "fetch": {"ingestion_id": envelope["ingestion_id"],
                  "source_filename": envelope["payload"]["source_filename"]},
        "source_ref": envelope["source_ref"],
        "source_revision": envelope.get("source_revision"),
        "source_content_hash": envelope["source_content_hash"],
        "sensitivity_hint": envelope.get("sensitivity_hint"),
    }


class MaterialMainline:
    """Create one attributed synthesis Candidate from a material batch."""

    def __init__(self, write_loop=None, driver=None, synthesizer=None):
        self.loop = write_loop if write_loop is not None else WriteLoop()
        self.driver = driver if driver is not None else MaterialBatchDriver()
        self.synthesizer = (synthesizer if synthesizer is not None
                            else MemorySynthesizer())

    def intake(self, items, *, project_id=None, working_dir=None,
               candidate_type="TASK_CLOSEOUT",
               claim_domain="INTERPRETATION", explicit_claim=None,
               confidence="MEDIUM", prepare=False):
        project, room = self.loop._resolve_project_room(project_id, working_dir)
        batch = self.driver.acquire(items, requested_room_id=room["room_id"])
        acquired = list(batch.pop("_accepted"))
        normalize_probe = build_normalize_params(
            candidate_type, "Material safety preflight", claim_domain,
            confidence=confidence, authority_level="OPERATIONAL_SECONDARY",
            verification_status="UNVERIFIED")
        safe = []
        envelopes = []
        for result in acquired:
            envelope = result.to_envelope()
            try:
                self.loop._preflight_envelope(envelope, normalize_probe)
            except WriteLoopError as exc:
                self._mark_item(batch, result,
                                "REJECTED", _safe_reason(exc))
                continue
            safe.append(result)
            envelopes.append(envelope)
            self._mark_item(batch, result,
                            "SAFETY_VALIDATED", None)
        batch["accepted_count"] = len(safe)
        batch["failed_count"] = sum(
            item["status"] in ("FAILED", "REJECTED")
            for item in batch["items"])
        self.driver.refresh_digest(batch)
        if not safe:
            return {"status": "BATCH_FAILED", "batch": batch,
                    "candidate": None}
        try:
            synthesis = self.synthesizer.synthesize(
                safe, explicit_claim=explicit_claim)
        except SynthesisError as exc:
            return {"status": "SYNTHESIS_FAILED", "reason_code": str(exc),
                    "batch": batch, "candidate": None}
        inspection = inspect_semantic_content({
            "claim": synthesis.claim, "synthesis": synthesis.metadata})
        if inspection["decision"] == SEMANTIC_SECRET_BLOCKED:
            return {"status": "SYNTHESIS_FAILED",
                    "reason_code": "SECRET_BLOCKED",
                    "batch": batch, "candidate": None}
        if inspection["decision"] == SEMANTIC_INVALID_INPUT:
            return {"status": "SYNTHESIS_FAILED",
                    "reason_code": inspection["reason_code"],
                    "batch": batch, "candidate": None}

        ordered = sorted(zip(safe, envelopes), key=lambda pair: (
            _SOURCE_PRIORITY.get(pair[0].source_type, 99), pair[0].source_ref,
            pair[0].source_content_hash))
        content_sources = []
        seen_content = set()
        for result, envelope in ordered:
            if result.source_content_hash in seen_content:
                continue
            seen_content.add(result.source_content_hash)
            content_sources.append((result, envelope))
        new_sources = [pair for pair in content_sources
                       if not self.loop.pipeline.registry.by_source_hash(
                           pair[0].source_content_hash)]
        primary_pair = new_sources[0] if new_sources else content_sources[0]
        primary = primary_pair[1]
        attachments = [envelope for pair_result, envelope in content_sources
                       if envelope is not primary]
        normalize_params = build_normalize_params(
            candidate_type, synthesis.claim, claim_domain,
            confidence=confidence, authority_level="OPERATIONAL_SECONDARY",
            verification_status="UNVERIFIED")
        combined = self.loop.pipeline._prepare(
            primary, claim_text=synthesis.claim,
            memory_type=normalize_params["memory_type"],
            confidence=confidence, authority_level="OPERATIONAL_SECONDARY",
            claim_domain=claim_domain, verification_status="UNVERIFIED",
            dedup=False, additional_envelopes=attachments)
        if (combined.get("encoding_error") or combined.get("attachment_error")
                or (combined.get("admission") or {}).get("decision") != "ADMITTED"
                or (combined.get("sensitivity") or {}).get("class")
                == "SECRET_BLOCKED"):
            return {"status": "SYNTHESIS_FAILED",
                    "reason_code": "COMBINED_PREFLIGHT_FAILED",
                    "batch": batch, "candidate": None}

        effective_digest = self.candidate_identity_digest(
            material_set_digest=synthesis.material_set_digest,
            claim=synthesis.claim, candidate_type=candidate_type,
            claim_domain=claim_domain, project_id=project["project_id"],
            room_id=room["room_id"])
        existing = self.loop.store.find_by_material_set_digest(
            effective_digest, project_id=project["project_id"],
            room_id=room["room_id"])
        if existing is not None:
            result = {"status": "IDEMPOTENT_REPLAY", "batch": batch,
                      "candidate": existing}
            if prepare and existing["status"] in ("DETECTED", "FAILED", "STALE"):
                result["prepare"] = self.loop.prepare(existing["candidate_id"])
            return result

        for envelope in [primary] + attachments:
            save_envelope(self.loop.pipeline.root, envelope)
        evidence = evidence_from_envelope(primary)
        evidence_attachments = [{
            "attachment_type": "SYNTHESIS_SOURCE",
            "evidence": evidence_from_envelope(envelope),
            "intake_source": _stored_intake_source(envelope),
        } for envelope in attachments]
        candidate = self.loop.store.create(
            candidate_type=candidate_type,
            project_id=project["project_id"], room_id=room["room_id"],
            claim=synthesis.claim, claim_domain=claim_domain,
            evidence=evidence, evidence_attachments=evidence_attachments,
            normalize_params=normalize_params,
            sensitivity_hint=primary.get("sensitivity_hint"),
            intake_source=_stored_intake_source(primary),
            synthesis=synthesis.metadata,
            material_set_digest=effective_digest,
            extra={"intake_method": "material_batch",
                   "provenance": {"material_set_digest": effective_digest}})
        result = {"status": "DETECTED", "batch": batch,
                  "candidate": candidate}
        if prepare:
            result["prepare"] = self.loop.prepare(candidate["candidate_id"])
            result["status"] = result["prepare"]["status"]
        return result

    @staticmethod
    def candidate_identity_digest(*, material_set_digest, claim,
                                  candidate_type, claim_domain, project_id,
                                  room_id):
        return jcs_sha256_hex({
            "material_set_digest": material_set_digest,
            "claim": claim, "candidate_type": candidate_type,
            "claim_domain": claim_domain, "project_id": project_id,
            "room_id": room_id,
        })

    @staticmethod
    def _mark_item(batch, result, status, reason_code):
        for item in batch["items"]:
            if (item.get("source_content_hash") == result.source_content_hash
                    and item.get("source_ref") == result.source_ref
                    and item.get("source_revision") == result.source_revision):
                item["status"] = status
                if reason_code is not None:
                    item["reason_code"] = reason_code
                if status == "REJECTED":
                    for key in ("source_ref", "source_revision",
                                "source_content_hash", "source_size"):
                        item.pop(key, None)
                return
