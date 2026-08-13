"""Submitter（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §9/§63）。

把 pending Runtime Event 投递给**既有** Generic Emitter -> Generic Collector
-> 既有 CandidateStore。本模块不创建第二套 pipeline；只负责：

  - 构造真实 intake 的 GenericEmitter（Collector enable_real_intake=True，
    该显式授权由 capture CLI 的 --commit / Sensor 受控模式逐次给出）；
  - 返回 Collector 结构化 receipt（accepted / reason / candidate_id /
    event_key 等），由 Outbox 分类为 ACKNOWLEDGED / DUPLICATE / FILTERED /
    PENDING / QUARANTINED。

禁止：auto approve / auto promote / 绕过既有 Collector dedup /
直接写 Journal / SQLite / Read Model。
"""
import sys
from pathlib import Path

_CONSOLE_ROOT = str(Path(__file__).resolve().parents[2])
if _CONSOLE_ROOT not in sys.path:
    sys.path.insert(0, _CONSOLE_ROOT)
_WORKSPACE = str(Path(__file__).resolve().parents[3])
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from console_runtime.runtime_events.collector import Collector  # noqa: E402
from console_runtime.runtime_events.emitter import GenericEmitter  # noqa: E402


class Submitter:
    """默认投递器：GenericEmitter + Collector(enable_real_intake=True)。

    真实 intake 显式构建（Pre-B §15）：只有 capture 链路的 --commit /
    受控 Sensor 模式才会构造本对象；普通默认路径仍为 fail-safe。
    """

    def __init__(self, emitter=None):
        if emitter is None:
            emitter = GenericEmitter(
                collector=Collector(enable_real_intake=True))
        self.emitter = emitter

    def submit(self, event):
        """投递一个事件 -> Collector 结构化 receipt（非 dry-run）。"""
        return self.emitter.emit(event, dry_run=False)
