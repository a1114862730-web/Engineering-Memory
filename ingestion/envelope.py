"""Ingestion Envelope：受控摄取请求载体（GOAL-EMH-3 §4/§5）。

envelope 至少包含：
  ingestion_id / ingestion_schema_version / received_at / source_type /
  source_ref / source_revision / source_content_hash / requested_room_id /
  producer / adapter_id / adapter_version / payload（exact source bytes）
可选：sensitivity_hint / claim_domain_hint（hint 不等于 canonical ruling）。

权威边界：
- source_content_hash = SHA-256(exact source bytes)，必须与 payload 中的原始字节
  机械一致（构造时计算、校验时重算），杜绝 envelope 伪造。
- payload 自包含 exact bytes（base64），replay / 审计不需要原始文件仍可核验。
- adapter_id 必须已注册（ADAPTER_IDS）；未知 adapter -> REJECT（E4）。
"""
import base64
import hashlib
from datetime import datetime, timezone

from runtime.envelope import PRODUCERS as JOURNAL_PRODUCERS
from runtime.ids import SHA256_RE

from .ids import ING_ID_RE, new_ingestion_id

INGESTION_SCHEMA_VERSION = "0.1"

# 已注册 adapter（E4：unsupported adapter reject；GOAL-EMH-4 §19 扩展为
# 四类）。adapter 注册表是 ingestion 层自己的受控名单，与 journal producer
# 枚举（INGESTOR/AGENT/...）语义分离。
ADAPTER_IDS = (
    "local-file-adapter-v1",
    "git-file-adapter-v1",
    "runtime-receipt-adapter-v1",
    "agent-report-adapter-v1",
)

# source_type 与 frozen schema provenance.sourceType 枚举对齐
SOURCE_TYPES = (
    "GIT_COMMIT", "GIT_FILE", "TEST_RESULT", "RUNTIME_RECEIPT", "POWERSHELL_FACT",
    "USER_RULING", "AGENT_REPORT", "CHAT_RECORD", "DOCUMENT", "EXTERNAL_SOURCE",
    "SYNTHETIC_FIXTURE",
)

REQUIRED_ENVELOPE_FIELDS = (
    "ingestion_id", "ingestion_schema_version", "received_at", "source_type",
    "source_ref", "source_revision", "source_content_hash", "requested_room_id",
    "producer", "adapter_id", "adapter_version", "payload",
)
OPTIONAL_ENVELOPE_FIELDS = ("sensitivity_hint", "claim_domain_hint")

PAYLOAD_REQUIRED_FIELDS = ("source_filename", "source_bytes_b64", "source_byte_count")
PAYLOAD_OPTIONAL_FIELDS = ("source_encoding",)


class EnvelopeError(ValueError):
    """envelope 非法（写入前 REJECT；E3 malformed envelope reject）。"""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _check_iso_timestamp(value, field):
    if not isinstance(value, str):
        raise EnvelopeError("%s 必须为 ISO-8601 字符串" % field)
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise EnvelopeError("%s 不是合法 ISO-8601 时间戳: %r" % (field, value))


def payload_from_bytes(source_bytes, source_filename):
    """exact source bytes -> payload（自包含 b64；保持字节级 identity）。"""
    return {
        "source_filename": source_filename,
        "source_bytes_b64": base64.b64encode(source_bytes).decode("ascii"),
        "source_byte_count": len(source_bytes),
        "source_encoding": "utf-8",
    }


def payload_to_bytes(payload):
    """payload -> exact source bytes（解码并校验字节数）。"""
    for field in PAYLOAD_REQUIRED_FIELDS:
        if field not in payload:
            raise EnvelopeError("payload 缺字段: %s" % field)
    try:
        raw = base64.b64decode(payload["source_bytes_b64"], validate=True)
    except (ValueError, TypeError) as exc:
        raise EnvelopeError("payload.source_bytes_b64 不是合法 base64") from exc
    if not isinstance(payload["source_byte_count"], int) or isinstance(payload["source_byte_count"], bool):
        raise EnvelopeError("payload.source_byte_count 必须为整数")
    if payload["source_byte_count"] != len(raw):
        raise EnvelopeError(
            "payload.source_byte_count %d 与解码字节数 %d 不一致"
            % (payload["source_byte_count"], len(raw)))
    return raw


def source_bytes_sha256(source_bytes):
    """source_content_hash = SHA-256(exact source bytes)（§3 immutable identity）。"""
    return hashlib.sha256(source_bytes).hexdigest()


