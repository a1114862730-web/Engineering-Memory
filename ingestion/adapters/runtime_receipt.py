"""RuntimeReceiptAdapter v1：运行时 receipt 证据摄入（GOAL-EMH-4 §10/§11）。

用于：PowerShell factual receipt / test output / deployment-runtime receipt /
其他显式提供的 operational output。

第一版只消费**已经存在的 receipt bytes/file**——它是 Evidence Adapter，
不是 execution engine（§10 禁止自己执行 PowerShell / 启动测试 / 部署 /
运行 shell command）。

receipt_kind 必须映射到 Frozen Provenance Schema 已存在的合法 source_type
（§10：例如 TEST_RESULT / RUNTIME_RECEIPT / POWERSHELL_FACT——envelope 层
SOURCE_TYPES 即 frozen 枚举白名单）。禁止为 Adapter 方便新增 canonical enum；
业务标签放入 source_metadata。

Authority Boundary（§11）：
- 源内容中的 PASS / deployment success / service running 只是 source claim；
  Adapter 只证明 source bytes 声明了什么，不证明 Canonical operational state。
- source_timestamp 只是来源事件时间，不替换 ingestion captured_at
  （envelope.received_at 由 pipeline 记录，R4 验证）。
"""
from pathlib import Path

from ..envelope import SOURCE_TYPES
from .contract import (DEFAULT_MAX_SOURCE_BYTES, AdapterError, AdapterResult,
                       ERR_INVALID_SOURCE_REF, ERR_OVERSIZE_SOURCE,
                       ERR_SOURCE_NOT_FOUND, ERR_UNSUPPORTED_SOURCE_ENCODING)
from ..envelope import source_bytes_sha256

# 本 adapter 支持的 receipt_kind（全部是 frozen provenanceSourceType 枚举成员；
# 其余 canonical 枚举（USER_RULING 等）不属于"runtime receipt"形态，拒绝）
SUPPORTED_RECEIPT_KINDS = ("TEST_RESULT", "RUNTIME_RECEIPT", "POWERSHELL_FACT")

# 机械保证：receipt_kind 必须是 frozen 枚举成员（§10：不得新增 canonical enum）
_assert_all_frozen = [k for k in SUPPORTED_RECEIPT_KINDS if k not in SOURCE_TYPES]
if _assert_all_frozen:
    raise AssertionError("receipt_kind 超出 frozen source_type 枚举: %s"
                         % _assert_all_frozen)


class RuntimeReceiptAdapter:
    """注册 adapter：runtime-receipt-adapter-v1。"""

    adapter_id = "runtime-receipt-adapter-v1"
    adapter_version = "0.1.0"

    def read_source(self, source, *, receipt_kind, source_ref=None,
                    source_revision=None, requested_room_id=None,
                    source_filename=None, max_source_bytes=DEFAULT_MAX_SOURCE_BYTES,
                    authority_hint=None, claim_domain_hint=None,
                    sensitivity_hint=None):
        """已存在 receipt bytes/file -> AdapterResult（exact bytes）。

        source: bytes/bytearray 或已存在文件路径（仅读取，绝不执行任何命令）。
        receipt_kind: frozen source_type 枚举成员（TEST_RESULT /
        RUNTIME_RECEIPT / POWERSHELL_FACT）。
        """
        if receipt_kind not in SUPPORTED_RECEIPT_KINDS:
            raise AdapterError(
                ERR_INVALID_SOURCE_REF,
                "receipt_kind 必须映射到 frozen source_type 枚举（允许: %s），"
                "收到: %r——不得为 adapter 方便新增 canonical enum"
                % (", ".join(SUPPORTED_RECEIPT_KINDS), receipt_kind),
                {"receipt_kind": receipt_kind})
        if isinstance(source, (bytes, bytearray)):
            raw = bytes(source)
            auto_ref = source_ref or "runtime-receipt://bytes"
            auto_filename = source_filename or "runtime-receipt.bin"
            meta_source = "exact_bytes"
        elif isinstance(source, (str, Path)):
            p = Path(source)
            if not p.is_file():
                raise AdapterError(ERR_SOURCE_NOT_FOUND,
                                   "receipt 文件不存在: %s" % p)
            try:
                raw = p.read_bytes()
            except OSError as exc:
                raise AdapterError(ERR_SOURCE_NOT_FOUND,
                                   "receipt 读取失败: %s: %s" % (p, exc)) from exc
            auto_ref = source_ref or ("file://" + str(p.resolve())
                                      .replace("\\", "/"))
            auto_filename = source_filename or p.name
            meta_source = "file"
        else:
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "source 必须为 bytes 或已存在文件路径")
        if len(raw) > max_source_bytes:
            raise AdapterError(
                ERR_OVERSIZE_SOURCE,
                "receipt 超过 max_source_bytes=%d（实际 %d bytes）；不得静默 "
                "truncate" % (max_source_bytes, len(raw)),
                {"source_size": len(raw), "max_source_bytes": max_source_bytes})
        # §16：第一版只支持 UTF-8 文本 receipt；unsupported binary 显式拒绝
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AdapterError(
                ERR_UNSUPPORTED_SOURCE_ENCODING,
                "receipt 不是受支持文本编码（UTF-8 strict 验证失败）: %s" % exc)
        result = AdapterResult(
            adapter_id=self.adapter_id,
            adapter_version=self.adapter_version,
            source_type=receipt_kind,
            source_ref=auto_ref,
            source_revision=source_revision,
            exact_source_bytes=raw,
            source_content_hash=source_bytes_sha256(raw),
            source_metadata={"receipt_kind": receipt_kind,
                             "source_form": meta_source},
            requested_room_id=requested_room_id,
            authority_hint=authority_hint,
            claim_domain_hint=claim_domain_hint,
            sensitivity_hint=sensitivity_hint,
            source_filename=auto_filename,
        )
        return result

    def ingest(self, source, *, receipt_kind, requested_room_id, **kw):
        """receipt -> AdapterResult（统一契约入口）。"""
        return self.read_source(source, receipt_kind=receipt_kind,
                                requested_room_id=requested_room_id, **kw)
