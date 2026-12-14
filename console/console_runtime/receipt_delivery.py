"""Receipt response retention, not a second writer or commit authority.

Live entries contain the exact result of this server's completed call. After
expiry/restart, only the existing receipt/checkpoint proof can establish commit.
Queries never compile, acquire operation ownership, submit, or initialize data.
"""
from collections import OrderedDict
from copy import deepcopy
import json
import threading
import time

from .submission_identity import (
    VERSION, EXTENSION, _digest, normalize_submission_key, _bind_compiled_input,
    _proof, _recover, SubmissionIdentityError,
)
from .receipt_schema import normalize_receipt, ReceiptValidationError
from .receipt_producer import ReceiptInputCompiler
from .candidate_store import CandidateStoreCorruptError
from .goal_ledger import GoalLedgerValidationError
from .gateway_contracts import GatewayError
from ingestion.receipt import ReceiptError
from ingestion.envelope import EnvelopeError
from runtime.engine import EngineError
from runtime.jcs import canonical_json
from runtime.journal import JournalError
from .receipt_gateway import uncertain_candidate_event


def pending(code, state="UNRESOLVED"):
    return {"result_state": state, "reason_code": code, "automatic_retry": False}


def request_identity(source, actor):
    if not isinstance(source, dict) or not isinstance(actor, str) or not actor:
        raise SubmissionIdentityError("RECEIPT_QUERY_IDENTITY_REQUIRED")
    if source.get("producer_input_version") == "EMH_RECEIPT_PRODUCER_INPUT_V1":
        key = normalize_submission_key(source.get("submission_key"))
        project = source.get("project_id")
        if not isinstance(project, str) or not project:
            raise SubmissionIdentityError("RECEIPT_QUERY_PROJECT_REQUIRED")
        identity = _digest([VERSION, actor, project, key])
        fingerprint = _digest({k: v for k, v in source.items() if k != "submission_key"})
    elif source.get("receipt_version") == "EMH_ENGINEERING_FACT_RECEIPT_V1":
        normalized, fingerprint = normalize_receipt(source)
        project = normalized["project_id"]
        identity = normalized["receipt_id"]
    else:
        raise SubmissionIdentityError("RECEIPT_QUERY_STABLE_IDENTITY_REQUIRED")
    return (actor, project, identity), fingerprint


