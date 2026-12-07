"""EMH GOAL-EMH-2 Journal Engine Runtime v0.1（local-first canonical journal）。

实现冻结的 Event / Hash Chain / Checkpoint Contract 的可运行代码：
- Event Envelope / event_digest（RFC 8785 JCS）
- Append + fsync durability + 原子 journal_head
- sequence allocation（strict +1 / unique / never reused）
- hash-chain continuity 校验
- 单 active JSONL segment（segment rolling: DEFERRED）
- Journal scan / load / partial-tail 恢复 / head 重建
- Checkpoint 创建 / digest / checkpoint_head / 分支检测
- 受控测试 Canonical State Builder（in-memory）+ H4 aggregate state_digest
"""

__version__ = "0.1.0"
