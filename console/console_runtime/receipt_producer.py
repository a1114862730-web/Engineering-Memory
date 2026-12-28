"""Thin compilers for ENGINEERING_FACT_RECEIPT_V1.

The formal MCP path accepts a closed Producer input, resolves Canonical and Git
machine facts, freezes the compiled Receipt, and invokes the existing Gateway.
The older file-based helper remains for offline CLI compatibility only. Neither
path exposes approval, ingest, Journal, or direct Canonical authority.
"""
import json
import subprocess
from pathlib import Path

from ingestion.sensitivity import (SECRET_BLOCKED, SEMANTIC_INVALID_INPUT,
                                   classify_structured_source)
from .actor_registry import interpret_actor
from .projects import (ProjectResolutionError,
                       validate_project_worktree)
from .receipt_schema import ReceiptValidationError, normalize_receipt


PRODUCER_VERSION = "EMH_RECEIPT_PRODUCER_V1"
PRODUCER_INPUT_VERSION = "EMH_RECEIPT_PRODUCER_INPUT_V1"
GIT_EVIDENCE_MODES = frozenset({"NOT_APPLICABLE", "CURRENT_PROJECT_STATE"})
MAX_TASK_RESULT_BYTES = 1024 * 1024
_SECTIONS = (
    "facts", "decisions", "friction", "verification", "unresolved",
    "next_actions", "constraints", "evidence",
)
_TASK_RESULT_FIELDS = frozenset({
    "project_id", "goal_id", "task_id", "actor", "actor_role",
    "receipt_type", "baseline", "outcome", "extensions", *_SECTIONS,
})
PRODUCER_REQUIRED_FIELDS = frozenset({
    "producer_input_version", "project_id", "goal_id", "task_id",
    "executor", "receipt_type", "outcome", "git_evidence_mode", *_SECTIONS,
})
PRODUCER_OPTIONAL_FIELDS = frozenset({
    "baseline_starting_state", "extensions", "working_dir", "submission_key",
})
MACHINE_OWNED_FIELDS = frozenset({
    "receipt_version", "receipt_id", "baseline", "git",
    "canonical_revision", "candidate_id", "checkpoint_id",
    "transport_actor", "room_id", "canonical_room_id",
})
_EXECUTOR_FIELDS = frozenset({"actor", "actor_role"})
_PRODUCER_PRE_INTAKE_GATEWAY_REJECTIONS = frozenset({
    "SECRET_BLOCKED", "ACTOR_NOT_REGISTERED", "ACTOR_DISABLED",
    "OBSERVATION_REQUIRED", "INVALID_OBSERVATION",
})


class _FrozenDict(dict):
    """A dict-compatible immutable value for the existing Receipt validator."""

    def _immutable(self, *_args, **_kwargs):
        raise TypeError("compiled receipt is immutable")

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = \
        _immutable


class _FrozenList(list):
    """A list-compatible immutable value for the existing Receipt validator."""

    def _immutable(self, *_args, **_kwargs):
        raise TypeError("compiled receipt is immutable")

    __setitem__ = __delitem__ = __iadd__ = __imul__ = append = clear = extend = \
        insert = pop = remove = reverse = sort = _immutable