def build_envelope(source_bytes, source_ref, source_type, requested_room_id,
                   producer, adapter_id, adapter_version, source_filename,
                   source_revision=None, received_at=None, sensitivity_hint=None,
                   claim_domain_hint=None, ingestion_id=None):
    """构造 ingestion envelope（固定键序；source_content_hash 由 exact bytes 计算）。

    received_at 缺省取当前 UTC；ingestion_id 缺省新生成（ING-ULID）。
    """
    if not isinstance(source_bytes, (bytes, bytearray)):
        raise EnvelopeError("source_bytes 必须为 bytes")
    payload = payload_from_bytes(bytes(source_bytes), source_filename)
    env = {
        "ingestion_id": ingestion_id or new_ingestion_id(),
        "ingestion_schema_version": INGESTION_SCHEMA_VERSION,
        "received_at": received_at or now_iso(),
        "source_type": source_type,
        "source_ref": source_ref,
        "source_revision": source_revision,
        "source_content_hash": source_bytes_sha256(bytes(source_bytes)),
        "requested_room_id": requested_room_id,
        "producer": producer,
        "adapter_id": adapter_id,
        "adapter_version": adapter_version,
        "payload": payload,
    }
    if sensitivity_hint is not None:
        env["sensitivity_hint"] = sensitivity_hint
    if claim_domain_hint is not None:
        env["claim_domain_hint"] = claim_domain_hint
    validate_envelope(env)
    return env


def validate_envelope(env):
    """完整 envelope 校验（E1-E4）：字段 / 格式 / adapter 支持 / hash 自洽。

    校验不修改 envelope；失败抛 EnvelopeError。
    """
    if not isinstance(env, dict):
        raise EnvelopeError("envelope 必须为对象")
    for field in REQUIRED_ENVELOPE_FIELDS:
        if field not in env:
            raise EnvelopeError("envelope 缺 required 字段: %s" % field)
    extra = set(env) - set(REQUIRED_ENVELOPE_FIELDS) - set(OPTIONAL_ENVELOPE_FIELDS)
    if extra:
        raise EnvelopeError("envelope 含未知字段: %s" % sorted(extra))
    if not isinstance(env["ingestion_id"], str) or not ING_ID_RE.match(env["ingestion_id"]):
        raise EnvelopeError("ingestion_id 格式非法: %r" % (env["ingestion_id"],))
    if env["ingestion_schema_version"] != INGESTION_SCHEMA_VERSION:
        raise EnvelopeError(
            "不支持的 ingestion_schema_version: %r" % (env["ingestion_schema_version"],))
    _check_iso_timestamp(env["received_at"], "received_at")
    if env["source_type"] not in SOURCE_TYPES:
        raise EnvelopeError("未知 source_type: %r（不在 frozen provenance 枚举中）"
                            % (env["source_type"],))
    if not (isinstance(env["source_ref"], str) and env["source_ref"]):
        raise EnvelopeError("source_ref 必须为非空字符串")
    if env["source_revision"] is not None and not (
            isinstance(env["source_revision"], str) and env["source_revision"]):
        raise EnvelopeError("source_revision 必须为字符串或 null")
    if not isinstance(env["source_content_hash"], str) or not SHA256_RE.match(
            env["source_content_hash"]):
        raise EnvelopeError("source_content_hash 必须为 64 位小写 hex")
    if not (isinstance(env["requested_room_id"], str) and env["requested_room_id"]):
        raise EnvelopeError("requested_room_id 必须为非空字符串")
    if env["producer"] not in JOURNAL_PRODUCERS:
        raise EnvelopeError("未知 producer: %r（须为 journal producer 枚举之一）" % (env["producer"],))
    if env["adapter_id"] not in ADAPTER_IDS:
        raise EnvelopeError("unsupported adapter_id: %r（未注册）" % (env["adapter_id"],))
    if not (isinstance(env["adapter_version"], str) and env["adapter_version"]):
        raise EnvelopeError("adapter_version 必须为非空字符串")
    if not isinstance(env["payload"], dict):
        raise EnvelopeError("payload 必须为对象")
    # payload 结构 + hash 自洽（E1：exact source hash）
    source_bytes = payload_to_bytes(env["payload"])
    if env["source_content_hash"] != source_bytes_sha256(source_bytes):
        raise EnvelopeError(
            "source_content_hash 与 payload 原始字节不一致（envelope 伪造）")
    for field in ("sensitivity_hint", "claim_domain_hint"):
        if field in env and not (isinstance(env[field], str) and env[field]):
            raise EnvelopeError("%s 必须为非空字符串" % field)
    return env


def envelope_bytes(env):
    """envelope 的字节级序列化（canonical JSON，用于持久化/审计）。"""
    from runtime.jcs import canonical_json
    return (canonical_json(env) + "\n").encode("utf-8")
