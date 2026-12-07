"""Adapter Registry（GOAL-EMH-4 §19）。

显式、版本化的 adapter 白名单——所有 adapter 必须 registered + versioned。
未知 adapter -> AdapterError(UNSUPPORTED_ADAPTER)；不得动态 import 任意路径
代码（registry 只做显式静态映射）。

注册项（adapter_id 与 envelope.ADAPTER_IDS 白名单对齐）：
  local-file-adapter-v1       LocalFileAdapter（GOAL-EMH-3 既有）
  git-file-adapter-v1         GitFileAdapter（GOAL-EMH-4）
  runtime-receipt-adapter-v1  RuntimeReceiptAdapter（GOAL-EMH-4）
  agent-report-adapter-v1     AgentReportAdapter（GOAL-EMH-4）
"""
from ..envelope import ADAPTER_IDS
from .contract import AdapterError, ERR_UNSUPPORTED_ADAPTER

# 显式静态映射（禁止动态 import；新增 adapter 必须在此登记 + 加入
# envelope.ADAPTER_IDS 白名单——两处不一致视为施工错误，测试机械检查）。
ADAPTER_CLASSES = {}


def register(adapter_id, adapter_class):
    """登记 adapter 类（模块加载期调用；重复注册 -> 显式错误）。"""
    if adapter_id in ADAPTER_CLASSES:
        raise ValueError("adapter 重复注册: %s" % adapter_id)
    if adapter_id not in ADAPTER_IDS:
        raise ValueError("adapter %s 未加入 envelope.ADAPTER_IDS 白名单" % adapter_id)
    ADAPTER_CLASSES[adapter_id] = adapter_class
    return adapter_class


def resolve(adapter_id):
    """adapter_id -> adapter 类；未知 -> AdapterError(UNSUPPORTED_ADAPTER)。"""
    cls = ADAPTER_CLASSES.get(adapter_id)
    if cls is None:
        raise AdapterError(ERR_UNSUPPORTED_ADAPTER,
                           "unsupported adapter_id: %r（未注册）" % (adapter_id,),
                           {"adapter_id": adapter_id})
    return cls


def registered_adapters():
    """全部已注册 adapter（(adapter_id, version) 排序列表）。"""
    return sorted((aid, cls.adapter_version)
                  for aid, cls in ADAPTER_CLASSES.items())
