"""Local HTTP API（GOAL-EMH-9 §22/§23）。

- 服务只绑定 127.0.0.1（server.py 强制；本模块不再绑定）；
- Canonical write endpoint（POST /api/candidates*）：X-EMH-Write-Token +
  Origin 校验（§23）——拒绝则 401/403，token 永不进日志/报告/candidate；
- 读端点全部 read-only（Recall 零副作用 §21）；
- 静态前端由 FastAPI 单端口 serve（build 产物，缺省返回提示）。
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import json
import logging
import multiprocessing
import os
from pathlib import Path
import threading
import time
import uuid

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .canonical import CanonicalSession
from .candidate_store import CandidateStore
from .health import build_health
from .paths import canonical_root, readmodel_dir, run_dir
from .projects import ProjectResolutionError, known_projects, resolve_project
from .recall import RecallEngine, RecallError
from .security import SecurityError, TOKEN_HEADER, verify_origin, verify_token
from .write_loop import ApprovalBindingError, WriteLoop, WriteLoopError


def _health_child(sender, paths):
    """Ephemeral read-only job: no listener, scheduler, credentials or writer."""
    try:
        sender.send((True, build_health(**paths)))
    except Exception as exc:
        sender.send((False, type(exc).__name__))
    finally:
        sender.close()


_HEALTH_RESULT_SECONDS = 110
_HEALTH_CLEANUP_SECONDS = 5
_HEALTH_EXIT_GRACE_SECONDS = .5


class _HealthCleanupError(RuntimeError):
    """Terminal, visible quarantine: never admit another unaccounted worker."""

    def __init__(self, errors, resources, request_error=None, worker_pid=None):
        super().__init__("DEEP_HEALTH_CLEANUP_UNCONFIRMED: " + ",".join(errors))
        # Retain ownership if OS cleanup could not be confirmed. No PID lookup,
        # resident restart, background retry, or premature admission is allowed.
        self.resources = resources
        self.request_error = request_error
        self.quarantine = {
            "reasons": tuple(errors), "resources": resources,
            "worker_pid": worker_pid,
        }


def _isolated_health(paths):
    # A CPU-heavy legal replay must not compete for the Console interpreter's
    # GIL. Spawn creates its OWN existing read-only sessions; no live object is
    # shared across threads/processes. One child exists only for this check.
    result_deadline = time.monotonic() + _HEALTH_RESULT_SECONDS
    final_deadline = result_deadline + _HEALTH_CLEANUP_SECONDS
    receiver = sender = child = reader = None
    received = threading.Event()
    message = []
    request_error = None

    def receive():
        # poll() only proves readable bytes, NOT a complete framed payload.
        # Keep recv off the lifecycle supervisor so a partial frame is bounded
        # too. Reaping the sole sender unblocks EOF before the reader is joined.
        try:
            message.append(receiver.recv())
        except Exception as exc:
            message.append(type(exc).__name__)
        finally:
            received.set()

    try:
        context = multiprocessing.get_context("spawn")
        receiver, sender = context.Pipe(duplex=False)
        child = context.Process(target=_health_child, args=(sender, paths),
                                daemon=True)
        child.start()
        sender.close()
        reader = threading.Thread(target=receive, name="console-health-ipc", daemon=True)
        reader.start()
        while not received.is_set():
            remaining = result_deadline - time.monotonic()
            if remaining <= 0:
                raise HTTPException(504, "DEEP_HEALTH_WORKER_DEADLINE",
                                    headers={"Retry-After": "3"})
            received.wait(min(.05, remaining))
            if not received.is_set() and child.exitcode is not None:
                raise RuntimeError("DEEP_HEALTH_NO_PAYLOAD")
        payload = message[0]
        if (not isinstance(payload, tuple) or len(payload) != 2
                or type(payload[0]) is not bool
                or not isinstance(payload[1], dict if payload[0] else str)):
            raise RuntimeError("DEEP_HEALTH_INVALID_PAYLOAD")
        ok, result = payload
        if not ok:
            # Worker messages are diagnostics, never an arbitrary error body.
            raise RuntimeError("DEEP_HEALTH_FAILED")
        return result
    except HTTPException as exc:
        request_error = exc
        raise
    finally:
        cleanup_deadline = min(final_deadline,
                               time.monotonic() + _HEALTH_CLEANUP_SECONDS)
        # Snapshot diagnostic metadata before successful Process.close() makes
        # its properties inaccessible; it is never used as ownership authority.
        worker_pid = child.pid if child is not None else None
        errors = []

        def attempt(label, operation):
            try:
                operation()
                return True
            except Exception as exc:
                errors.append(label + ":" + type(exc).__name__)
                return False

        def remaining():
            return max(0, cleanup_deadline - time.monotonic())

        def join_for(seconds):
            return attempt("join", lambda: child.join(min(seconds, remaining())))

        # Closing the parent's sender also handles partial spawn failures.
        sender_closed = sender is None or attempt("sender_close", sender.close)
        reaped = child is None or child.pid is None
        if child is not None and child.pid is not None:
            joined = join_for(_HEALTH_EXIT_GRACE_SECONDS)
            if child.exitcode is None:
                attempt("terminate", child.terminate)
                joined = join_for(min(2, remaining() / 2))
            if child.exitcode is None:
                attempt("kill", child.kill)
                joined = join_for(remaining() / 2)
            # Retry a failed join once even when termination already completed.
            if not joined and child.exitcode is not None:
                joined = join_for(0)
            reaped = joined and child.exitcode is not None
        reader_done = reader is None or reader.ident is None
        if not reader_done:
            attempt("reader_join", lambda: reader.join(remaining()))
            reader_done = not reader.is_alive()
        # Never close a Connection under a live reader. Such an OS failure is
        # quarantined with retained ownership instead of accumulating threads.
        receiver_closed = receiver is None
        if receiver is not None and reader_done:
            receiver_closed = attempt("receiver_close", receiver.close)
        child_closed = child is None
        if child is not None and reaped:
            child_closed = attempt("process_close", child.close)
        if not (reaped and reader_done and sender_closed and receiver_closed and child_closed):
            raise _HealthCleanupError(errors or ["resources_still_active"],
                                      (child, reader, receiver, sender), request_error,
                                      worker_pid)
        if errors:
            logging.getLogger(__name__).warning("DEEP_HEALTH_CLEANUP_RECOVERED: %s",
                                               ",".join(errors))


class _HealthWork:
    """One actual check, no queue; cancellation never releases running work."""

    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=1,
                                           thread_name_prefix="console-health")
        self.future = None
        self.quarantine = None
        self.closed = False

    def _execute(self, check):
        # Commit retained lifecycle state in the same executor thread before
        # its owner future completes, independently of the request exception.
        try:
            return check()
        except _HealthCleanupError as exc:
            self.quarantine = exc.quarantine
            if exc.request_error is not None:
                exc.request_error.headers = {
                    key: value for key, value in (exc.request_error.headers or {}).items()
                    if key.lower() != "retry-after"
                }
                raise exc.request_error from None
            raise

    async def run(self, check, timeout=120):
        # Admission happens on the application's event loop, before any await.
        # Observe completion once, BEFORE quarantine. If the executor completes
        # between these reads, reject as busy or quarantined; never admit from a
        # stale clear marker paired with a newer completed-future observation.
        in_flight = self.future is not None and not self.future.done()
        if self.quarantine is not None:
            headers = {
                "X-EMH-Health-State": "DEEP_HEALTH_CLEANUP_UNCONFIRMED",
                "X-EMH-Health-Terminal": "true",
                "X-EMH-Health-Cleanup-Reasons": ",".join(self.quarantine["reasons"]),
            }
            if self.quarantine["worker_pid"] is not None:
                headers["X-EMH-Health-Worker-Pid"] = str(self.quarantine["worker_pid"])
            raise HTTPException(503, "DEEP_HEALTH_CLEANUP_UNCONFIRMED",
                                headers=headers)
        if self.closed or in_flight:
            raise HTTPException(503, "DEEP_HEALTH_BUSY", headers={"Retry-After": "3"})
        self.future = self.executor.submit(self._execute, check)
        wrapped = asyncio.wrap_future(self.future)
        # A disconnected caller must not leave an unobserved exception warning.
        wrapped.add_done_callback(lambda f: None if f.cancelled() else f.exception())
        try:
            return await asyncio.wait_for(asyncio.shield(wrapped), timeout)
        except asyncio.TimeoutError:
            raise HTTPException(504, "DEEP_HEALTH_STILL_RUNNING",
                                headers={"Retry-After": "3"})

    def close(self):
        self.closed = True
        self.executor.shutdown(wait=False, cancel_futures=True)

# ---------------------------------------------------------------------------
# 请求体模型
# ---------------------------------------------------------------------------
class SourceSpec(BaseModel):
    type: str = Field(..., pattern="^(git|file)$")
    repo_root: str = None
    commit_revision: str = None
    relative_path: str = None
    path: str = None
    source_type: str = None


class CandidateCreate(BaseModel):
    candidate_type: str
    claim: str
    claim_domain: str = None
    source: SourceSpec
    project_id: str = None
    working_dir: str = None
    sensitivity_hint: str = None
    confidence: str = "MEDIUM"
    authority_level: str = None
    verification_status: str = None
    note: str = None


class CandidateApprove(BaseModel):
    candidate_digest: str
    review_packet_digest: str
    approved_by: str = "console-user"
    note: str = None


class CandidateReject(BaseModel):
    reason: str


class RecallPreview(BaseModel):
    query: str
    project_id: str = None
    intent: str = "CURRENT_CONTEXT"
    budget: int = 8000
    include_history: bool = False
    include_provenance: bool = False


# ---------------------------------------------------------------------------
# 依赖
# ---------------------------------------------------------------------------
def _write_guard(request: Request):
    """Canonical write endpoint 守卫：token + Origin（§23）。"""
    try:
        verify_origin(request.headers.get("Origin"))
        verify_token(request.headers.get(TOKEN_HEADER))
    except SecurityError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    return True


def create_app(canonical_root_dir=None, run_dir_path=None,
               readmodel_dir_path=None, static_dir=None, tokenizer="trigram"):
    """FastAPI app 工厂（测试与生产共用；路径可用 env 覆盖）。"""
    data_dir = str(Path(canonical_root_dir or canonical_root()).resolve())
    run_path = Path(run_dir_path or run_dir())
    rm_dir = Path(readmodel_dir_path or readmodel_dir())

    health_work = _HealthWork()

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            health_work.close()

    app = FastAPI(title="EMH Console V1", version="0.1.0", lifespan=lifespan,
                  docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.state.health_work = health_work
    instance = {
        "service": "EMH_CONSOLE", "pid": os.getpid(),
        "incarnation": uuid.uuid4().hex,
        "console_root": str(Path(__file__).resolve().parents[1]),
        "run_root": str(run_path.resolve()), "canonical_root": data_dir,
    }

    def get_loop():
        return WriteLoop(canonical_root_dir=data_dir, run_dir_path=str(run_path),
                         readmodel_dir_path=str(rm_dir))

    def get_recall():
        return RecallEngine(data_dir, tokenizer=tokenizer, client_view=True)

    def get_store():
        return CandidateStore(run_path / "candidates.jsonl")

    # ------------------------------------------------------------------
    # 读端点
    # ------------------------------------------------------------------
    @app.get("/api/ready")
    async def api_ready(nonce: str):
        # Executed by the SAME ASGI event loop as the Console, not a sidecar.
        # This is response ability only; it makes no Canonical health assertion.
        if len(nonce) != 32 or any(c not in "0123456789abcdef" for c in nonce):
            raise HTTPException(400, "INVALID_PROBE_NONCE")
        return JSONResponse({**instance, "status": "RESPONSIVE", "nonce": nonce},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/health")
    async def api_health():
        return await health_work.run(lambda: _isolated_health({
            "canonical_root_dir": data_dir, "run_dir_path": str(run_path),
            "readmodel_dir_path": str(rm_dir)}))

    @app.get("/api/projects")
    def api_projects():
        with CanonicalSession(data_dir) as canon:
            canon.require_current_projection()
            return {"projects": known_projects(canonical=canon)}

    @app.get("/api/rooms")
    def api_rooms():
        with CanonicalSession(data_dir) as canon:
            canon.require_current_projection()
            return {"rooms": canon.rooms()}

    @app.get("/api/memories")
    def api_memories(project_id: str = None, room_id: str = None,
                     memory_type: str = None, status: str = None,
                     source_type: str = None, claim_domain: str = None,
                     limit: int = 200):
        with CanonicalSession(data_dir) as canon:
            canon.require_current_projection()
            entities = canon.entities_by_type("MEMORY")
            if project_id is not None:
                room_ids = {r["room_id"] for r in canon.project_rooms(project_id)}
                room_ids.add(canon.global_room()["room_id"])
                entities = [e for e in entities if e.get("room_id") in room_ids]
            if room_id is not None:
                entities = [e for e in entities if e.get("room_id") == room_id]
            if memory_type is not None:
                entities = [e for e in entities if e.get("memory_type") == memory_type]
            if status is not None:
                entities = [e for e in entities if e.get("status") == status]
            entities = _filter_by_provenance(canon, entities, source_type, claim_domain)
            entities.sort(key=lambda e: e["memory_id"])
            return {"entities": entities[-limit:]}

    @app.get("/api/memories/{entity_id}")
    def api_memory(entity_id: str):
        with CanonicalSession(data_dir) as canon:
            canon.require_current_projection()
            entity = canon.get_entity(entity_id)
            if entity is None or "memory_id" not in entity:
                raise HTTPException(404, "memory 不存在: %s" % entity_id)
            return entity

    @app.get("/api/decisions")
    def api_decisions(project_id: str = None, decision_status: str = None,
                      limit: int = 200):
        with CanonicalSession(data_dir) as canon:
            canon.require_current_projection()
            entities = canon.entities_by_type("DECISION")
            if project_id is not None:
                room_ids = {r["room_id"] for r in canon.project_rooms(project_id)}
                room_ids.add(canon.global_room()["room_id"])
                entities = [e for e in entities if e.get("room_id") in room_ids]
            if decision_status is not None:
                entities = [e for e in entities
                            if e.get("decision_status") == decision_status]
            entities.sort(key=lambda e: e["decision_id"])
            return {"entities": entities[-limit:]}

    @app.get("/api/decisions/{decision_id}")
    def api_decision(decision_id: str):
        with CanonicalSession(data_dir) as canon:
            canon.require_current_projection()
            entity = canon.get_entity(decision_id)
            if entity is None or "decision_id" not in entity:
                raise HTTPException(404, "decision 不存在: %s" % decision_id)
            return entity

    @app.get("/api/decisions/{decision_id}/lineage")
    def api_decision_lineage(decision_id: str):
        with CanonicalSession(data_dir) as canon:
            canon.require_current_projection()
            return _decision_lineage(canon, decision_id)

    @app.get("/api/incidents")
    def api_incidents(limit: int = 200):
        with CanonicalSession(data_dir) as canon:
            canon.require_current_projection()
            entities = canon.entities_by_type("INCIDENT")
            entities.sort(key=lambda e: e["incident_id"])
            return {"entities": entities[-limit:]}

    @app.get("/api/relations")
    def api_relations(entity_id: str = None):
        with CanonicalSession(data_dir) as canon:
            canon.require_current_projection()
            rels = canon.entities_by_type("RELATION")
            if entity_id is not None:
                rels = [r for r in rels if entity_id in (
                    r.get("from_entity_id"), r.get("to_entity_id"))]
            rels.sort(key=lambda r: r["relation_id"])
            return {"entities": rels}

    @app.get("/api/timeline")
    def api_timeline(limit: int = 300):
        with CanonicalSession(data_dir) as canon:
            canon.require_current_projection()
            events = _journal_events(canon, limit)
            return {"events": events}

    @app.get("/api/candidates")
    def api_candidates(status: str = None, candidate_type: str = None):
        store = get_store()
        return {"candidates": store.all(status=status, candidate_type=candidate_type)}

    @app.get("/api/candidates/{candidate_id}")
    def api_candidate(candidate_id: str):
        store = get_store()
        candidate = store.get(candidate_id)
        if candidate is None:
            raise HTTPException(404, "candidate 不存在: %s" % candidate_id)
        return candidate

    @app.get("/api/candidates/{candidate_id}/evidence")
    def api_candidate_evidence(candidate_id: str):
        """证据源文本（用户主动查看；不写日志）。"""
        store = get_store()
        loop = get_loop()
        candidate = store.get(candidate_id)
        if candidate is None:
            raise HTTPException(404, "candidate 不存在: %s" % candidate_id)
        envelope = candidate.get("envelope")
        if envelope is None:
            try:
                envelope = loop._fetch_envelope(
                    candidate["intake_source"], candidate["room_id"],
                    candidate.get("sensitivity_hint"))
            except Exception as exc:
                raise HTTPException(422, "证据重建失败: %r" % (exc,))
        text = _envelope_text(envelope)
        return {"candidate_id": candidate_id,
                "source_ref": envelope["source_ref"],
                "source_revision": envelope["source_revision"],
                "source_type": envelope["source_type"],
                "content_hash": envelope["source_content_hash"],
                "char_count": len(text), "text": text}

    @app.post("/api/recall/preview", dependencies=[Depends(_write_guard)])
    def api_recall_preview(body: RecallPreview):
        """Recall 预览（读端点；token 校验保持与写链一致的成本）。"""
        try:
            return get_recall().recall(body.model_dump(exclude_none=True))
        except RecallError as exc:
            raise HTTPException(400, str(exc))

    # ------------------------------------------------------------------
    # 写端点（token + Origin 守卫；§15 禁止 UI 直接写 Journal/SQLite/FTS）
    # ------------------------------------------------------------------
    @app.post("/api/candidates", dependencies=[Depends(_write_guard)])
    def api_candidate_create(body: CandidateCreate):
        loop = get_loop()
        try:
            if body.source.type == "git":
                if not (body.source.repo_root and body.source.commit_revision
                        and body.source.relative_path):
                    raise WriteLoopError("git source 需要 repo_root/commit_revision/relative_path")
                candidate = loop.intake_git(
                    body.source.repo_root, body.source.commit_revision,
                    body.source.relative_path,
                    candidate_type=body.candidate_type, claim=body.claim,
                    claim_domain=body.claim_domain,
                    project_id=body.project_id, working_dir=body.working_dir,
                    sensitivity_hint=body.sensitivity_hint,
                    confidence=body.confidence,
                    authority_level=body.authority_level,
                    verification_status=body.verification_status,
                    note=body.note)
            else:
                if not body.source.path:
                    raise WriteLoopError("file source 需要 path")
                candidate = loop.intake_file(
                    body.source.path,
                    source_type=body.source.source_type or "DOCUMENT",
                    candidate_type=body.candidate_type, claim=body.claim,
                    claim_domain=body.claim_domain,
                    project_id=body.project_id, working_dir=body.working_dir,
                    sensitivity_hint=body.sensitivity_hint,
                    confidence=body.confidence,
                    authority_level=body.authority_level,
                    verification_status=body.verification_status,
                    note=body.note)
            return {"candidate": candidate, "status": "DETECTED"}
        except ProjectResolutionError as exc:
            raise HTTPException(400, str(exc))
        except WriteLoopError as exc:
            raise HTTPException(422, str(exc))

    @app.post("/api/candidates/{candidate_id}/prepare",
              dependencies=[Depends(_write_guard)])
    def api_candidate_prepare(candidate_id: str):
        try:
            return get_loop().prepare(candidate_id)
        except WriteLoopError as exc:
            raise HTTPException(422, str(exc))

    @app.post("/api/candidates/{candidate_id}/approve",
              dependencies=[Depends(_write_guard)])
    def api_candidate_approve(candidate_id: str, body: CandidateApprove):
        try:
            return get_loop().approve(
                candidate_id,
                candidate_digest_confirm=body.candidate_digest,
                review_packet_digest_confirm=body.review_packet_digest,
                approved_by=body.approved_by, approval_note=body.note)
        except ApprovalBindingError as exc:
            raise HTTPException(409, str(exc),
                                headers={"X-EMH-Stale": "1"})
        except WriteLoopError as exc:
            raise HTTPException(422, str(exc))

    @app.post("/api/candidates/{candidate_id}/reject",
              dependencies=[Depends(_write_guard)])
    def api_candidate_reject(candidate_id: str, body: CandidateReject):
        try:
            return get_loop().reject(candidate_id, body.reason)
        except WriteLoopError as exc:
            raise HTTPException(422, str(exc))

    # ------------------------------------------------------------------
    # 静态前端（build 产物；单端口）
    # ------------------------------------------------------------------
    if static_dir is not None and Path(static_dir).is_dir():
        dist = Path(static_dir)
        assets = dist / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        @app.get("/")
        def index():
            return FileResponse(str(dist / "index.html"))

        @app.get("/{path:path}")
        def spa(path: str):
            target = (dist / path).resolve()
            if target.is_file() and str(target).startswith(str(dist.resolve())):
                return FileResponse(str(target))
            return FileResponse(str(dist / "index.html"))
    else:
        @app.get("/")
        def index_dev():
            return JSONResponse(
                {"note": "frontend build 产物缺失；请先构建 UI（npm run build）",
                 "static_dir": str(static_dir)}, status_code=404)

    return app


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _filter_by_provenance(canon, entities, source_type=None, claim_domain=None):
    if source_type is None and claim_domain is None:
        return entities
    out = []
    for entity in entities:
        provs = [canon.get_entity(r)
                 for r in (entity.get("provenance_refs") or [])
                 if canon.get_entity(r) is not None]
        if source_type is not None and not any(
                p.get("source_type") == source_type for p in provs):
            continue
        if claim_domain is not None and not any(
                p.get("claim_domain") == claim_domain for p in provs):
            continue
        out.append(entity)
    return out


def _decision_lineage(canon, decision_id):
    decision = canon.get_entity(decision_id)
    if decision is None or "decision_id" not in decision:
        raise HTTPException(404, "decision 不存在: %s" % decision_id)
    relations = [r for r in canon.entities_by_type("RELATION")
                 if r.get("status") == "ACTIVE"]
    steps = []
    current = decision_id
    seen = {current}
    for _depth in range(8):
        nxt = None
        for rel in relations:
            if rel.get("relation_type") == "SUPERSEDES" \
                    and rel.get("from_entity_id") == current:
                target = rel.get("to_entity_id")
                if target in seen:
                    break
                nxt = {"superseded_decision": current,
                       "superseded_by": target,
                       "relation_id": rel["relation_id"]}
                seen.add(target)
                current = target
                break
        if nxt is None:
            break
        steps.append(nxt)
    # 挂 evidence / provenance / incident
    detail = {"decision": decision,
              "relations": [r for r in relations if decision_id in (
                  r.get("from_entity_id"), r.get("to_entity_id"))],
              "provenance": [canon.get_entity(p) for p in
                             (decision.get("provenance_refs") or [])
                             if canon.get_entity(p) is not None],
              "incidents": [canon.get_entity(i) for i in
                            (decision.get("related_incidents") or [])
                            if canon.get_entity(i) is not None]}
    return {"decision_id": decision_id, "lineage": steps, "detail": detail}


def _journal_events(canon, limit):
    """journal read-only 重放 -> timeline 项（recorded_at/occurred_at 区分）。"""
    from runtime.journal import JournalStore
    events, _head, _stats = JournalStore(canon.data_dir).load(read_only=True)
    out = []
    for ev in events[-limit:]:
        payload = ev.get("payload") or {}
        out.append({
            "sequence_number": ev["sequence_number"],
            "event_id": ev["event_id"],
            "event_type": ev["event_type"],
            "recorded_at": ev.get("recorded_at"),
            "occurred_at": ev.get("occurred_at"),
            "producer": ev.get("producer"),
            "actor": ev.get("actor"),
            "entity_type": payload.get("entity_type"),
            "entity_id": payload.get("entity_id"),
            "changes": payload.get("changes"),
        })
    return out


def _envelope_text(envelope):
    from ingestion.envelope import payload_to_bytes
    raw = payload_to_bytes(envelope["payload"])
    return raw.decode("utf-8", errors="replace")
