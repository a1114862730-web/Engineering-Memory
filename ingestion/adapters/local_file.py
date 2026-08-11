"""LocalFileAdapter v1：本地文件 exact bytes 摄入（GOAL-EMH-3 §6）。

只做三件事（与 Adapter 契约一致）：
1. read exact bytes——不解析内容、不做目录扫描，单个文件显式指定路径；
2. identify source——source_ref = 规范化绝对路径 URI（file://），
   source_revision = 文件 mtime（ISO-8601 UTC，毫秒）；
3. produce envelope——source_content_hash = SHA-256(exact bytes)（§3 immutable
   identity），由 build_envelope 机械计算，杜绝伪造。

目录 / 不存在 / 读取失败 -> LocalFileAdapterError（REJECT，不产生 envelope）。
"""
import os
from datetime import datetime, timezone
from pathlib import Path

from ..envelope import EnvelopeError, build_envelope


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

    def read_source(self, path):
        """读取 exact bytes + source identity；目录/不存在 -> 显式拒绝。"""
        p = Path(path)
        if p.is_dir():
            raise LocalFileAdapterError("目录不可作为 source（仅接受单个文件）: %s" % p)
        if not p.is_file():
            raise LocalFileAdapterError("source 文件不存在: %s" % p)
        try:
            source_bytes = p.read_bytes()
        except OSError as exc:
            raise LocalFileAdapterError("source 读取失败: %s: %s" % (p, exc)) from exc
        resolved = p.resolve()
        source_ref = "file://" + str(resolved).replace(os.sep, "/")
        return source_bytes, source_ref, _mtime_iso(p)

    def ingest(self, path, requested_room_id, source_type, *, producer="INGESTOR",
               source_ref=None, source_revision=None, source_filename=None,
               sensitivity_hint=None, claim_domain_hint=None):
        """文件 -> Ingestion Envelope（exact bytes 自包含于 payload）。

        返回完整校验过的 envelope；任何失败抛 LocalFileAdapterError /
        EnvelopeError（写入前 REJECT）。
        """
        source_bytes, auto_ref, auto_revision = self.read_source(path)
        filename = source_filename if source_filename is not None else Path(path).name
        try:
            return build_envelope(
                source_bytes=source_bytes,
                source_ref=source_ref or auto_ref,
                source_type=source_type,
                requested_room_id=requested_room_id,
                producer=producer,
                adapter_id=self.adapter_id,
                adapter_version=self.adapter_version,
                source_filename=filename,
                source_revision=source_revision or auto_revision,
                sensitivity_hint=sensitivity_hint,
                claim_domain_hint=claim_domain_hint,
            )
        except EnvelopeError as exc:
            raise LocalFileAdapterError("envelope 构造失败: %s" % exc) from exc
