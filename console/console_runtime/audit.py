"""Append-only, secret-sanitized audit receipts for Gateway write actions."""
import json
import os
import re
import time
from pathlib import Path

from runtime.ids import ulid
from runtime.jcs import canonical_json, jcs_sha256_hex
from runtime.writer_lock import WriterAlreadyActiveError, WriterLock

from .candidate_store import now_iso
from .gateway_contracts import ACTOR, opaque_local_reference, sanitize_remote


AUDIT_SCHEMA_VERSION = "EMH_GATEWAY_AUDIT_V1"
_LOCK_TIMEOUT_SECONDS = 10.0
_SENSITIVE_KEYS = (
    "token", "secret", "password", "credential", "cookie", "authorization",
    "source_text", "source_bytes", "payload", "envelope",
)
_SECRET_VALUE = re.compile(r"(?i)(?:sk-[a-z0-9_-]{12,}|bearer\s+\S+|api[_-]?key\s*[:=])")


def _safe(value, key=""):
    lowered = key.casefold()
    if any(fragment in lowered for fragment in _SENSITIVE_KEYS):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): _safe(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe(item) for item in value[:128]]
    if isinstance(value, str):
        if _SECRET_VALUE.search(value):
            return "[REDACTED]"
        return str(sanitize_remote(opaque_local_reference(value), key))[:1024]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:256]


class GatewayAudit:
    def __init__(self, run_dir=None, *, store_root=None, lock_root=None):
        self.root = (Path(store_root) if store_root is not None else
                     Path(run_dir) / "gateway-audit")
        self.path = self.root / "receipts.jsonl"
        self.lock_root = Path(lock_root) if lock_root is not None else self.root

    def _acquire_process_lock(self):
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            lock = WriterLock(str(self.lock_root))
            try:
                lock.acquire(writer_id="gateway-audit-%d" % os.getpid())
                return lock
            except WriterAlreadyActiveError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    def record(self, *, action, project, scope, input_reference, policy,
               canonical_before, canonical_after, result, metadata=None,
               actor=None):
        receipt = {
            "audit_schema_version": AUDIT_SCHEMA_VERSION,
            "audit_id": "AUD-" + ulid(),
            "actor": dict(actor or ACTOR),
            "action": action,
            "scope": _safe(scope or {}),
            "project": _safe(project or {}),
            "input_reference": _safe(input_reference),
            "policy_decision": _safe(policy or {}),
            "canonical_before": _safe(canonical_before or {}),
            "canonical_after": _safe(canonical_after or {}),
            "result": _safe(result or {}),
            "timestamp": now_iso(),
            "metadata": _safe(metadata or {}),
        }
        receipt["receipt_digest"] = jcs_sha256_hex(receipt)
        self.root.mkdir(parents=True, exist_ok=True)
        lock = self._acquire_process_lock()
        try:
            with self.path.open("a", encoding="utf-8", newline="") as handle:
                handle.write(canonical_json(receipt) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            lock.release()
        phase = (receipt.get("metadata") or {}).get("audit_phase")
        return {
            "audit_id": receipt["audit_id"],
            "receipt_digest": receipt["receipt_digest"],
            "timestamp": receipt["timestamp"],
            "path": "gateway-audit/receipts.jsonl",
            "phase": phase,
            "audit_pending": phase == "INTENT",
        }

    def begin(self, *, action, project, scope, input_reference, policy,
              canonical_before, actor=None):
        """Durably record write intent before any mutable workflow step."""
        return self.record(
            action=action, project=project, scope=scope,
            input_reference=input_reference, policy=policy,
            canonical_before=canonical_before,
            canonical_after=canonical_before,
            result={"status": "ATTEMPT_STARTED", "canonical_write": False},
            metadata={"audit_phase": "INTENT"}, actor=actor)

    def outcome(self, *, attempt_receipt, action, project, scope,
                input_reference, policy, canonical_before, canonical_after,
                result, actor=None):
        """Append the terminal/continuable outcome for an existing intent."""
        receipt = self.record(
            action=action, project=project, scope=scope,
            input_reference=input_reference, policy=policy,
            canonical_before=canonical_before,
            canonical_after=canonical_after, result=result,
            metadata={
                "audit_phase": "OUTCOME",
                "attempt_audit_id": attempt_receipt["audit_id"],
            }, actor=actor)
        receipt["attempt_audit_id"] = attempt_receipt["audit_id"]
        receipt["audit_pending"] = False
        return receipt

    def continuation(self, *, attempt_receipt, action, project, scope,
                     input_reference, policy, canonical_before,
                     canonical_after, result, failed_phase, actor=None):
        """Append a bounded recovery outcome after the primary outcome failed."""
        receipt = self.record(
            action=action, project=project, scope=scope,
            input_reference=input_reference, policy=policy,
            canonical_before=canonical_before,
            canonical_after=canonical_after, result=result,
            metadata={
                "audit_phase": "OUTCOME_CONTINUATION",
                "attempt_audit_id": attempt_receipt["audit_id"],
                "failed_phase": str(failed_phase)[:128],
            }, actor=actor)
        receipt["attempt_audit_id"] = attempt_receipt["audit_id"]
        receipt["audit_pending"] = False
        return receipt

    def recent(self, limit=50):
        limit = max(1, min(int(limit), 200))
        if not self.path.exists():
            return []
        chunk_size = 65536
        rows = []
        with self.path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            pos = handle.tell()
            carry = b""
            while pos > 0 and len(rows) < limit:
                read_size = min(chunk_size, pos)
                pos -= read_size
                handle.seek(pos)
                data = handle.read(read_size) + carry
                lines = data.splitlines()
                if pos > 0:
                    carry = lines[0]
                    lines = lines[1:]
                else:
                    carry = b""
                for raw in reversed(lines):
                    if not raw.strip():
                        continue
                    try:
                        row = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
                        if len(rows) >= limit:
                            break
            if carry.strip() and len(rows) < limit:
                try:
                    row = json.loads(carry.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    row = None
                if isinstance(row, dict):
                    rows.append(row)
        rows.reverse()
        return rows[-limit:]
