"""System Health 组装（GOAL-EMH-9 §37；健康结果来自 runtime，UI 不自行猜）。

健康事实源：
- canonical: engine（read-only）+ checkpoint store；
- sqlite projection / fts5: runtime health() 判定；
- readmodel: 目录 + manifest/catalog 存在性（Builder 输出产物）；
- candidates: 操作层队列统计；rejected attempts / latest failure 来自
  ingestion receipts（non-sensitive 摘要）。
"""
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from ingestion.pipeline import REJECTION_STATUSES, STATUS_AUDIT_PERSISTENCE_FAILED
from ingestion.receipt import load_receipt

_DEFAULT_LOAD_RECEIPT = load_receipt
_INGESTION_AUDIT_CACHE = {}
_INGESTION_AUDIT_CACHE_LOCK = threading.RLock()
_INGESTION_AUDIT_CACHE_MAX = 8192
from ingestion.registry import (
    STATUS_COMMITTED_UNCHECKPOINTED,
    STATUS_DUPLICATE_SOURCE,
    STATUS_EFFECT_UNKNOWN,
    STATUS_DOWNSTREAM_PROJECTION_FAILED,
    STATUS_IDEMPOTENT_REPLAY,
    STATUS_PARTIALLY_COMMITTED,
)

from .candidate_store import CandidateStore
from .canonical import CanonicalSession
from .paths import canonical_root, readmodel_dir, run_dir
from runtime.fts5_discovery import FtsDiscoveryError
from runtime.sqlite_projection import ProjectionError


_PENDING_CANDIDATE_STATUSES = frozenset({
    "DETECTED", "PREPARED", "READY_FOR_REVIEW",
})
_NON_FAILURE_REJECTIONS = frozenset({
    STATUS_IDEMPOTENT_REPLAY, STATUS_DUPLICATE_SOURCE,
})
FAILURE_STATUSES = frozenset(
    (REJECTION_STATUSES - _NON_FAILURE_REJECTIONS) | {
        STATUS_PARTIALLY_COMMITTED,
        STATUS_EFFECT_UNKNOWN,
        STATUS_COMMITTED_UNCHECKPOINTED,
        STATUS_DOWNSTREAM_PROJECTION_FAILED,
        STATUS_AUDIT_PERSISTENCE_FAILED,
    })
STALE_CANDIDATE_AGE_SECONDS = 7 * 24 * 60 * 60
_HEALTH_READ_ERRORS = (
    sqlite3.DatabaseError,
    ProjectionError,
    FtsDiscoveryError,
)


def _read_error(exc):
    return {"health": "ERROR", "error": repr(exc)}


def _unavailable_canonical(partial, exc):
    """Preserve safe scalar facts while making an interrupted read explicit."""
    return {
        "revision": partial.get("revision"),
        "sequence": partial.get("sequence", -1),
        "state_digest": partial.get("state_digest"),
        "rooms": None,
        "entities": {},
        "health": "ERROR",
        "error": repr(exc),
    }


def build_health(canonical_root_dir=None, run_dir_path=None,
                 readmodel_dir_path=None, store=None, project_id=None,
                 allowed_room_ids=None, now=None):
    """System Health 报告（全 read-only；可选 project/room 操作层过滤）。"""
    data_dir = str(Path(canonical_root_dir or canonical_root()).resolve())
    run_path = Path(run_dir_path or run_dir())
    rm_dir = Path(readmodel_dir_path or readmodel_dir())
    store = (store if store is not None
             else CandidateStore(run_path / "candidates.jsonl", read_only=True))
    report = build_projection_health(data_dir, rm_dir)
    if hasattr(store, "projection_candidates"):
        candidates = store.projection_candidates(project_id)
    else:
        candidates = store.all()
        if project_id is not None:
            candidates = [candidate for candidate in candidates
                          if candidate.get("project_id") == project_id]
    report["candidates"] = candidate_summary(candidates)
    report["candidate_health"] = candidate_health(candidates, now=now)
    report["candidate_queue"] = {
        "needs_review": len([candidate for candidate in candidates
                             if candidate.get("status") == "READY_FOR_REVIEW"]),
        "latest": [{"candidate_id": c["candidate_id"],
                    "status": c["status"], "candidate_type": c["candidate_type"],
                    "claim": c["claim"][:120], "created_at": c["created_at"]}
                   for c in candidates[-8:][::-1]],
    }
    rejected, latest_failure = ingestion_audit(
        data_dir, allowed_room_ids=allowed_room_ids)
    report["rejected_attempts"] = rejected
    report["latest_failure"] = latest_failure
    return report


