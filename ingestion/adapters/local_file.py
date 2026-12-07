"""LocalFileAdapter v1：统一普通工程材料 exact bytes 摄入。

只做三件事（与 Adapter 契约一致）：
1. read exact bytes——不解析内容；目录发现由 Batch Driver 负责；
2. identify source——source_ref = 规范化绝对路径 URI（file://），
   source_revision = 文件 mtime（ISO-8601 UTC，毫秒）；
3. produce envelope——source_content_hash = SHA-256(exact bytes)（§3 immutable
   identity），由 build_envelope 机械计算，杜绝伪造。

目录 / 不存在 / 读取失败 -> LocalFileAdapterError（REJECT，不产生 envelope）。
"""
import os
from datetime import datetime, timezone
from pathlib import Path

from .contract import (DEFAULT_MAX_SOURCE_BYTES, AdapterError, AdapterResult,
                       ERR_INVALID_SOURCE_REF, ERR_OVERSIZE_SOURCE,
                       ERR_SOURCE_NOT_FOUND, ERR_UNSUPPORTED_SOURCE_ENCODING)
from ..envelope import EnvelopeError, source_bytes_sha256


class LocalFileAdapterError(ValueError):
    """adapter 拒绝（读取失败或路径非法；不产生 envelope）。"""


def _mtime_iso(path):
    st = path.stat()
    return (datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


class LocalFileAdapter:
    """注册 adapter：local-file-adapter-v1（envelope.ADAPTER_IDS 白名单成员）。"""

    adapter_id = "local-file-adapter-v1"
    adapter_version = "0.1.0"

    def read_source(self, path, *, source_type="DOCUMENT",
                    requested_room_id=None, source_ref=None,
                    source_revision=None, source_filename=None,
                    max_source_bytes=DEFAULT_MAX_SOURCE_BYTES,
                    authority_hint=None, claim_domain_hint=None,
                    sensitivity_hint=None):
        """单个 Markdown/TXT/JSON 等工程材料 -> AdapterResult。"""
        p = Path(path)
        if p.is_dir():
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "目录不可作为单项 source: %s" % p)
        if not p.is_file():
            raise AdapterError(ERR_SOURCE_NOT_FOUND,
                               "source 文件不存在: %s" % p)
        try:
            source_bytes = p.read_bytes()
        except OSError as exc:
            raise AdapterError(ERR_SOURCE_NOT_FOUND,
                               "source 读取失败: %s: %s" % (p, exc)) from exc
        if len(source_bytes) > max_source_bytes:
            raise AdapterError(
                ERR_OVERSIZE_SOURCE,
                "source 超过 max_source_bytes=%d（实际 %d bytes）"
                % (max_source_bytes, len(source_bytes)),
                {"source_size": len(source_bytes),
                 "max_source_bytes": max_source_bytes})
        try:
            source_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AdapterError(ERR_UNSUPPORTED_SOURCE_ENCODING,
                               "source 不是 UTF-8 文本: %s" % exc) from exc
        resolved = p.resolve()
        result = AdapterResult(
            adapter_id=self.adapter_id,
            adapter_version=self.adapter_version,
            source_type=source_type,
            source_ref=source_ref or (
                "file://" + str(resolved).replace(os.sep, "/")),
            source_revision=source_revision or _mtime_iso(p),
            exact_source_bytes=source_bytes,
            source_content_hash=source_bytes_sha256(source_bytes),
            source_metadata={"source_form": "file"},
            requested_room_id=requested_room_id,
            authority_hint=authority_hint,
            claim_domain_hint=claim_domain_hint,
            sensitivity_hint=sensitivity_hint,
            source_filename=source_filename or p.name,
        )
        return result.check_size(max_source_bytes).check_supported_encoding()

    def read_inline(self, content, *, source_ref, source_type="CHAT_RECORD",
                    requested_room_id=None, source_revision=None,
                    source_filename="handoff.txt",
                    max_source_bytes=DEFAULT_MAX_SOURCE_BYTES,
                    authority_hint=None, claim_domain_hint=None,
                    sensitivity_hint=None):
        """显式 inline handoff/text material；source_ref 必须稳定且非空。"""
        if isinstance(content, str):
            raw = content.encode("utf-8")
        elif isinstance(content, (bytes, bytearray)):
            raw = bytes(content)
        else:
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "inline content 必须为 str/bytes")
        if not (isinstance(source_ref, str) and source_ref.strip()):
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "inline material 必须显式 source_ref")
        result = AdapterResult(
            adapter_id=self.adapter_id,
            adapter_version=self.adapter_version,
            source_type=source_type,
            source_ref=source_ref.strip(),
            source_revision=source_revision,
            exact_source_bytes=raw,
            source_content_hash=source_bytes_sha256(raw),
            source_metadata={"source_form": "inline"},
            requested_room_id=requested_room_id,
            authority_hint=authority_hint,
            claim_domain_hint=claim_domain_hint,
            sensitivity_hint=sensitivity_hint,
            source_filename=source_filename,
        )
        return result.check_size(max_source_bytes).check_supported_encoding()

    def ingest(self, path, requested_room_id, source_type, *, producer="INGESTOR",
               source_ref=None, source_revision=None, source_filename=None,
               sensitivity_hint=None, claim_domain_hint=None):
        """文件 -> Ingestion Envelope（exact bytes 自包含于 payload）。

        返回完整校验过的 envelope；任何失败抛 LocalFileAdapterError /
        EnvelopeError（写入前 REJECT）。
        """
        try:
            result = self.read_source(
                path, source_type=source_type,
                requested_room_id=requested_room_id,
                source_ref=source_ref, source_revision=source_revision,
                source_filename=source_filename,
                sensitivity_hint=sensitivity_hint,
                claim_domain_hint=claim_domain_hint)
            return result.to_envelope(producer=producer)
        except EnvelopeError as exc:
            raise LocalFileAdapterError("envelope 构造失败: %s" % exc) from exc
