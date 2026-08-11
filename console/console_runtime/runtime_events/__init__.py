"""EMH Runtime Event 采集层（GOAL-EMH-NATURAL-MEMORY-FORMATION-1 / Package A）。

薄采集层：
  Runtime Event（EMH_RUNTIME_EVENT_V0_1）
    -> Generic Emitter（本地校验）
    -> Generic Collector（validate -> noise -> dedup -> mapping -> intake）
    -> 既有 Candidate 流程（EMH_MEMORY_CANDIDATE_V1，人工 approve 保留）

公开 API：GenericEmitter / Collector / validate_event / 契约常量。
协议源：docs/RUNTIME_EVENT_PROTOCOL_V0_1.md（canonical protocol source）。
"""
import sys
from pathlib import Path

# 引导（与 console/emh.py 同风格）：console/ 与工作区根加入 sys.path。
# `python -m console_runtime.runtime_events.emitter`（cd console）会先执行
# 本包 __init__ 再导入 emitter，因此包级引导使 -m / 直接执行 / 库导入
# 三种方式均可用；重复插入同一路径幂等。
_CONSOLE = str(Path(__file__).resolve().parents[2])
if _CONSOLE not in sys.path:
    sys.path.insert(0, _CONSOLE)
_WORKSPACE = str(Path(__file__).resolve().parents[3])
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from .collector import (Collector, EVENT_TYPE_TO_CANDIDATE_TYPE,
                        SOURCE_TYPE_TO_RECEIPT_KIND, build_candidate_params,
                        build_claim, is_noise)
from .contract import (EVENT_TYPES, EVENT_TYPES_SET, RUNTIME_EVENT_CONTRACT_ID,
                       RUNTIME_EVENT_VERSION, SOURCE_TYPES, SOURCE_TYPES_SET,
                       RuntimeEventError, validate_event)
from .dedup import LEDGER_FILENAME, SemanticDedup, stable_event_key


def __getattr__(name):
    """惰性公开 GenericEmitter（PEP 562）。

    不在包级预导入 emitter 模块：`python -m console_runtime.runtime_events.
    emitter` 时 runpy 先执行本包 __init__，预导入会导致 RuntimeWarning。
    """
    if name == "GenericEmitter":
        from .emitter import GenericEmitter
        return GenericEmitter
    raise AttributeError(
        "module %r has no attribute %r" % (__name__, name))

__all__ = (
    "Collector", "GenericEmitter", "SemanticDedup",
    "EVENT_TYPE_TO_CANDIDATE_TYPE", "SOURCE_TYPE_TO_RECEIPT_KIND",
    "build_candidate_params", "build_claim", "is_noise",
    "EVENT_TYPES", "EVENT_TYPES_SET", "SOURCE_TYPES", "SOURCE_TYPES_SET",
    "RUNTIME_EVENT_CONTRACT_ID", "RUNTIME_EVENT_VERSION",
    "RuntimeEventError", "validate_event",
    "LEDGER_FILENAME", "stable_event_key",
)
