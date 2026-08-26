"""Fact-only producer for ENGINEERING_FACT_RECEIPT_V1.

The producer converts one bounded task-result object plus local Git machine
facts into the existing receipt schema. It can submit that receipt to the
existing Gateway, but exposes no approval, ingest, Journal, or Canonical write.
"""
import json
import subprocess
from pathlib import Path

from ingestion.sensitivity import (SECRET_BLOCKED, SEMANTIC_INVALID_INPUT,
                                   classify_structured_source)
from .actor_registry import ENABLED, interpret_actor
from .receipt_schema import normalize_receipt


PRODUCER_VERSION = "EMH_RECEIPT_PRODUCER_V1"
MAX_TASK_RESULT_BYTES = 1024 * 1024
_SECTIONS = (
    "facts", "decisions", "friction", "verification", "unresolved",
    "next_actions", "constraints", "evidence",
)
_TASK_RESULT_FIELDS = frozenset({
    "project_id", "goal_id", "task_id", "actor", "actor_role",
    "receipt_type", "baseline", "outcome", "extensions", *_SECTIONS,
})


class ReceiptProducerError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ReceiptProducer:
    """Collect facts and build a schema-valid, non-authoritative receipt."""

    def __init__(self, repo_root, gateway=None):
        self.repo_root = Path(repo_root).resolve()
        self.gateway = gateway

    @staticmethod
    def load_task_result(path):
        """Load one explicit bounded UTF-8 JSON task result; no source crawl."""
        source = Path(path)
        try:
            size = source.stat().st_size
        except OSError as exc:
            raise ReceiptProducerError(
                "TASK_RESULT_NOT_READABLE", type(exc).__name__) from exc
        if size > MAX_TASK_RESULT_BYTES:
            raise ReceiptProducerError(
                "TASK_RESULT_TOO_LARGE", "task result exceeds 1 MiB")
        try:
            return json.loads(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ReceiptProducerError(
                "TASK_RESULT_INVALID", type(exc).__name__) from exc

    @staticmethod
    def collect_task_result(raw_result):
        """Validate input without inventing tests or review facts."""
        if not isinstance(raw_result, dict):
            raise ReceiptProducerError(
                "TASK_RESULT_INVALID", "task result must be an object")
        unknown = sorted(set(raw_result) - _TASK_RESULT_FIELDS)
        if unknown:
            raise ReceiptProducerError(
                "TASK_RESULT_FIELD_UNSUPPORTED",
                "unsupported task result fields: %s" % ", ".join(unknown))
        for field in ("project_id", "actor", "outcome"):
            if field not in raw_result:
                raise ReceiptProducerError(
                    "TASK_RESULT_FIELD_REQUIRED", "%s is required" % field)
        if raw_result.get("goal_id") is None and raw_result.get("task_id") is None:
            raise ReceiptProducerError(
                "TASK_IDENTITY_REQUIRED", "goal_id or task_id is required")
        for section in _SECTIONS:
            if not isinstance(raw_result.get(section, []), list):
                raise ReceiptProducerError(
                    "TASK_RESULT_INVALID", "%s must be a list" % section)
        return dict(raw_result)

    def collect_git_fact(self):
        """Collect HEAD and complete porcelain status with shell disabled."""
        head = self._git("rev-parse", "HEAD").strip()
        status_text = self._git(
            "status", "--porcelain=v1", "--untracked-files=all")
        status = status_text.splitlines()
        modified_files = []
        for line in status:
            path = line[3:] if len(line) >= 4 else line
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            modified_files.append(path)
        return {
            "head": head,
            "status_porcelain": status,
            "modified_files": modified_files,
        }

    def _git(self, *args):
        try:
            result = subprocess.run(
                ["git", "-C", str(self.repo_root), *args],
                check=False, capture_output=True, text=True, shell=False,
                encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ReceiptProducerError(
                "GIT_FACT_UNAVAILABLE", type(exc).__name__) from exc
        if result.returncode != 0:
            raise ReceiptProducerError(
                "GIT_FACT_UNAVAILABLE", "git %s exit=%d" % (
                    " ".join(args), result.returncode))
        return result.stdout

    def generate_receipt_payload(self, raw_result):
        task = self.collect_task_result(raw_result)
        attribution = interpret_actor(task["actor"])
        actor_role = task.get("actor_role") or attribution["receipt_actor_role"]
        if not actor_role:
            raise ReceiptProducerError(
                "ACTOR_ROLE_REQUIRED",
                "pending Agent requires an explicit non-authoritative receipt role")
        actor_role = actor_role.upper()
        expected_role = attribution.get("receipt_actor_role")
        if expected_role and actor_role != expected_role:
            raise ReceiptProducerError(
                "ACTOR_ROLE_MISMATCH", "actor role conflicts with attribution")

        if actor_role == "READ_ONLY_REVIEWER":
            git_block = {"before": None, "after": None}
            git_fact = None
        else:
            git_fact = self.collect_git_fact()
            git_block = {"before": None, "after": {
                "head": git_fact["head"],
                "status_porcelain": git_fact["status_porcelain"],
            }}

        extensions = dict(task.get("extensions") or {})
        extensions["receipt_producer"] = {
            "producer_version": PRODUCER_VERSION,
            "agent_attribution": attribution,
            "modified_files": [] if git_fact is None else git_fact["modified_files"],
            "authority_effect": "NONE",
        }
        receipt = {
            "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
            "project_id": task["project_id"],
            "goal_id": task.get("goal_id"),
            "task_id": task.get("task_id"),
            "actor": task["actor"],
            "actor_role": actor_role,
            "receipt_type": task.get("receipt_type") or "CONSTRUCTION",
            "baseline": task.get("baseline") or {
                "revision": None, "starting_state": None},
            "outcome": task["outcome"],
            "git": git_block,
            "extensions": extensions,
        }
        for section in _SECTIONS:
            receipt[section] = list(task.get(section) or [])

        preflight = classify_structured_source(
            receipt, project_roots=(str(self.repo_root),))
        if (preflight["classification"] == SECRET_BLOCKED
                or preflight["decision"] == SEMANTIC_INVALID_INPUT):
            raise ReceiptProducerError(
                "SECRET_BLOCKED", "task result was not persisted")
        return normalize_receipt(receipt)

    def submit_gateway(self, receipt, *, transport="CLI"):
        """Submit to the existing Gateway; never approve or ingest."""
        attribution = interpret_actor(receipt.get("actor"))
        if attribution["onboarding_status"] != ENABLED:
            raise ReceiptProducerError(
                "AGENT_PENDING_AUTHORIZATION",
                "pending Agent cannot submit before human registry enablement")
        gateway = self.gateway
        if gateway is None:
            from .orchestrator import OrchestratorGateway
            gateway = OrchestratorGateway()
        return gateway.submit_engineering_receipt(receipt, transport=transport)


def write_receipt(path, receipt, *, force=False):
    """Persist only an already validated receipt, never a raw task result."""
    target = Path(path).resolve()
    if target.exists() and not force:
        raise ReceiptProducerError(
            "RECEIPT_OUTPUT_EXISTS", "refusing to replace receipt output")
    if not target.parent.is_dir():
        raise ReceiptProducerError(
            "RECEIPT_OUTPUT_DIRECTORY_NOT_FOUND", "output directory is missing")
    target.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    return target