def build_projection_health(canonical_root_dir=None, readmodel_dir_path=None):
    """The same Canonical/SQLite/FTS/readmodel checks used by public Health."""
    data_dir = str(Path(canonical_root_dir or canonical_root()).resolve())
    rm_dir = Path(readmodel_dir_path or readmodel_dir())
    report = {"canonical_root": data_dir}
    canonical_report = {}
    try:
        with CanonicalSession(data_dir) as canon:
            canonical_report["revision"] = canon.canonical_revision()
            canonical_report["sequence"] = canon.sequence()
            canonical_report["state_digest"] = canon.state_digest()
            canonical_report["rooms"] = len(canon.rooms())
            canonical_report["entities"] = self_entity_count(canon)
            report["canonical"] = canonical_report
            try:
                report["sqlite"] = canon.projection.health(
                    journal_head=canon.engine.head)
            except Exception as exc:
                report["sqlite"] = _read_error(exc)
            try:
                report["fts"] = canon.fts.health()
            except Exception as exc:
                report["fts"] = _read_error(exc)
    except _HEALTH_READ_ERRORS as exc:
        # A generation transition can invalidate any later read on the shared
        # immutable connection.  Do not publish partial cross-generation facts
        # as current, and do not turn this known read race into a traceback.
        report["canonical"] = _unavailable_canonical(canonical_report, exc)
        report["sqlite"] = _read_error(exc)
        report["fts"] = _read_error(exc)
    report["read_model"] = readmodel_health(
        rm_dir,
        expected_canonical_revision=report["canonical"]["revision"])
    return report


def candidate_summary(candidates):
    """Candidate queue summary over an already project-scoped record set."""
    counts = {}
    for candidate in candidates:
        status = candidate.get("status")
        counts[status] = counts.get(status, 0) + 1
    return {
        "total": len(candidates),
        "by_status": counts,
        "needs_review": counts.get("READY_FOR_REVIEW", 0),
        "pending": sum(counts.get(status, 0)
                       for status in _PENDING_CANDIDATE_STATUSES),
    }


def candidate_health(candidates, now=None):
    """Read-only backlog age metrics over project-scoped candidates."""
    observed_at = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    pending = [candidate for candidate in candidates
               if candidate.get("status") in _PENDING_CANDIDATE_STATUSES]
    dated = []
    for candidate in pending:
        created_at = _as_utc(candidate.get("created_at"))
        if created_at is not None:
            age = max(0, int((observed_at - created_at).total_seconds()))
            dated.append((created_at, candidate.get("candidate_id") or "", age))
    dated.sort(key=lambda item: (item[0], item[1]))
    oldest = dated[0] if dated else None
    return {
        "total_pending": len(pending),
        "oldest_pending": None if oldest is None else oldest[1],
        "oldest_pending_age": None if oldest is None else oldest[2],
        "stale_candidates": sum(
            age >= STALE_CANDIDATE_AGE_SECONDS
            for _created_at, _candidate_id, age in dated),
    }


