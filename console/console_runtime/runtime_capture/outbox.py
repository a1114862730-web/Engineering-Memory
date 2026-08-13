"""Durable Runtime Capture Outbox（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §10-§19）。

定位：local-first durable capture。Sensor 不能假设 EMH intake 永远在线：
任务完成时 EMH MCP/API 可能临时不可达，但 TASK_COMPLETED / GIT_CLOSEOUT
等重要 Runtime Event 不得丢失。因此先本地 durable capture，后 submit。

职责仅限：
  durability（先持久化，后 submit；temp -> fsync -> atomic replace）
  delivery retry（flush_pending）
逻辑重复抑制继续由既有 Collector SemanticDedup（claim/confirm/release）
负责——本包不发明第二套 dedup truth。文件身份 = stable_event_key
（与 dedup 同一来源），同 stable key retry 不得新建第二份逻辑 pending。

状态机（§18）：
  REJECT                 非法事件（validate 失败 / secret 形态），不得入 pending
  PENDING                capture 成功但 submit 不可用 / 暂败（可重试，不丢失）
  ACKNOWLEDGED           submit 被受理（Candidate 已创建）
  ACKNOWLEDGED_DUPLICATE submit 幂等重复（collector 判定 duplicate，视为
                         delivery 成功）
  FILTERED               collector 确定性业务过滤（noise / HUMAN_RULING 等）
  QUARANTINED            永久契约失败（带 reason / source_ref / stable_event_key）

运行时数据只进 console/run/runtime-event-outbox/（Root Git ignore）；
禁止 Redis / Kafka / RabbitMQ / daemon / cloud queue / 新数据库服务。
"""
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# 引导（与 runtime_events/emitter.py 同风格）：console/（console_runtime 包）
# 与工作区根（runtime/ingestion 包）加入 sys.path，使模块可从任意 cwd 使用。
_CONSOLE_ROOT = str(Path(__file__).resolve().parents[2])
if _CONSOLE_ROOT not in sys.path:
    sys.path.insert(0, _CONSOLE_ROOT)
_WORKSPACE = str(Path(__file__).resolve().parents[3])
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from runtime.jcs import canonical_json  # noqa: E402

from console_runtime.runtime_events.contract import (  # noqa: E402
    normalize_persistent_validation_diagnostic)

from console_runtime.paths import run_dir  # noqa: E402

OUTBOX_DIRNAME = "runtime-event-outbox"
PENDING_DIRNAME = "pending"
RECEIPTS_DIRNAME = "receipts"
QUARANTINE_DIRNAME = "quarantine"
STATUS_FILENAME = "outbox-status.json"

PENDING_SCHEMA_VERSION = 1
RECEIPT_SCHEMA_VERSION = 1
QUARANTINE_SCHEMA_VERSION = 1
STATUS_SCHEMA_VERSION = 1

# Outbox 状态机（§18）
STATUS_REJECT = "REJECT"
STATUS_PENDING = "PENDING"
STATUS_ACKNOWLEDGED = "ACKNOWLEDGED"
STATUS_ACKNOWLEDGED_DUPLICATE = "ACKNOWLEDGED_DUPLICATE"
STATUS_FILTERED = "FILTERED"
STATUS_QUARANTINED = "QUARANTINED"

# Final Closure §2（P0）：quarantine != raw payload archive。损坏/非法
# pending 只读取 bounded bytes 计算 SHA-256（原始内容永不落盘），超过
# bound 的文件记录 truncated=true（哈希为 bounded 前缀哈希）。
QUARANTINE_READ_BOUND_BYTES = 256 * 1024

_STABLE_EVENT_KEY_RE = re.compile(r"^[0-9a-f]{64}$")


class OutboxError(ValueError):
    """Outbox 层错误（路径/写入失败等；fail closed）。"""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def outbox_root(run_dir_path=None):
    """Outbox 运行根（可 env/参数覆盖，测试隔离用）。"""
    base = Path(run_dir_path) if run_dir_path is not None else run_dir()
    return base / OUTBOX_DIRNAME


