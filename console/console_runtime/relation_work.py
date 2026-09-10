"""Prepared, bound and audited Canonical Relation write workflow."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ingestion.pipeline import IngestionPipeline
from runtime.engine import JournalEngine
from runtime.ids import new_event_id, ulid
from runtime.jcs import canonical_json, jcs_sha256_hex
from runtime.writer_lock import WriterLock

from .candidate_store import now_iso
from .canonical import CanonicalSession
from .paths import canonical_root, readmodel_dir, run_dir
from .projects import resolve_project


class RelationWorkError(ValueError):
    pass


class RelationApprovalStale(RelationWorkError):
    pass


LOCAL_CONFIRMATION_TTL_SECONDS = 15 * 60
_CONTINUATION_STATUSES = frozenset({
    "COMMITTED_UNCHECKPOINTED", "DOWNSTREAM_PROJECTION_FAILED",
})


def _utc_now():
    return datetime.now(timezone.utc)


def _utc_text(value):
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_utc(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _entity_type(entity):
    # room_id is also a scope field on MEMORY/DECISION/INCIDENT, so ROOM must
    # be checked only after every type-specific identity field.
    for field, kind in (
            ("memory_id", "MEMORY"), ("decision_id", "DECISION"),
            ("incident_id", "INCIDENT"),
            ("provenance_id", "PROVENANCE"), ("snapshot_id", "SNAPSHOT"),
            ("promotion_id", "PROMOTION"), ("room_id", "ROOM")):
        if field in entity:
            return kind
    return None


def _room_scope(entity):
    kind = _entity_type(entity)
    if kind == "ROOM":
        return {entity.get("room_id")}
    if kind in ("MEMORY", "DECISION", "INCIDENT"):
        return {entity.get("room_id")}
    if kind == "PROVENANCE":
        return {entity.get("room_scope")}
    if kind == "PROMOTION":
        return {entity.get("source_room_id"), entity.get("target_room_id")}
    if kind == "SNAPSHOT":
        return {item.get("room_id") for item in entity.get("room_states") or []
                if isinstance(item, dict)}
    return set()


class RelationWork:
    def __init__(self, canonical_root_dir=None, run_dir_path=None,
                 readmodel_dir_path=None, *, store_root=None, lock_root=None,
                 project_registry_root=None):
        self.data_dir = str(Path(canonical_root_dir or canonical_root()).resolve())
        self.run_dir = Path(run_dir_path or run_dir())
        self.readmodel_dir = str(Path(readmodel_dir_path or readmodel_dir()).resolve())
        self.store_root = (Path(store_root) if store_root is not None else
                           self.run_dir / "relation-work")
        self.store_path = self.store_root / "operations.json"
        self.receipts_dir = self.store_root / "receipts"
        self.confirmations_path = self.store_root / "local-confirmations.jsonl"
        self._lock = WriterLock(str(
            Path(lock_root) if lock_root is not None else self.store_root))
        self.project_registry_root = Path(
            project_registry_root) if project_registry_root is not None else self.run_dir

    def prepare(self, *, project_id, from_entity_id, to_entity_id,
                relation_type, provenance_refs, valid_from=None, valid_to=None):
        if not isinstance(provenance_refs, list) or not provenance_refs:
            raise RelationWorkError("provenance_refs must be a non-empty list")
        if len(provenance_refs) > 32 or any(
                not isinstance(ref, str) for ref in provenance_refs):
            raise RelationWorkError("provenance_refs invalid or exceeds 32")
        with CanonicalSession(self.data_dir) as canon:
            project = resolve_project(
                project_id, canonical=canon,
                run_dir_path=str(self.project_registry_root))
            if not project["verified"]:
                raise RelationWorkError("PROJECT_CONTEXT_REQUIRED")
            active = canon.active_project_room(project["project_id"])
            if active is None:
                raise RelationWorkError("PROJECT_CONTEXT_REQUIRED: no ACTIVE room")
            global_room = canon.global_room()
            allowed_rooms = {active["room_id"]}
            if global_room is not None:
                allowed_rooms.add(global_room["room_id"])
            left = canon.get_entity(from_entity_id)
            right = canon.get_entity(to_entity_id)
            if left is None or right is None:
                raise RelationWorkError("relation endpoint not found")
            endpoint_rooms = _room_scope(left) | _room_scope(right)
            if (not endpoint_rooms or None in endpoint_rooms
                    or not endpoint_rooms.issubset(allowed_rooms)):
                raise RelationWorkError("relation endpoint outside current project scope")
            for provenance_id in sorted(set(provenance_refs)):
                provenance = canon.get_entity(provenance_id)
                if (_entity_type(provenance or {}) != "PROVENANCE"
                        or provenance.get("room_scope") not in allowed_rooms):
                    raise RelationWorkError(
                        "provenance missing or outside current project scope: %s"
                        % provenance_id)
            operation_id = "ROP-" + ulid()
            relation = {
                "relation_id": "REL-" + ulid(),
                "from_entity_type": _entity_type(left),
                "from_entity_id": from_entity_id,
                "relation_type": relation_type,
                "to_entity_type": _entity_type(right),
                "to_entity_id": to_entity_id,
                "status": "ACTIVE",
                "valid_from": valid_from,
                "valid_to": valid_to,
                "provenance_refs": sorted(set(provenance_refs)),
                "created_at": now_iso(),
                "schema_version": "0.1",
                "extensions": {"gateway_operation_id": operation_id},
            }
            payload = {"entity_type": "RELATION",
                       "entity_id": relation["relation_id"], "entity": relation}
            canon.engine.state.validate_payload("ENTITY_CREATED", payload)
            before = {
                "revision": canon.canonical_revision(),
                "sequence": canon.sequence(),
                "state_digest": canon.state_digest(),
            }
        review_packet = {
            "review_packet_version": "EMH_RELATION_REVIEW_V1",
            "operation_id": operation_id,
            "project_id": project["project_id"],
            "canonical_before": before,
            "relation": relation,
        }
        record = {
            "operation_id": operation_id,
            "project_id": project["project_id"],
            "scope": {"room_ids": sorted(endpoint_rooms)},
            "status": "READY_FOR_REVIEW",
            "relation": relation,
            "canonical_before": before,
            "review_packet": review_packet,
            "review_packet_digest": jcs_sha256_hex(review_packet),
            "created_at": now_iso(),
        }
        self._lock.acquire(writer_id="relation-prepare-%d" % os.getpid())
        try:
            rows = self._load_unlocked()
            rows[operation_id] = record
            self._save_unlocked(rows)
        finally:
            self._lock.release()
        return self.get(operation_id)

    def commit(self, operation_id, *, review_packet_digest_confirm,
               approved_by="WEB_CHATGPT", approval_note=None,
               confirmation_id=None):
        self._lock.acquire(writer_id="relation-commit-%d" % os.getpid())
        try:
            rows = self._load_unlocked()
            record = rows.get(operation_id)
            if record is None:
                raise RelationWorkError("relation operation not found: %s" % operation_id)
            if record["status"] == "COMMITTED_CHECKPOINTED":
                return json.loads(canonical_json(record))
            if record["status"] not in (
                    "READY_FOR_REVIEW", "COMMITTED_UNCHECKPOINTED",
                    "DOWNSTREAM_PROJECTION_FAILED"):
                raise RelationWorkError("relation operation cannot commit from %s"
                                        % record["status"])
            if review_packet_digest_confirm != record["review_packet_digest"]:
                record["status"] = "STALE"
                record["errors"] = ["review packet binding mismatch"]
                rows[operation_id] = record
                self._save_unlocked(rows)
                raise RelationApprovalStale("APPROVAL_STALE")
            confirmation = None
            if confirmation_id is not None:
                confirmation = self._trusted_confirmation_unlocked(
                    record, confirmation_id=confirmation_id,
                    allow_consumed=record.get("status") in _CONTINUATION_STATUSES)
                if confirmation is None:
                    raise RelationWorkError(
                        "trusted local confirmation is unavailable")
                approved_by = confirmation["actor"]["actor_id"]
                approval_note = confirmation.get("note")
            try:
                report = self._commit_record(
                    record, approved_by, approval_note, confirmation)
            except RelationApprovalStale:
                record["status"] = "STALE"
                record["errors"] = ["canonical or approval binding changed"]
                record["updated_at"] = now_iso()
                rows[operation_id] = record
                self._save_unlocked(rows)
                self._write_receipt_unlocked(record)
                raise
            record.update(report)
            confirmation_consumed_at = None
            if (confirmation is not None
                    and report.get("status") != "NOT_COMMITTED"
                    and not (record.get("local_confirmation") or {}).get(
                        "consumed_at")):
                confirmation_consumed_at = now_iso()
                record["local_confirmation"]["consumed_at"] = (
                    confirmation_consumed_at)
            record["updated_at"] = now_iso()
            rows[operation_id] = record
            self._save_unlocked(rows)
            self._write_receipt_unlocked(record)
            if confirmation_consumed_at is not None:
                self._append_confirmation_unlocked(
                    record["local_confirmation"], event="CONSUMED",
                    recorded_at=confirmation_consumed_at)
            return json.loads(canonical_json(record))
        finally:
            self._lock.release()

    def reject(self, operation_id, reason):
        if not isinstance(reason, str) or not reason.strip():
            raise RelationWorkError("reject reason required")
        self._lock.acquire(writer_id="relation-reject-%d" % os.getpid())
        try:
            rows = self._load_unlocked()
            record = rows.get(operation_id)
            if record is None:
                raise RelationWorkError("relation operation not found")
            if record["status"] != "READY_FOR_REVIEW":
                raise RelationWorkError("only READY_FOR_REVIEW can be rejected")
            record.update({"status": "REJECTED", "reject_reason": reason.strip(),
                           "updated_at": now_iso()})
            rows[operation_id] = record
            self._save_unlocked(rows)
            self._write_receipt_unlocked(record)
            return json.loads(canonical_json(record))
        finally:
            self._lock.release()

    def _commit_record(self, record, approved_by, approval_note,
                       confirmation=None):
        relation = record["relation"]
        pipeline = IngestionPipeline(
            data_dir=self.data_dir,
            root=str(Path(self.data_dir) / "ingestion"),
            readmodel_dir=self.readmodel_dir)
        continuation = record.get("status") in (
            "COMMITTED_UNCHECKPOINTED", "DOWNSTREAM_PROJECTION_FAILED")
        if record.get("status") == "COMMITTED_UNCHECKPOINTED":
            # The frozen JournalEngine refuses to open while journal is ahead
            # of checkpoint.  Reuse the ingestion continuation primitive to
            # rebuild canonical state and add the missing checkpoint first.
            pipeline._heal_checkpoint_if_needed()
        eng = JournalEngine(self.data_dir)
        eng.open()
        new_events = []
        checkpoint = None
        downstream = None
        approval = record.get("approval") or {
            "approved_by": approved_by,
            "approved_at": now_iso(),
            "review_packet_digest": record["review_packet_digest"],
            "note": approval_note,
        }
        if confirmation is not None:
            approval.update({
                "confirmation_id": confirmation["confirmation_id"],
                "confirmation_receipt_digest": confirmation["receipt_digest"],
                "confirmation_trust_origin": confirmation["trust_origin"],
            })
        phase = "append"
        try:
            existing = eng.state.get(relation["relation_id"])
            if existing is None:
                current = {
                    "revision": eng.canonical_revision(),
                    "sequence": eng.head["last_event_sequence"],
                    "state_digest": eng.state.aggregate_digest(),
                }
                if current != record["canonical_before"]:
                    raise RelationApprovalStale(
                        "canonical changed after relation preparation")
                event = eng.append_event(
                    event_id=new_event_id(), event_type="ENTITY_CREATED",
                    payload={"entity_type": "RELATION",
                             "entity_id": relation["relation_id"],
                             "entity": relation},
                    producer="AGENT", actor="WEB_CHATGPT",
                    occurred_at=relation["created_at"])
                new_events.append(event)
            elif existing[0] != "RELATION":
                raise RelationWorkError("relation id occupied by another entity type")
            phase = "checkpoint"
            if continuation:
                checkpoint = eng.checkpoints.load(read_only=False)
                if checkpoint is None:
                    raise RelationWorkError(
                        "continuation checkpoint is unavailable")
            else:
                checkpoint = eng.create_checkpoint()
            phase = "downstream"
            downstream = pipeline._run_downstream(new_events, checkpoint)
        except RelationApprovalStale:
            raise
        except BaseException as exc:
            status = (
                "NOT_COMMITTED" if phase == "append" and not new_events else
                ("COMMITTED_UNCHECKPOINTED" if phase in ("append", "checkpoint")
                 else "DOWNSTREAM_PROJECTION_FAILED"))
            return {
                "status": status,
                "event_ids": list(record.get("event_ids") or []) + [
                    event["event_id"] for event in new_events],
                "checkpoint": None if checkpoint is None else {
                    "checkpoint_id": checkpoint["checkpoint_id"],
                    "canonical_revision": "journal:" + checkpoint["checkpoint_digest"],
                },
                "approval": approval,
                "errors": ["%s phase failed: %s" % (phase, type(exc).__name__)],
            }
        finally:
            eng.close()
        return {
            "status": "COMMITTED_CHECKPOINTED",
            "event_ids": list(record.get("event_ids") or []) + [
                event["event_id"] for event in new_events],
            "checkpoint": {
                "checkpoint_id": checkpoint["checkpoint_id"],
                "canonical_revision": "journal:" + checkpoint["checkpoint_digest"],
            },
            "downstream": downstream,
            "approval": approval,
            "errors": [],
        }

    def heal_checkpoint_for_continuation(self, operation):
        """Make a journal-ahead relation operation readable before Gateway context."""
        if not operation or operation.get("status") != "COMMITTED_UNCHECKPOINTED":
            return None
        pipeline = IngestionPipeline(
            data_dir=self.data_dir,
            root=str(Path(self.data_dir) / "ingestion"),
            readmodel_dir=self.readmodel_dir)
        return pipeline._heal_checkpoint_if_needed()

    def confirm_local(self, operation_id, *, review_packet_digest_confirm,
                      approved_by, approval_note=None,
                      ttl_seconds=LOCAL_CONFIRMATION_TTL_SECONDS):
        """Issue a digest-bound, expiring, one-shot local confirmation.

        This method is intentionally not registered on the MCP surface.  It is
        the local Console/out-of-band trust boundary consumed by MCP commit.
        """
        if not (isinstance(approved_by, str) and approved_by.strip()
                and approved_by.strip() != "WEB_CHATGPT"):
            raise RelationWorkError("local approver identity required")
        if approval_note is not None and not isinstance(approval_note, str):
            raise RelationWorkError("approval note must be text")
        if not (isinstance(ttl_seconds, int) and not isinstance(ttl_seconds, bool)
                and 60 <= ttl_seconds <= 3600):
            raise RelationWorkError("local confirmation ttl must be 60..3600 seconds")
        self._lock.acquire(writer_id="relation-confirm-%d" % os.getpid())
        try:
            rows = self._load_unlocked()
            record = rows.get(operation_id)
            if record is None or record.get("status") != "READY_FOR_REVIEW":
                raise RelationWorkError(
                    "only READY_FOR_REVIEW can receive local confirmation")
            if review_packet_digest_confirm != record.get("review_packet_digest"):
                raise RelationApprovalStale("APPROVAL_STALE")
            issued = _utc_now()
            confirmation = {
                "confirmation_schema_version": "EMH_LOCAL_CONFIRMATION_V1",
                "confirmation_id": "LCONF-" + ulid(),
                "operation_id": operation_id,
                "review_packet_digest": record["review_packet_digest"],
                "actor": {
                    "actor_id": approved_by.strip(),
                    "role": "LOCAL_REVIEWER",
                },
                "trust_origin": "LOCAL_CONSOLE",
                "confirmed_at": _utc_text(issued),
                "expires_at": _utc_text(
                    issued + timedelta(seconds=ttl_seconds)),
                "consumed_at": None,
                "note": approval_note,
            }
            confirmation["receipt_digest"] = jcs_sha256_hex(confirmation)
            record["local_confirmation"] = confirmation
            record["updated_at"] = now_iso()
            rows[operation_id] = record
            self._save_unlocked(rows)
            self._append_confirmation_unlocked(
                confirmation, event="ISSUED", recorded_at=now_iso())
            return json.loads(canonical_json(confirmation))
        finally:
            self._lock.release()

    def trusted_confirmation(self, operation_id):
        """Return a currently consumable receipt (or bound continuation)."""
        self._lock.acquire(writer_id="relation-confirm-read-%d" % os.getpid())
        try:
            record = self._load_unlocked().get(operation_id)
            if record is None:
                return None
            return self._trusted_confirmation_unlocked(
                record,
                allow_consumed=record.get("status") in _CONTINUATION_STATUSES)
        finally:
            self._lock.release()

    def _trusted_confirmation_unlocked(self, record, confirmation_id=None,
                                       allow_consumed=False):
        confirmation = record.get("local_confirmation") or {}
        if not confirmation:
            return None
        if confirmation_id is not None \
                and confirmation.get("confirmation_id") != confirmation_id:
            return None
        if confirmation.get("operation_id") != record.get("operation_id"):
            return None
        if confirmation.get("review_packet_digest") != record.get(
                "review_packet_digest"):
            return None
        if confirmation.get("trust_origin") != "LOCAL_CONSOLE":
            return None
        actor = confirmation.get("actor") or {}
        if (actor.get("role") != "LOCAL_REVIEWER"
                or not actor.get("actor_id")
                or actor.get("actor_id") == "WEB_CHATGPT"):
            return None
        expected = dict(confirmation)
        receipt_digest = expected.pop("receipt_digest", None)
        # consumed_at is a one-shot state transition recorded by a separate
        # append-only event; the issued receipt digest remains immutable.
        expected["consumed_at"] = None
        if receipt_digest != jcs_sha256_hex(expected):
            return None
        consumed = confirmation.get("consumed_at")
        if consumed and not (
                allow_consumed
                and (record.get("approval") or {}).get("confirmation_id")
                == confirmation.get("confirmation_id")):
            return None
        expires = _parse_utc(confirmation.get("expires_at"))
        if not consumed and (expires is None or expires <= _utc_now()):
            return None
        return json.loads(canonical_json(confirmation))

    def _append_confirmation_unlocked(self, confirmation, *, event,
                                      recorded_at):
        self.store_root.mkdir(parents=True, exist_ok=True)
        entry = {
            "confirmation_event_schema_version":
                "EMH_LOCAL_CONFIRMATION_EVENT_V1",
            "event": event,
            "confirmation_id": confirmation["confirmation_id"],
            "operation_id": confirmation["operation_id"],
            "review_packet_digest": confirmation["review_packet_digest"],
            "actor": confirmation["actor"],
            "trust_origin": confirmation["trust_origin"],
            "confirmation_receipt_digest": confirmation["receipt_digest"],
            "confirmed_at": confirmation["confirmed_at"],
            "expires_at": confirmation["expires_at"],
            "consumed_at": confirmation.get("consumed_at"),
            "recorded_at": recorded_at,
        }
        entry["event_digest"] = jcs_sha256_hex(entry)
        with self.confirmations_path.open(
                "a", encoding="utf-8", newline="") as handle:
            handle.write(canonical_json(entry) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def get(self, operation_id):
        self._lock.acquire(writer_id="relation-read-%d" % os.getpid())
        try:
            record = self._load_unlocked().get(operation_id)
            return None if record is None else json.loads(canonical_json(record))
        finally:
            self._lock.release()

    def all(self, status=None):
        self._lock.acquire(writer_id="relation-list-%d" % os.getpid())
        try:
            rows = list(self._load_unlocked().values())
        finally:
            self._lock.release()
        if status:
            rows = [row for row in rows if row.get("status") == status]
        return [json.loads(canonical_json(row))
                for row in sorted(rows, key=lambda row: row["operation_id"])]

    def _load_unlocked(self):
        if not self.store_path.exists():
            return {}
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RelationWorkError("relation operation store unreadable") from exc
        return data if isinstance(data, dict) else {}

    def _save_unlocked(self, rows):
        self.store_root.mkdir(parents=True, exist_ok=True)
        temp = self.store_path.with_name(
            self.store_path.name + ".tmp-%d" % os.getpid())
        try:
            with temp.open("w", encoding="utf-8", newline="") as handle:
                handle.write(canonical_json(rows) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(str(temp), str(self.store_path))
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass

    def _write_receipt_unlocked(self, record):
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        receipt = {
            "receipt_schema_version": "EMH_RELATION_RECEIPT_V1",
            "operation_id": record["operation_id"],
            "project_id": record["project_id"],
            "status": record["status"],
            "relation_id": record["relation"]["relation_id"],
            "review_packet_digest": record["review_packet_digest"],
            "event_ids": list(record.get("event_ids") or []),
            "checkpoint": record.get("checkpoint"),
            "approval": record.get("approval"),
            "errors": list(record.get("errors") or []),
            "recorded_at": now_iso(),
        }
        receipt["receipt_digest"] = jcs_sha256_hex(receipt)
        path = self.receipts_dir / (record["operation_id"] + ".json")
        temp = path.with_name(path.name + ".tmp-%d" % os.getpid())
        try:
            with temp.open("w", encoding="utf-8", newline="") as handle:
                handle.write(canonical_json(receipt) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(str(temp), str(path))
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