def _as_utc(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def self_entity_count(canon):
    counts = {}
    for row in canon.projection.entities():
        et = row["entity_type"]
        counts[et] = counts.get(et, 0) + 1
    return counts


def readmodel_health(rm_dir, expected_canonical_revision=None):
    """派生 Read Model 健康：结构完整且 revision 与 Canonical 一致才是 OK。

    RC-26/RC-25 修复：manifest 的 `build_status=READY` 是**自报**，不足以证明
    制品完备。这里追加内容级校验（存在性 / 非空 / SHA-256 / manifest 自绑定），
    任一不成立即降级为对应状态，绝不把空壳制品报成 OK。

    IR-C1-F03（Correction #2）：内容级校验只覆盖"清单自己列出的文件"，因此
    "删文件 + 缩小清单 + 重算 output_digest" 仍能自洽。补齐合同级结构证明
    （必需载体 / 指针可解析 / 前端锚点 / 实际文件已被声明）后，这类空壳降级为
    `INCOMPLETE_ARTIFACT`（artifact_status=STRUCTURE_MISMATCH）。

    另：`expected_canonical_revision=None` 表示**调用方没有权威 revision 可比**。
    此时制品内容可以自洽，但"它是否代表当前 canonical"无从判定，因此返回
    `UNVERIFIED_AUTHORITY` 而不是 OK——不得把"没检查"表达成"检查通过"。
    """
    if not rm_dir.exists():
        return {"status": "MISSING", "path": str(rm_dir)}
    manifest = rm_dir / "manifest.json"
    catalog = rm_dir / "catalog" / "catalog.json"
    if not manifest.exists() or not catalog.exists():
        return {"status": "PARTIAL", "path": str(rm_dir),
                "manifest": manifest.exists(), "catalog": catalog.exists()}
    try:
        manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
        catalog_data = json.loads(catalog.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "CORRUPT", "path": str(rm_dir)}
    if (not isinstance(manifest_data, dict)
            or manifest_data.get("build_status") != "READY"
            or not isinstance(manifest_data.get("canonical_revision"), str)):
        return {"status": "CORRUPT", "path": str(rm_dir)}
    rooms = catalog_data.get("rooms") if isinstance(catalog_data, dict) else None
    if not isinstance(rooms, list):
        return {"status": "CORRUPT", "path": str(rm_dir)}

    # 内容级 + 结构级完备性：空壳 / 缺文件 / 哈希不符 / 未自绑定 / 缺载体都不算就绪。
    from .readmodel_artifact import verify_readmodel_artifact, STATUS_OK
    artifact = verify_readmodel_artifact(rm_dir)
    if artifact["status"] != STATUS_OK:
        return {
            "status": "INCOMPLETE_ARTIFACT",
            "path": str(rm_dir),
            "artifact_status": artifact["status"],
            "missing_files": artifact["existence"]["missing"][:20],
            "empty_or_truncated": artifact["completeness"]["empty_or_truncated"][:20],
            "content_mismatches": artifact["content"]["mismatched"][:20],
            "manifest_binding": artifact["manifest_binding"],
            "structure_problems": artifact["structure"]["problems"][:5],
            "undeclared_files": artifact["inventory"]["undeclared"][:20],
            "declared_file_count": artifact["declared_file_count"],
            "observed_file_count": artifact["observed_file_count"],
            "canonical_revision": manifest_data["canonical_revision"],
        }

    projected_revision = manifest_data["canonical_revision"]
    result = {
        "status": "OK", "path": str(rm_dir),
        "room_count": len(rooms),
        "canonical_revision": projected_revision,
        # 自报 READY 已被内容级校验取代；保留数字供诊断
        "verified_files": artifact["content"]["verified_files"],
        "declared_file_count": artifact["declared_file_count"],
        "observed_file_count": artifact["observed_file_count"],
    }
    if expected_canonical_revision is None:
        # 内容与结构都通过了，但没有权威 revision 可对照：这不是"当前"的证明。
        result.update({
            "status": "UNVERIFIED_AUTHORITY",
            "reason": "NO_EXPECTED_CANONICAL_REVISION",
        })
    elif projected_revision != expected_canonical_revision:
        result.update({
            "status": "STALE",
            "expected_canonical_revision": expected_canonical_revision,
        })
    return result


def ingestion_audit(data_dir, allowed_room_ids=None):
    """ingestion receipts（non-sensitive 摘要）：rejection 计数 + 最新失败。

    receipts 位于 <data_dir>/ingestion/receipts/（canonical ingestion root）。
    rejection 计数沿用 REJECTION_STATUSES；latest_failure 只接受显式拒绝、
    partial/uncheckpointed/downstream/audit persistence 等真实失败状态。传入
    allowed_room_ids 时，未知或越界 room 的 receipt fail-closed 排除。
    """
    allowed_rooms = (None if allowed_room_ids is None
                     else frozenset(allowed_room_ids))
    counts = {}
    latest = None
    # Legacy sandbox root: data_dir/ingestion/receipts.
    # Live WriteLoop root: data_dir/ingestion/ingestion/receipts.
    # Aggregate both without migration/deletion; live entries win on duplicate id.
    rows = {}
    use_cache = (load_receipt is _DEFAULT_LOAD_RECEIPT)
    for root in (Path(data_dir), Path(data_dir) / "ingestion"):
        receipts_dir = root / "ingestion" / "receipts"
        if not receipts_dir.is_dir():
            continue
        for name in sorted(os.listdir(receipts_dir)):
            if not name.endswith(".json"):
                continue
            ingestion_id = name[:-5]
            if use_cache:
                full_path = os.path.join(str(receipts_dir), name)
                try:
                    st = os.stat(full_path)
                    stat_key = (full_path, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                except OSError:
                    continue
                with _INGESTION_AUDIT_CACHE_LOCK:
                    cached = _INGESTION_AUDIT_CACHE.get(stat_key)
                if cached is not None:
                    rows[ingestion_id] = cached
                    continue
                receipt = load_receipt(str(root), ingestion_id)
                if receipt is not None:
                    summary = (
                        receipt_room_id(receipt),
                        receipt.get("status"),
                        (receipt.get("audit") or {}).get("attempted_at"),
                        (receipt.get("errors") or [None])[0],
                    )
                    with _INGESTION_AUDIT_CACHE_LOCK:
                        if len(_INGESTION_AUDIT_CACHE) >= _INGESTION_AUDIT_CACHE_MAX:
                            _INGESTION_AUDIT_CACHE.pop(next(iter(_INGESTION_AUDIT_CACHE)))
                        _INGESTION_AUDIT_CACHE[stat_key] = summary
                    rows[ingestion_id] = summary
            else:
                receipt = load_receipt(str(root), ingestion_id)
                if receipt is not None:
                    rows[ingestion_id] = (
                        receipt_room_id(receipt),
                        receipt.get("status"),
                        (receipt.get("audit") or {}).get("attempted_at"),
                        (receipt.get("errors") or [None])[0],
                    )
    for ingestion_id in sorted(rows):
        room_id, status, attempt, first_error = rows[ingestion_id]
        if (allowed_rooms is not None
                and room_id not in allowed_rooms):
            continue
        if status in REJECTION_STATUSES:
            counts[status] = counts.get(status, 0) + 1
        if status in FAILURE_STATUSES:
            entry = {"ingestion_id": ingestion_id, "status": status,
                     "attempted_at": attempt,
                     "error": first_error}
            if latest is None or (attempt or "") > (latest.get("attempted_at") or ""):
                latest = entry
    return counts, latest


def receipt_room_id(receipt):
    """Resolve the attempted room without exposing any receipt payload."""
    admitted = (receipt.get("admission") or {}).get("room_id")
    if admitted:
        return admitted
    return (receipt.get("envelope") or {}).get("requested_room_id")
