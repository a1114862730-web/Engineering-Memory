"""Runtime Capture Bridge（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1）。

本地工程 Runtime（Execution Guard / Git / Agent Receipt / Future Sensor）
→ Durable Outbox → 既有 Generic Emitter → 既有 Generic Collector →
既有 CandidateStore（prepare / review / approve → Canonical Journal）。

本包只负责（任务卡 §1 负责列表）：
  observe / structure / persist-before-submit / retry / dedup（复用既有
  SemanticDedup）/ submit / receipt / recover

不负责：agent permission / task approval / credit scoring / canonical
approval / investment decision。

模块：
  outbox.py            Durable Outbox（pending / receipts / quarantine）
  submitter.py         投递：pending event -> GenericEmitter（真实 intake）
  bridge.py            编排：capture / flush / status（CLI 同层事实源）
  sensor_contract.py   Sensor 契约：Guard / Git / AgentReceipt 事件构造
"""