class DurableOutbox:
    """文件系统 durable outbox：pending / receipts / quarantine。

    - 单事件文件：pending/<stable_event_key>.json（文件名唯一 -> 同 stable key
      重试不产生第二份逻辑 pending；内容差异由 Collector dedup 兜底）；
    - 原子写：同目录 mkstemp -> fsync -> os.replace（§51，禁止直接覆盖
      最终 pending 文件）；
    - flush 幂等：submit 幂等（collector dedup）+ 删除幂等，无 daemon 依赖；
    - status 只统计文件数与最近一次 submit 结果，不读取全部 payload（§48）。
    """

    def __init__(self, root=None):
        self.root = Path(root) if root is not None else outbox_root()
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # 目录
    # ------------------------------------------------------------------
    @property
    def pending_dir(self):
        return self.root / PENDING_DIRNAME

    @property
    def receipts_dir(self):
        return self.root / RECEIPTS_DIRNAME

    @property
    def quarantine_dir(self):
        return self.root / QUARANTINE_DIRNAME

    def _ensure(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    # ------------------------------------------------------------------
    # 原子写（§51：temp -> fsync -> atomic replace）
    # ------------------------------------------------------------------
    def _atomic_write_json(self, directory, filename, payload):
        directory = self._ensure(directory)
        # Windows MAX_PATH compatibility: the durable target keeps the full
        # stable-event-key filename, but repeating that name in mkstemp's
        # prefix can push an otherwise valid target path over 260 chars.
        # A deterministic short token is sufficient for the same-directory
        # temporary file; mkstemp still supplies collision-safe randomness.
        temp_token = hashlib.sha256(
            filename.encode("utf-8")).hexdigest()[:12]
        fd, tmp_path = tempfile.mkstemp(
            prefix=".tmp-%s-" % temp_token, suffix=".partial", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(canonical_json(payload))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, directory / filename)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _read_json(self, path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return None

    # ------------------------------------------------------------------
    # pending 生命周期
    # ------------------------------------------------------------------
    def persist_pending(self, event, key):
        """原子持久化一条 pending 事件（capture 第 3/4 步；fsync 后返回）。"""
        entry = {
            "schema_version": PENDING_SCHEMA_VERSION,
            "stable_event_key": key,
            "event": event,
            "captured_at": now_iso(),
        }
        self._atomic_write_json(self.pending_dir, key + ".json", entry)
        return key

    def has_pending(self, key):
        return (self.pending_dir / (key + ".json")).is_file()

    def load_pending_entry(self, key):
        """读取单条 pending（返回 {key, event, captured_at} 或 None）。"""
        data = self._read_json(self.pending_dir / (key + ".json"))
        if data is None or not isinstance(data.get("event"), dict):
            return None
        return {"key": key, "event": data["event"],
                "captured_at": data.get("captured_at")}

    def load_pending_detailed(self):
        """遍历 pending：返回 (entries, broken)。

        broken 逐条报告损坏/非法文件（红队 §10 整改）：
          UNPARSEABLE_PENDING        JSON 解析失败
          UNREADABLE_PENDING         OS 读取错误
          INVALID_PENDING_CONTRACT   非 {event: dict} 结构
          INVALID_PENDING_KEY        stable_event_key 缺失/非字符串
        损坏文件不得计入可处理队列（§11：status 必须诚实）。
        """
        entries, broken = [], []
        directory = self.pending_dir
        if not directory.is_dir():
            return entries, broken
        for path in sorted(directory.glob("*.json")):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (ValueError, UnicodeError, RecursionError):
                broken.append({"path": str(path),
                               "reason": "UNPARSEABLE_PENDING",
                               "stable_event_key_if_known": path.stem})
                continue
            except OSError as exc:
                broken.append({"path": str(path),
                               "reason": "UNREADABLE_PENDING",
                               "stable_event_key_if_known": path.stem})
                continue
            if not isinstance(data, dict) or not isinstance(data.get("event"),
                                                            dict):
                broken.append({"path": str(path),
                               "reason": "INVALID_PENDING_CONTRACT",
                               "stable_event_key_if_known": path.stem})
                continue
            key = data.get("stable_event_key")
            if not (isinstance(key, str) and key):
                broken.append({"path": str(path),
                               "reason": "INVALID_PENDING_KEY",
                               "stable_event_key_if_known": path.stem})
                continue
            entries.append({"key": key, "event": data["event"],
                            "captured_at": data.get("captured_at"),
                            "path": str(path)})
        return entries, broken

    def load_pending(self):
        """遍历 pending（确定性排序；跳过 .tmp 部分写入残留与损坏文件）。

        损坏文件不在此报告——flush 使用 load_pending_detailed() 获取 broken
        列表并 quarantine（§10）；本方法保持只返回可处理条目。
        """
        entries, _broken = self.load_pending_detailed()
        return entries

    def drop_pending(self, key):
        """remove pending（幂等；文件不存在视为已移除）。"""
        path = self.pending_dir / (key + ".json")
        try:
            os.unlink(path)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return False

    # ------------------------------------------------------------------
    # receipt / quarantine（§18：ACKNOWLEDGED / ACKNOWLEDGED_DUPLICATE /
    # FILTERED / QUARANTINED 均持久化）
    # ------------------------------------------------------------------
    def write_receipt(self, key, event, status, collector_receipt):
        """delivery 成功（含 duplicate / 确定性过滤）后持久化 receipt。"""
        payload = {
            "schema_version": RECEIPT_SCHEMA_VERSION,
            "stable_event_key": key,
            "status": status,
            "event_type": event.get("event_type"),
            "source_type": event.get("source_type"),
            "source_ref": event.get("source_ref"),
            "occurred_at": event.get("occurred_at"),
            "submitted_at": now_iso(),
            "reason_code": _collector_reason_code(collector_receipt),
            "candidate_id": collector_receipt.get("candidate_id"),
            "collector_receipt": {
                "accepted": bool(collector_receipt.get("accepted")),
                "duplicate": bool(collector_receipt.get("duplicate")),
                "candidate_id": collector_receipt.get("candidate_id"),
                "mapped_candidate_type": collector_receipt.get(
                    "mapped_candidate_type"),
                "event_key": collector_receipt.get("event_key"),
                "reason_code": _collector_reason_code(collector_receipt),
            },
        }
        self._atomic_write_json(self.receipts_dir, key + ".json", payload)
        return payload

    def write_quarantine(self, key, event, diagnostic, source_ref=None):
        """永久契约失败 -> sanitized quarantine record（Final Closure §2，P0）。

        Quarantine != raw payload archive：只保存来源元数据（source_filename /
        source_sha256 / source_size / stable_event_key / reason /
        quarantined_at / 白名单 safe_context），**绝不复制原始 event / raw
        JSON / credential 形态值**。validation exception 原文也不得进入；
        raw pending 只存在于 pending/ 目录；
        quarantine 是诊断索引，不是第二个 secret 存放目录。
        """
        serialized = canonical_json(event).encode("utf-8")
        safe_key = _safe_stable_event_key(key)
        safe_diagnostic = normalize_persistent_validation_diagnostic(
            diagnostic)
        payload = {
            "schema_version": QUARANTINE_SCHEMA_VERSION,
            "kind": "CONTRACT_FAILURE",
            "stable_event_key_if_known": safe_key,
            "status": STATUS_QUARANTINED,
            **safe_diagnostic,
            "quarantined_at": now_iso(),
            "source_filename": "pending/%s.json" % safe_key,
            "source_sha256": hashlib.sha256(serialized).hexdigest(),
            "source_size": len(serialized),
            # validation 失败时整个 event 都是不可信输入；不持久化任何 value。
            "safe_context": None,
        }
        self._atomic_write_json(
            self.quarantine_dir, safe_key + ".json", payload)
        return payload

    def quarantine_pending_file(self, source_path, reason):
        """拒绝的 pending -> sanitized quarantine record（Final Closure §2，P0）。

        处理顺序（与 receipt-before-delete 同一原则）：
          read bounded bytes -> SHA-256 -> derive safe metadata
          -> write sanitized quarantine record（temp -> fsync -> atomic
          replace）-> 删除原始 pending

        **禁止** move raw pending -> quarantine：那只是换了 secret 的目录。
        适用于不可解析文件，也适用于已加载后被 semantic/contract gate 拒绝的
        文件。原始内容只存哈希与大小；超过 read bound 的文件记录 truncated=true
        （哈希为 bounded 前缀哈希，来源可复现但内容永不落盘）。
        """
        source = Path(source_path)
        try:
            size = source.stat().st_size
            with open(source, "rb") as f:
                bounded = f.read(QUARANTINE_READ_BOUND_BYTES)
        except OSError as exc:
            raise OutboxError("quarantine 读取失败: %s: %r" % (source, exc))
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        safe_key = _safe_stable_event_key(source.stem)
        # Windows 长路径：atomic writer 会把目标文件名再放进 temp prefix，
        # 这里使用固定短 token；完整 canonical key（若可信）仍只留 payload。
        file_token = hashlib.sha256(
            source.name.encode("utf-8")).hexdigest()[:16]
        dest_meta = self.quarantine_dir / ("unreadable-%s-%s.json"
                                           % (file_token, stamp))
        payload = {
            "schema_version": QUARANTINE_SCHEMA_VERSION,
            "kind": "UNREADABLE_PENDING",
            "stable_event_key_if_known": safe_key,
            "reason_code": _unreadable_reason_code(reason),
            "quarantined_at": now_iso(),
            "source_filename": "pending/%s.json" % safe_key,
            "source_sha256": hashlib.sha256(bounded).hexdigest(),
            "source_size": size,
            "bytes_hashed": len(bounded),
            "truncated": size > len(bounded),
            "safe_context": None,
        }
        # 1) sanitized record 先 durable（temp -> fsync -> atomic replace）
        self._atomic_write_json(self.quarantine_dir, dest_meta.name, payload)
        # 2) 删除原始 pending（记录已 durable；删除失败 -> 原始保留待下次
        #    重试——宁可重试，不可丢证据）
        try:
            os.unlink(source)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise OutboxError(
                "quarantine 原始 pending 删除失败: %s: %r" % (source, exc))
        return payload

    def quarantine_unreadable(self, source_path, reason):
        """向后兼容入口：不可读/不可解析 pending 的 sanitized 隔离。"""
        return self.quarantine_pending_file(source_path, reason)

    # ------------------------------------------------------------------
    # 最近 submit 审计（§48：last submit / last error，不读全部 payload）
    # ------------------------------------------------------------------
    def record_submit(self, ok, error=None):
        status = self._read_json(self.root / STATUS_FILENAME) or {}
        status["schema_version"] = STATUS_SCHEMA_VERSION
        status["last_submit_at"] = now_iso()
        status["last_submit_ok"] = bool(ok)
        if ok:
            status["last_error"] = None
            status["last_error_at"] = None
        else:
            status["last_error"] = error
            status["last_error_at"] = now_iso()
        self._atomic_write_json(self.root, STATUS_FILENAME, status)
        return status

    def _count(self, directory):
        if not directory.is_dir():
            return 0
        return len([p for p in directory.glob("*.json")])

    def status(self):
        """通用只读状态（§48）：计数 + 最近 submit / error，不读事件 payload。"""
        status = self._read_json(self.root / STATUS_FILENAME) or {}
        return {
            "outbox_root": str(self.root),
            "pending_count": self._count(self.pending_dir),
            "receipt_count": self._count(self.receipts_dir),
            "quarantine_count": self._count(self.quarantine_dir),
            "last_submit_at": status.get("last_submit_at"),
            "last_submit_ok": status.get("last_submit_ok"),
            "last_error": status.get("last_error"),
            "last_error_at": status.get("last_error_at"),
        }


def _safe_stable_event_key(value):
    """只暴露 canonical SHA-256 key；任意文件名/header 攻击值改为 opaque。"""
    text = value if isinstance(value, str) else ""
    if _STABLE_EVENT_KEY_RE.fullmatch(text):
        return text
    return "opaque-" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _unreadable_reason_code(reason):
    allowed = {
        "UNPARSEABLE_PENDING", "UNREADABLE_PENDING",
        "INVALID_PENDING_CONTRACT", "INVALID_PENDING_KEY",
        "SECRET_BLOCKED", "INVALID_SEMANTIC_INPUT",
        "INVALID_EVENT_CONTRACT", "INVALID_EVENT_TYPE",
        "INVALID_SOURCE_TYPE", "INVALID_OCCURRED_AT", "INVALID_FIELD_TYPE",
        "INVALID_CONTRACT_VERSION", "MISSING_REQUIRED_FIELD", "UNKNOWN_FIELD",
    }
    return reason if reason in allowed else "UNREADABLE_PENDING"


def _collector_reason_code(receipt):
    """Collector receipt durable projection：只允许固定机器码。"""
    reason = receipt.get("reason") if isinstance(receipt, dict) else None
    prefix = reason.split(":", 1)[0] if isinstance(reason, str) else ""
    allowed = {
        "CANDIDATE_CREATED", "DUPLICATE_RUNTIME_EVENT", "DRY_RUN",
        "NOISE_FILTERED", "HUMAN_RULING", "INTAKE_DISABLED",
        "REAL_WRITE_REJECTED", "VALIDATION_FAILED", "INTAKE_FAILED",
    }
    return prefix if prefix in allowed else "COLLECTOR_RESULT"