def _freeze(value):
    if isinstance(value, dict):
        return _FrozenDict({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return _FrozenList(_freeze(item) for item in value)
    return value


class ReceiptProducerError(ValueError):
    def __init__(self, code, message, *, stage="PARSE", field_path=None,
                 rule_id=None):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.field_path = field_path
        self.rule_id = rule_id or code


def _producer_failure(error):
    diagnostic = {"field_path": error.field_path, "rule_id": error.rule_id}
    if error.rule_id == "BASELINE_STARTING_STATE_OBJECT":
        # Only constant guidance may cross the boundary. Never echo the input.
        diagnostic.update(
            expected_type="object", optional=True, automatic_retry=False,
            next_action="STOP_AND_REVIEW_INPUT",
            guidance=(
                "Stop. Do not resubmit automatically. For a new request, omit "
                "baseline_starting_state when unused or supply a JSON object "
                "such as {}. Do not send a string, array or null."))
    return {
        "transport_status": "OK",
        "ingestion_status": "REJECTED",
        "producer_status": "PRODUCER_REJECTED",
        "producer_stage": error.stage,
        "reason_code": error.code,
        "diagnostic": diagnostic,
        "candidate_id": None,
        "candidate_created": False,
        "canonical_effect": "NONE",
    }


def _schema_field_path(code):
    return {
        "INVALID_ACTOR_ROLE": "executor.actor_role",
        "INVALID_OUTCOME": "outcome.result",
        "INVALID_PROJECT": "project_id",
        "INVALID_RECEIPT_TYPE": "receipt_type",
        "TASK_IDENTITY_REQUIRED": "goal_id",
        "ROLE_GIT_CONFLICT": "git_evidence_mode",
    }.get(code)


class ReceiptInputCompiler:
    """Compile closed semantic input into one immutable full Receipt."""

    def __init__(self, gateway):
        self.gateway = gateway

    @staticmethod
    def _parse(raw_input):
        if not isinstance(raw_input, dict):
            raise ReceiptProducerError(
                "INVALID_PRODUCER_INPUT", "producer input must be an object",
                field_path=None, rule_id="PRODUCER_INPUT_OBJECT_REQUIRED")
        forbidden = sorted(set(raw_input) & MACHINE_OWNED_FIELDS)
        if forbidden:
            raise ReceiptProducerError(
                "MACHINE_FIELD_FORBIDDEN",
                "caller supplied a machine-owned field",
                field_path=forbidden[0], rule_id="MACHINE_FIELD_OWNERSHIP")
        unknown = sorted(
            set(raw_input) - PRODUCER_REQUIRED_FIELDS - PRODUCER_OPTIONAL_FIELDS)
        if unknown:
            raise ReceiptProducerError(
                "UNKNOWN_PRODUCER_FIELD", "producer input is closed",
                field_path=unknown[0], rule_id="PRODUCER_INPUT_CLOSED")
        missing = sorted(PRODUCER_REQUIRED_FIELDS - set(raw_input))
        if missing:
            raise ReceiptProducerError(
                "MISSING_PRODUCER_FIELD", "producer input is incomplete",
                field_path=missing[0], rule_id="PRODUCER_REQUIRED_FIELD")
        if raw_input.get("producer_input_version") != PRODUCER_INPUT_VERSION:
            raise ReceiptProducerError(
                "UNKNOWN_PRODUCER_VERSION", "unsupported producer input version",
                field_path="producer_input_version",
                rule_id="PRODUCER_INPUT_VERSION")
        executor = raw_input.get("executor")
        if not isinstance(executor, dict):
            raise ReceiptProducerError(
                "INVALID_PRODUCER_INPUT", "executor must be an object",
                field_path="executor", rule_id="EXECUTOR_OBJECT_REQUIRED")
        executor_unknown = sorted(set(executor) - _EXECUTOR_FIELDS)
        if executor_unknown:
            raise ReceiptProducerError(
                "UNKNOWN_PRODUCER_FIELD", "executor input is closed",
                field_path="executor.%s" % executor_unknown[0],
                rule_id="EXECUTOR_INPUT_CLOSED")
        executor_missing = sorted(_EXECUTOR_FIELDS - set(executor))
        if executor_missing:
            raise ReceiptProducerError(
                "MISSING_PRODUCER_FIELD", "executor input is incomplete",
                field_path="executor.%s" % executor_missing[0],
                rule_id="EXECUTOR_REQUIRED_FIELD")
        mode = raw_input.get("git_evidence_mode")
        if mode not in GIT_EVIDENCE_MODES:
            raise ReceiptProducerError(
                "INVALID_GIT_EVIDENCE_MODE", "unsupported Git evidence mode",
                field_path="git_evidence_mode", rule_id="GIT_EVIDENCE_MODE_ENUM")
        working_dir = raw_input.get("working_dir")
        if working_dir is not None:
            if (not isinstance(working_dir, str) or not working_dir.strip()
                    or len(working_dir) > 4096):
                raise ReceiptProducerError(
                    "INVALID_WORKING_DIRECTORY",
                    "working_dir must be bounded non-empty text",
                    field_path="working_dir",
                    rule_id="WORKING_DIRECTORY_LOCATOR")
            if mode != "CURRENT_PROJECT_STATE":
                raise ReceiptProducerError(
                    "WORKING_DIRECTORY_REQUIRES_GIT_EVIDENCE",
                    "working_dir requires CURRENT_PROJECT_STATE",
                    field_path="working_dir",
                    rule_id="WORKING_DIRECTORY_GIT_EVIDENCE_REQUIRED")
        starting_state = raw_input.get("baseline_starting_state", {})
        if not isinstance(starting_state, dict):
            raise ReceiptProducerError(
                "INVALID_PRODUCER_INPUT",
                "baseline_starting_state must be an object",
                field_path="baseline_starting_state",
                rule_id="BASELINE_STARTING_STATE_OBJECT")
        return raw_input

    def _canonical_revision(self, project_id):
        try:
            context = self.gateway.project_context(project_id)
        except Exception as exc:
            raise ReceiptProducerError(
                "CANONICAL_REVISION_UNAVAILABLE",
                "current project Canonical revision is unavailable",
                stage="MACHINE_FACT_RESOLUTION", field_path="project_id",
                rule_id="FRESH_PROJECT_CANONICAL_REVISION_REQUIRED") from exc
        revision = context.get("canonical_revision") \
            if isinstance(context, dict) and context.get("status") == "OK" \
            else None
        if not isinstance(revision, str) or not revision.startswith("journal:"):
            raise ReceiptProducerError(
                "CANONICAL_REVISION_UNAVAILABLE",
                "current project Canonical revision is unavailable",
                stage="MACHINE_FACT_RESOLUTION", field_path="project_id",
                rule_id="FRESH_PROJECT_CANONICAL_REVISION_REQUIRED")
        return revision

    def _git_root(self, project_id, working_dir=None):
        try:
            binding = validate_project_worktree(
                project_id, working_dir=working_dir,
                # Split workspaces keep project mappings in config. A legacy
                # gateway without a separate config root uses its run folder.
                run_dir_path=str(getattr(self.gateway, "config_root", self.gateway.run_dir)))
        except ProjectResolutionError as exc:
            raise ReceiptProducerError(
                ("PROJECT_GIT_ROOT_UNAVAILABLE" if working_dir is None
                 else "PROJECT_WORKTREE_INVALID"),
                "registered Project worktree could not be validated",
                stage="MACHINE_FACT_RESOLUTION",
                field_path=("project_id" if working_dir is None
                            else "working_dir"),
                rule_id="REGISTERED_PROJECT_WORKTREE_REQUIRED") from exc
        return binding["root"]

    @staticmethod
    def _git(root, *args):
        try:
            result = subprocess.run(
                ["git", "-C", str(root), *args], check=False,
                capture_output=True, text=True, shell=False, timeout=10,
                encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError) as exc:
            raise ReceiptProducerError(
                "GIT_FACT_UNAVAILABLE", "Git machine fact is unavailable",
                stage="MACHINE_FACT_RESOLUTION", field_path="git_evidence_mode",
                rule_id="GIT_MACHINE_PROBE_REQUIRED") from exc
        if result.returncode != 0:
            raise ReceiptProducerError(
                "GIT_FACT_UNAVAILABLE", "Git machine fact is unavailable",
                stage="MACHINE_FACT_RESOLUTION", field_path="git_evidence_mode",
                rule_id="GIT_MACHINE_PROBE_REQUIRED")
        return result.stdout

    def _git_block(self, project_id, mode, working_dir=None):
        if mode == "NOT_APPLICABLE":
            return {"before": None, "after": None}, None
        root = self._git_root(project_id, working_dir)
        head = self._git(root, "rev-parse", "HEAD").strip()
        status = self._git(
            root, "status", "--porcelain=v1", "--untracked-files=all")
        return {
            "before": None,
            "after": {"head": head, "status_porcelain": status.splitlines()},
        }, str(root)

    def _compile(self, source):
        project_id = source["project_id"]
        revision = self._canonical_revision(project_id)
        git_block, selected_root = self._git_block(
            project_id, source["git_evidence_mode"], source.get("working_dir"))
        executor = source["executor"]
        receipt = {
            "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
            "project_id": project_id,
            "goal_id": source["goal_id"],
            "task_id": source["task_id"],
            "actor": executor["actor"],
            "actor_role": executor["actor_role"],
            "receipt_type": source["receipt_type"],
            "baseline": {
                "revision": revision,
                "starting_state": source.get("baseline_starting_state", {}),
            },
            "outcome": source["outcome"],
            "git": git_block,
            "extensions": source.get("extensions", {}),
        }
        for section in _SECTIONS:
            receipt[section] = source[section]
        try:
            normalized, digest = normalize_receipt(receipt)
        except ReceiptValidationError as exc:
            raise ReceiptProducerError(
                exc.code, "compiled Receipt failed shared schema validation",
                stage="PRE_INTAKE_VALIDATION",
                field_path=_schema_field_path(exc.code),
                rule_id=exc.code) from exc
        return _freeze(normalized), digest, selected_root

    def compile(self, raw_input):
        receipt, digest, _selected_root = self._compile(self._parse(raw_input))
        return receipt, digest

    def compile_for_submit(self, raw_input):
        """Freeze Receipt and normalized worktree selection from one parse."""
        return self._compile(self._parse(raw_input))


def submit_receipt_input(gateway, raw_input, *, transport="MCP",
                         transport_actor=None):
    """Strictly dispatch full Receipts or Producer input through one MCP tool."""
    if not isinstance(raw_input, dict):
        return _producer_failure(ReceiptProducerError(
            "INPUT_DISCRIMINATOR_REQUIRED", "receipt input must be an object",
            field_path=None, rule_id="RECEIPT_INPUT_OBJECT_REQUIRED"))
    has_receipt = "receipt_version" in raw_input
    has_producer = "producer_input_version" in raw_input
    if has_receipt and has_producer:
        return _producer_failure(ReceiptProducerError(
            "AMBIGUOUS_INPUT_DISCRIMINATOR", "input discriminator is ambiguous",
            field_path="producer_input_version",
            rule_id="SINGLE_INPUT_DISCRIMINATOR_REQUIRED"))
    if has_receipt:
        return gateway.submit_engineering_receipt(
            raw_input, transport=transport, transport_actor=transport_actor)
    if not has_producer:
        return _producer_failure(ReceiptProducerError(
            "INPUT_DISCRIMINATOR_REQUIRED", "input discriminator is missing",
            field_path=None, rule_id="INPUT_DISCRIMINATOR_REQUIRED"))
    try:
        if "submission_key" in raw_input:
            from .submission_identity import submit_keyed
            return submit_keyed(gateway, raw_input, transport=transport,
                                transport_actor=transport_actor,
                                compiler=ReceiptInputCompiler(gateway))
        compiled, _digest, selected_root = \
            ReceiptInputCompiler(gateway).compile_for_submit(raw_input)
    except ReceiptProducerError as exc:
        return _producer_failure(exc)
    result = gateway.submit_engineering_receipt(
        compiled, transport=transport, transport_actor=transport_actor,
        working_dir=selected_root)
    if (isinstance(result, dict)
            and result.get("ingestion_status") == "REJECTED"
            and result.get("candidate_id") is None
            and result.get("reason_code") in
                _PRODUCER_PRE_INTAKE_GATEWAY_REJECTIONS):
        result["producer_status"] = "PRODUCER_REJECTED"
        result["producer_stage"] = "PRE_INTAKE_VALIDATION"
        result["candidate_created"] = False
        result["canonical_effect"] = "NONE"
        diagnostic = result.get("diagnostic") or {}
        field_path = diagnostic.get("field_path")
        result["diagnostic"] = {
            **(diagnostic if field_path == "actor" else {}),
            "field_path": "executor.actor" if field_path == "actor" else field_path,
            "rule_id": diagnostic.get("rule_id") or result["reason_code"],
        }
    return result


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
                encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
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
        actor_role = task.get("actor_role")
        if not actor_role:
            raise ReceiptProducerError(
                "ACTOR_ROLE_REQUIRED",
                "task result requires an explicit receipt execution role")
        actor_role = actor_role.upper()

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
