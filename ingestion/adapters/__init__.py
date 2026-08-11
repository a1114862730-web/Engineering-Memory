"""Ingestion source adapters：外部证据 -> Ingestion Envelope。

Adapter 契约（GOAL-EMH-4 §4/§20）：
- 只做 source acquisition / exact bytes / stable identity / metadata；
- 不解析内容语义（normalization 由 Normalizer 负责）；
- 不扫描目录（每个 source 显式指定文件路径）；
- 不执行 shell / 测试 / 部署（Runtime Receipt 是 Evidence Adapter）。

Registry（GOAL-EMH-4 §19）：全部 adapter registered + versioned；
模块加载期显式注册到 adapters.registry（与 envelope.ADAPTER_IDS 白名单对齐）。
"""
from .registry import register  # noqa: E402

from .local_file import LocalFileAdapter  # noqa: E402
from .git_file import GitFileAdapter  # noqa: E402
from .runtime_receipt import RuntimeReceiptAdapter  # noqa: E402
from .agent_report import AgentReportAdapter  # noqa: E402

# 显式注册（§19：registered + versioned；未知 adapter -> UNSUPPORTED_ADAPTER）
register(LocalFileAdapter.adapter_id, LocalFileAdapter)
register(GitFileAdapter.adapter_id, GitFileAdapter)
register(RuntimeReceiptAdapter.adapter_id, RuntimeReceiptAdapter)
register(AgentReportAdapter.adapter_id, AgentReportAdapter)

__all__ = ("LocalFileAdapter", "GitFileAdapter", "RuntimeReceiptAdapter",
           "AgentReportAdapter", "register")
