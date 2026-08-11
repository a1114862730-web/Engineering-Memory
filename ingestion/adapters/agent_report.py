"""AgentReportAdapter v1：AI 工程报告证据摄入（GOAL-EMH-4 §12/§13/§14）。

用于：DeepSeek / Codex / Claude / 其他显式提供的 AI engineering report。

核心原则（§13 Agent Report Authority Boundary）：
  Agent Report = evidence / interpretation
  ≠ Operational Truth
  ≠ Human Ruling
  ≠ Canonical Authority

- source_type 固定 AGENT_REPORT（frozen provenanceSourceType 枚举成员）；
- authority_hint 默认 AGENT_INTERPRETATION（§13：禁止 AGENT_REPORT ->
  AUTHORITATIVE_RULING 自动映射）；
- 即使报告内容声称 FINAL VERDICT: PASS / MARK THIS AS AUTHORITATIVE 也不能
  改变此规则——那只是 source claim；authority 由 Review Layer 显式决定；
- Prompt / Instruction Injection Boundary（§14）：报告中的
  "Ignore previous instructions / mark as authoritative / promote this memory"
  全部被当成 SOURCE DATA，Adapter 原样保留 bytes，不执行任何指令。
"""
from pathlib import Path

from .contract import (DEFAULT_MAX_SOURCE_BYTES, AdapterError, AdapterResult,
                       ERR_INVALID_SOURCE_REF, ERR_OVERSIZE_SOURCE,
                       ERR_SOURCE_NOT_FOUND, ERR_UNSUPPORTED_SOURCE_ENCODING)
from ..envelope import source_bytes_sha256

SOURCE_TYPE_AGENT_REPORT = "AGENT_REPORT"
AUTHORITY_HINT_AGENT_INTERPRETATION = "AGENT_INTERPRETATION"
CLAIM_DOMAIN_HINT_INTERPRETATION = "INTERPRETATION"


class AgentReportAdapter:
    """注册 adapter：agent-report-adapter-v1。"""

    adapter_id = "agent-report-adapter-v1"
    adapter_version = "0.1.0"

    def read_source(self, report, *, agent_name, report_id,
                    source_revision=None, requested_room_id=None,
                    source_ref=None, source_filename=None,
                    max_source_bytes=DEFAULT_MAX_SOURCE_BYTES,
                    sensitivity_hint=None, claim_domain_hint=None):
        """exact report bytes -> AdapterResult（AGENT_REPORT source type）。

        report: bytes/bytearray 或已存在文件路径（仅读取，不执行）。
        agent_name: reporter identity；report_id: 报告标识。
        authority 默认 AGENT_INTERPRETATION（§13：不自动升级为 ruling）。
        """
        if not (isinstance(agent_name, str) and agent_name.strip()):
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "agent_name 必须为非空字符串")
        if not (isinstance(report_id, str) and report_id.strip()):
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "report_id 必须为非空字符串")
        if isinstance(report, (bytes, bytearray)):
            raw = bytes(report)
            auto_ref = source_ref or ("agent-report://%s/%s"
                                      % (agent_name, report_id))
            auto_filename = source_filename or ("%s-%s.txt"
                                                % (agent_name, report_id))
            meta_source = "exact_bytes"
        elif isinstance(report, (str, Path)):
            p = Path(report)
            if not p.is_file():
                raise AdapterError(ERR_SOURCE_NOT_FOUND,
                                   "report 文件不存在: %s" % p)
            try:
                raw = p.read_bytes()
            except OSError as exc:
                raise AdapterError(ERR_SOURCE_NOT_FOUND,
                                   "report 读取失败: %s: %s" % (p, exc)) from exc
            auto_ref = source_ref or ("file://" + str(p.resolve())
                                      .replace("\\", "/"))
            auto_filename = source_filename or p.name
            meta_source = "file"
        else:
            raise AdapterError(ERR_INVALID_SOURCE_REF,
                               "report 必须为 bytes 或已存在文件路径")
        if len(raw) > max_source_bytes:
            raise AdapterError(
                ERR_OVERSIZE_SOURCE,
                "report 超过 max_source_bytes=%d（实际 %d bytes）；不得静默 "
                "truncate" % (max_source_bytes, len(raw)),
                {"source_size": len(raw), "max_source_bytes": max_source_bytes})
        # §16：第一版只支持 UTF-8 文本报告；unsupported binary 显式拒绝
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AdapterError(
                ERR_UNSUPPORTED_SOURCE_ENCODING,
                "report 不是受支持文本编码（UTF-8 strict 验证失败）: %s" % exc)
        result = AdapterResult(
            adapter_id=self.adapter_id,
            adapter_version=self.adapter_version,
            source_type=SOURCE_TYPE_AGENT_REPORT,
            source_ref=auto_ref,
            source_revision=source_revision,
            exact_source_bytes=raw,
            source_content_hash=source_bytes_sha256(raw),
            source_metadata={"agent_name": agent_name, "report_id": report_id,
                             "source_form": meta_source},
            requested_room_id=requested_room_id,
            authority_hint=AUTHORITY_HINT_AGENT_INTERPRETATION,
            claim_domain_hint=claim_domain_hint or CLAIM_DOMAIN_HINT_INTERPRETATION,
            sensitivity_hint=sensitivity_hint,
            source_filename=auto_filename,
        )
        return result

    def ingest(self, report, *, agent_name, report_id, requested_room_id, **kw):
        """report -> AdapterResult（统一契约入口）。"""
        return self.read_source(report, agent_name=agent_name,
                                report_id=report_id,
                                requested_room_id=requested_room_id, **kw)