class ReceiptDelivery:
    """Bounded in-memory replies; authenticated reads remain separately gated."""
    def __init__(self, *, max_entries=128, ttl=600, clock=time.monotonic):
        self.entries = OrderedDict()
        self.lock = threading.RLock()
        self.max_entries, self.ttl, self.clock = max_entries, ttl, clock

    def _prune(self):
        now = self.clock()
        for key, entry in list(self.entries.items()):
            if entry["state"] not in ("PROCESSING", "CONFIRMING") and now-entry["at"] >= self.ttl:
                del self.entries[key]
        while len(self.entries) >= self.max_entries:
            victim = next((k for k, e in self.entries.items()
                           if e["state"] not in ("PROCESSING", "CONFIRMING")), None)
            if victim is None:
                return False
            del self.entries[victim]
        return True

    def begin(self, source, actor, state="PROCESSING"):
        try:
            key, fingerprint = request_identity(source, actor)
        except (SubmissionIdentityError, ReceiptValidationError, ValueError, TypeError):
            return None
        with self.lock:
            old = self.entries.get(key)
            if old is not None and old["fingerprint"] != fingerprint:
                return None
            if not self._prune():
                return None
            self.entries[key] = {"fingerprint": fingerprint, "state": state,
                                 "at": self.clock(), "result": None}
        return key

    def remember(self, source, actor, result):
        try:
            key, fingerprint = request_identity(source, actor)
            encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
        except (SubmissionIdentityError, ReceiptValidationError, ValueError, TypeError):
            return
        with self.lock:
            old = self.entries.get(key)
            if old is not None and old["fingerprint"] != fingerprint:
                return
            if old is None and not self._prune():
                return
            # At most 128 * 32KiB; oversized replies use durable reconciliation.
            saved = deepcopy(result) if len(encoded.encode("utf8")) <= 32768 else pending("RECEIPT_REPLY_TOO_LARGE")
            uncertain = isinstance(saved, dict) and (saved.get("result_state") in ("UNKNOWN", "UNRESOLVED")
                or saved.get("canonical_effect") in ("UNKNOWN", "UNKNOWN_REQUIRES_RECONCILIATION"))
            state = "UNRESOLVED" if uncertain else "COMPLETE"
            self.entries[key] = {"fingerprint": fingerprint, "state": state,
                                 "at": self.clock(), "result": saved}

    def invoke(self, source, actor, submit):
        self.begin(source, actor)
        try:
            result = submit()
            self.remember(source, actor, result if isinstance(result, dict) else pending("RECEIPT_REPLY_INVALID"))
            return result
        except BaseException:
            self.remember(source, actor, pending("RECEIPT_CALL_INTERRUPTED"))
            raise

    def query(self, gateway, source, actor):
        confirming = None
        result = None
        try:
            key, fingerprint = request_identity(source, actor)
            with gateway.bootstrap_read_scope(key[1], actor_id=actor):
                # Recheck membership even for a retained rejection or success.
                gateway.require_project_access(actor, key[1], allow_sole_binding=False)
                with self.lock:
                    entry = self.entries.get(key)
                    if entry is not None and (entry["state"] in ("PROCESSING", "CONFIRMING")
                                              or self.clock()-entry["at"] < self.ttl):
                        if entry["fingerprint"] != fingerprint:
                            return pending("IDEMPOTENCY_KEY_PAYLOAD_MISMATCH")
                        if entry["state"] in ("PROCESSING", "CONFIRMING"):
                            return pending("RECEIPT_"+entry["state"], entry["state"])
                        if entry["state"] == "COMPLETE":
                            return deepcopy(entry["result"])
                    if self.begin(source, actor, "CONFIRMING") is not None:
                        confirming = self.entries[key]
                recovered = self._recover(gateway, source, key, fingerprint)
            # Leaving the read scope checks that the observed generation held.
            result = recovered
        except GatewayError:
            # Authentication/membership failures belong to the query envelope,
            # never to the original write's retained result.
            raise
        except (SubmissionIdentityError, ReceiptValidationError,
                CandidateStoreCorruptError, GoalLedgerValidationError,
                ReceiptError, EnvelopeError, EngineError, JournalError, OSError,
                ValueError, TypeError, KeyError):
            result = pending("RECEIPT_RESULT_EVIDENCE_UNAVAILABLE")
        finally:
            if confirming is not None:
                with self.lock:
                    # A simultaneous write may have replaced this reservation.
                    if self.entries.get(key) is not confirming:
                        result = pending("RECEIPT_RESULT_EVIDENCE_UNAVAILABLE")
                    elif result is None:
                        del self.entries[key]
                    else:
                        self.remember(source, actor, result)
        return result

    def _recover(self, gateway, source, key, fingerprint):
        if "producer_input_version" in source:
            # Parse only. No machine-fact collection or compile.
            ReceiptInputCompiler(gateway)._parse(source)
            # Even SQLite mode=ro can create WAL/SHM files. Resolve from the
            # existing immutable receipt/envelope binding without opening it.
            recovered = _recover(gateway, key[2], fingerprint)
            if recovered is None:
                return pending("RECEIPT_RESULT_NOT_FOUND")
            receipt = _bind_compiled_input(source, recovered["receipt"])
            if receipt.get("extensions", {}).get(EXTENSION) != {
                    "version": VERSION, "identity": key[2], "payload": fingerprint}:
                return pending("RECEIPT_RESULT_BINDING_INVALID")
            candidates = [recovered["candidate"]]
        else:
            receipt, _unused = normalize_receipt(source)
            candidates = gateway.read_candidate_store().by_receipt_id(receipt["receipt_id"])
        if len(candidates)!=1 or candidates[0].get("project_id")!=key[1]:
            return pending("RECEIPT_RESULT_NOT_FOUND")
        candidate = candidates[0]
        proven = _proof(gateway, receipt, candidate, result_query=True)
        if proven:
            return proven
        result = pending("RECEIPT_RESULT_NOT_YET_PROVEN")
        event = uncertain_candidate_event(candidate, data_dir=gateway.data_dir)
        if event:
            # A full-receipt ID alone is not an exact content binding.
            actual = gateway.goal_ledger._resolve_receipt(candidate, require_goal=False)
            if actual is not None and canonical_json(actual) == canonical_json(receipt):
                result.update(receipt_id=receipt["receipt_id"], candidate_id=candidate["candidate_id"],
                              canonical_effect="UNKNOWN_REQUIRES_RECONCILIATION", uncertain_event_id=event)
        return result

