"""Adapter 统一契约 AdapterResult（GOAL-EMH-4 §4/§5/§15/§16）。

所有 Bounded Source Adapter 必须输出统一 AdapterResult 结构：

  adapter_id / adapter_version        注册 adapter 身份（registry 白名单成员）
  source_type / source_ref / source_revision
  exact_source_bytes / source_content_hash
  source_metadata                     结构化来源元数据（adapter 特有）
  requested_room_id
  authority_hint / claim_domain_hint / sensitivity_hint
                                      全部 *_hint：只是 hint，不是 canonical
                                      ruling；Canonical authority 仍由后续
                                      review/admission 决定。

Exact Bytes Rule（§5）：
  source_content_hash = SHA-256(exact bytes returned by adapter)
  ——禁止 read text -> normalize newline -> encode 后 hash。

Source Size Boundary（§15）：
  max_source_bytes 显式；oversize -> AdapterError(OVERSIZE_SOURCE)，
  不产生 envelope、零 durable payload。

Encoding Policy（§16）：
  adapter 是 byte-oriented；textual interpretation 由 Normalizer 显式验证
  UTF-8（本模块提供 check_supported_encoding 供 Normalizer 调用）。

AdapterError：adapter 拒绝（code + message + 可选 sanitized metadata），
不产生 envelope——被拒绝的 source 不得以任何形式进入 Ingestion。
"""
import hashlib
from dataclasses import dataclass, field

from ..envelope import build_envelope

# 第一版统一 source size 上限（§15：limit explicit；施工时约定并记录）。
# 1 MiB：覆盖工程文档/报告/receipt 文本证据，拒绝 large binaries / huge logs。
DEFAULT_MAX_SOURCE_BYTES = 1024 * 1024

# 错误 code（attempt audit 与 rejection receipt 机械可核对）
ERR_OVERSIZE_SOURCE = "OVERSIZE_SOURCE"
ERR_UNSUPPORTED_SOURCE_ENCODING = "UNSUPPORTED_SOURCE_ENCODING"
ERR_UNSUPPORTED_ADAPTER = "UNSUPPORTED_ADAPTER"
ERR_SOURCE_NOT_FOUND = "SOURCE_NOT_FOUND"
ERR_INVALID_SOURCE_REF = "INVALID_SOURCE_REF"
ERR_UNSUPPORTED_OBJECT_TYPE = "UNSUPPORTED_OBJECT_TYPE"
ERR_CREDENTIAL_METADATA = "CREDENTIAL_METADATA"
ERR_REPOSITORY_MISMATCH = "REPOSITORY_MISMATCH"
ERR_HISTORY_RANGE_EXCEEDED = "HISTORY_RANGE_EXCEEDED"


class AdapterError(ValueError):
    """adapter 拒绝（写入前 REJECT；零 durable payload）。

    code: ERR_* 机械可核对；message: 人类可读原因；
    metadata: 可选 sanitized 元数据（严禁包含 secret/credential）。
    """

    def __init__(self, code, message, metadata=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.metadata = dict(metadata) if metadata else {}


@dataclass
class AdapterResult:
    """统一 Adapter 产出（§4 至少字段全集）。"""

    adapter_id: str
    adapter_version: str
    source_type: str
    source_ref: str
    source_revision: str
    exact_source_bytes: bytes
    source_content_hash: str
    source_metadata: dict = field(default_factory=dict)
    requested_room_id: str = None
    authority_hint: str = None
    claim_domain_hint: str = None
    sensitivity_hint: str = None
    source_filename: str = None

    def __post_init__(self):
        if not isinstance(self.exact_source_bytes, (bytes, bytearray)):
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "exact_source_bytes 必须为 bytes")
        raw = bytes(self.exact_source_bytes)
        # §5 Exact Bytes Rule：hash 永远来自 adapter 返回的 exact bytes
        expected = hashlib.sha256(raw).hexdigest()
        if self.source_content_hash != expected:
            raise AdapterError(
                ERR_INVALID_SOURCE_REF,
                "source_content_hash 与 exact_source_bytes 不一致（Exact Bytes "
                "Rule 违反）：%s != %s" % (self.source_content_hash, expected))

    # ---- size / encoding 守卫（§15/§16） ----
    def check_size(self, max_source_bytes=DEFAULT_MAX_SOURCE_BYTES):
        """oversize -> AdapterError(OVERSIZE_SOURCE)（零 durable payload）。"""
        if len(self.exact_source_bytes) > max_source_bytes:
            raise AdapterError(
                ERR_OVERSIZE_SOURCE,
                "source 超过 max_source_bytes=%d（实际 %d bytes）；不得静默 "
                "truncate" % (max_source_bytes, len(self.exact_source_bytes)),
                {"source_size": len(self.exact_source_bytes),
                 "max_source_bytes": max_source_bytes})
        return self

    # ---- Normalizer 侧 textual interpretation 支持（§16） ----
    def check_supported_encoding(self):
        """显式验证 supported text encoding（第一版：UTF-8 strict）。

        unsupported binary -> AdapterError(UNSUPPORTED_SOURCE_ENCODING)。
        禁止 decode(errors='ignore'/'replace') 后假装原文完整。
        """
        try:
            self.exact_source_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AdapterError(
                ERR_UNSUPPORTED_SOURCE_ENCODING,
                "source 不是受支持文本编码（UTF-8 strict 验证失败）: %s" % exc)
        return self

    # ---- envelope 转换（§4 汇入冻结主干） ----
    def to_envelope(self, producer="INGESTOR"):
        """AdapterResult -> Ingestion Envelope（exact bytes 自包含于 payload）。

        payload 固定 source_encoding="utf-8"（与 LocalFileAdapter 现有行为一致，
        只声明 Adapter 侧默认；Normalizer textual interpretation 另行 strict
        验证——§16）。
        """
        if not self.requested_room_id:
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "requested_room_id 必须显式提供")
        env = build_envelope(
            source_bytes=self.exact_source_bytes,
            source_ref=self.source_ref,
            source_type=self.source_type,
            requested_room_id=self.requested_room_id,
            producer=producer,
            adapter_id=self.adapter_id,
            adapter_version=self.adapter_version,
            source_filename=self.source_filename or "source.bin",
            source_revision=self.source_revision,
            sensitivity_hint=self.sensitivity_hint,
            claim_domain_hint=self.claim_domain_hint,
        )
        # build_envelope 已机械计算 hash 并校验；AdapterResult.hash 必须一致
        if env["source_content_hash"] != self.source_content_hash:
            raise AdapterError(
                ERR_INVALID_SOURCE_REF,
                "envelope hash 与 AdapterResult hash 不一致（adapter 篡改）")
        return env
