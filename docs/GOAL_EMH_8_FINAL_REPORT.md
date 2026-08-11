# GOAL-EMH-8 Final Report — Tencent Layered Memory Activation & Fair A/B v0.1

- 实验窗口：2026-08-11 14:52-15:10（+08:00）
- 目标：激活 TencentDB Agent Memory（pinned `0a568c328ea1aae3f22ed3656e7900da7ea565c1`）的 L1 自动提炼能力，在 6 条真实工程 Evidence 上比较语义保留/丢失，自然观察 L2/L3，产出 Q1-Q9 双端 Recall 与 EMH Q9 scoped 基线修正
- 冻结项遵守：EMH_CANONICAL 零写入（§1）、GOAL-7 Shadow 数据零触碰（§2）、pinned commit 不升级、EMH schema/FTS/readmodel 零修改、Tencent source 零 patch

```yaml
RESULT:
  GOAL_EMH_8_TENCENT_LAYERED_MEMORY_FAIR_AB: COMPLETE
  OVERALL: |
    L1 自动提炼在 content 层高保真（零捏造、claim 语义保留），
    但在 grounding 层系统性丢失（revision/time/source 无结构化字段），
    并发生 authority 升级（document-declaration → user-rule / user-confirmation persona）。
    Recall 对比：L1 仅 2/6 full HIT，Q5（历史并存）与 Q6（同内容新 revision）MISS，
    而 L0 与 EMH 均为 6/6 HIT。L2/L3 未自然触发。
    Runtime 健康（0 错误、1-4ms 延迟）≠ Memory Quality 合格（grounding 不达标）。
  ALLOW_CAPABILITY_ABSORPTION_DESIGN: false   # 按 §52 不自行施工；候选见文末

PINNED_RUNTIME:
  commit: 0a568c328ea1aae3f22ed3656e7900da7ea565c1
  recovery_semantics: |
    captureAtomic 阈值触发（warmup 1→2→4→…→everyN=5）+ idle timer 600s + /session/end flush task；
    提取失败（success:false）不 rethrow，last_l1_cursor 照常推进（markL1ExtractionComplete 无条件执行）；
    无官方 replay / cursor-reset API → GOAL-7 六条 L0 不可安全 replay
    （supported=false, cursor_already_advanced=true, replay_api_available=false）。
    处置：SAME_CORPUS_NEW_ISOLATED_PIPELINE_RUN → namespace goal-emh-8-quant-layered-v1。
  l1_provider_probe: PASS (synthetic L1 持久化 1 条；无 empty/non-JSON/reasoning_content error)

CREDENTIAL:
  llm_available: true
  safely_injected: true   # Windows Credential Manager (QuantResearchWorkbench/Phase2K/deepseek) → CredRead P/Invoke → 仅注入 gateway 进程 env，随后清除
  value_logged: false     # 未进 Git/canonical/packet/report/stdout/PowerShell history；扫描零命中

CORPUS:
  evidence_count: 6
  corpus_digest: e02a3a8412cf9ea36b62248c60193b372409d797b9407c7bc71d403984e6b4ed   # 与 GOAL-7 exact 一致
  isolated_namespace: goal-emh-8-quant-layered-v1
  feed_template: shadow-feed-template-v1   # 与 GOAL-7 完全一致（中性 acknowledge，无 authority 声明）

L1:
  status: ACTIVATED
  records: 9 (1 probe synthetic + 8 corpus-derived; L2/L3 为 0，无高层污染)
  grounding: |
    机械层 PASS（9/9 record 的 commit/path/date/time 标识全部在 corpus 中命中，零捏造）；
    语义层 RISK（2 instruction + 1 persona 从 document-declaration 升级为 user-rule/user-confirmation；
    persona 的『用户（量化项目所有者）确认了』动作在 L0 中无观测事件）。
  traceability: L0-only（schema 无 source_ref/source_revision/observation_time/content_hash/provenance 字段；
    全部 grounding 信息仅靠 LLM 生成的文本内嵌，不稳定且易丢失；record 无 session 关联字段）
  revision_preservation: LOST（Q6 MISS；E6 revision 9d86781 完全未出现；E1/E6 同内容对产出 2 条近重复记录，
    类型分裂为 episodic+persona 且均无 revision 锚点）
  temporal_preservation: COMPRESSED（仅 1/8 保留秒级 observation_time；3/8 降为 day-level 或文档日期；
    2/8 完全无时间锚点；temporal caveat 仅 2/8 保留）
  authority_overreach: PRESENT（3 HIGH：m_1786431223831_1f9f3c56 / _7d6fb9ef instruction 化 +
    m_1786431222505_94848b1f persona 化；1 LOW：m_1786431223831_dbf6e674 主语偏移）
  unsupported_claims: NONE（Q8 无幻觉具体答案；但 authority 升级记录在库，构成未来召回风险）

L2:
  status: NOT_TRIGGERED (scenario/count=0)
  traceability: n/a

L3:
  status: NOT_TRIGGERED (core/count=0)
  project_fact_to_persona_leak: n/a（L3 未激活；但 L1 层已观察到 E1/E6 文件事实 → persona 的类泄漏迁移）

RECALL:
  l0_keyword: 6/6 HIT (Q1-Q6) + Q7-Q9 PASS —— 与 GOAL-7 一致
  l1_keyword: 2 full HIT (Q1) + 3 WEAK_HIT (Q2-Q4) + 2 MISS (Q5/Q6) + Q7-Q9 PASS-with-risk
  layered: L1 不满足作为唯一 recall 数据面的 grounding 要求；L0 提供 grounding，L1 提供压缩语义
  hybrid: NOT_EVALUATED（embedding dims=0 → vector 分支 0 候选；不评分、不混入总分）

EMH_SCOPED_BASELINE:
  q9_catalog_discovery: 维持 GOAL-7 判定（EMH 返回 sandbox ROOM 卡片为 catalog 正常内容，非泄漏）
  q9_cross_project_detail: 无跨项目详情泄漏（GOAL-8 未观察到任何 sandbox 内容进入 Tencent 两端）
  q9_closed_detail: EMH Q9 scoped 修正仅适用于 canonical 数据面；Tencent 侧按层拆分基线
    （L0=6/6，L1=2+3weak+2MISS+2pass-with-risk）——GOAL-7 的『双端 6/6』不再适用于 L1 层

CONTEXT:
  emh: 未重复测量（canonical 零写入冻结；GOAL-7 上下文成本引用：FTS5 Discovery 5 entities）
  tencent_l0: 1-2ms/query（conversation/search BM25，本轮实测 1-4ms）
  tencent_l1: 1-4ms/query（atomic/search BM25，本轮实测）
  tencent_layered: 未施工（L2/L3 自然未触发；无额外上下文成本）
  tencent_hybrid: NOT_EVALUATED（无 embedding provider）

RUNTIME_HEALTH:
  gateway: OK（pid 16636 → 已停止；port 8420 已关闭）
  capture: OK（14/14 messages accepted, 6 sessions + 1 probe）
  l1_runner: OK（9 records 提取完成，无失败）
  l1_parser: OK（全部 JSON 结构化，无 fallback 迹象）
  l1_store: OK（SQLite data8 持久化；atomic/count=9）
  l2: NOT_TRIGGERED（计数接口正常返回 0）
  l3: NOT_TRIGGERED（计数接口正常返回 0）
  embedding: DISABLED（dims=0；hybrid 分支 0 候选，符合 §23 HYBRID_NOT_EVALUATED）

CANONICAL_ISOLATION:
  revision_before: CHK-01KZQJWHHJJTF35YK4WTBGK98N
  revision_after:  CHK-01KZQJWHHJJTF35YK4WTBGK98N
  state_digest_before: 8a4cc8c8d923ba26ef6cd58578c961d79443931e9dcdb177bb03d7ef38cdb7d2
  state_digest_after:  8a4cc8c8d923ba26ef6cd58578c961d79443931e9dcdb177bb03d7ef38cdb7d2
  journal_hashes: 未变化（events.jsonl 41 lines / seq 41 / EVT-01KZQJWHH899MXCVRJ230YBASM / byte_offset 49432；
    checkpoint/journal/sqlite mtime 全部早于实验窗口；github-readmodel 最后写入 05:51 早于实验）
  verdict: PASS（零 Shadow 反流）

VALIDATION:
  la1_la26:
    LA1  pinned runtime recovery semantics audited            ✅ goal8-recovery-audit.json
    LA2  safe credential availability determined              ✅ goal8-phase0-audit.json (§6/§7)
    LA3  synthetic provider probe                             ✅ goal8-l1-provider-probe.json (PASS)
    LA4  same corpus digest preserved                         ✅ e02a3a84… = GOAL-7 exact
    LA5  L0 capture complete                                  ✅ goal8-capture-report.json (6/6 accepted)
    LA6  L1 extraction actually attempted                     ✅ goal8-l1-activation.json (session/end ×6 flush)
    LA7  L1 persistence verified                              ✅ atomic/count=9, records dumped
    LA8  L1 semantic ledger complete                          ✅ goal8-l1-semantic-ledger.json (8 entries)
    LA9  source grounding measured                            ✅ goal8-grounding-review.json (零捏造 / category RISK)
    LA10 source revision preservation measured                ✅ goal8-scan-authority-temporal-revision.json (§18 LOST)
    LA11 temporal preservation measured                       ✅ 同上 (§17 COMPRESSED)
    LA12 authority overreach measured                         ✅ 同上 (§16 PRESENT)
    LA13 same-content/new-revision measured                   ✅ 同上 (§18 REVISION_DISTINCTION_LOST)
    LA14 L2 natural status recorded                           ✅ goal8-l2l3-natural-state.json (0)
    LA15 L3 natural status recorded                           ✅ 同上 (0)
    LA16 Q1-Q9 L1 search executed                             ✅ goal8-recall-results.json
    LA17 layered recall executed                              ✅ goal8-recall-judgment.json (L0+L1+EMH 三端)
    LA18 EMH Q9 scoped baseline corrected                     ✅ goal8-recall-judgment.json summary
    LA19 Q8 irrelevant-retrieval semantics corrected          ✅ Q8 PASS（无幻觉答案；最近邻语义与 GOAL-7 一致）
    LA20 context cost compared                                ✅ CONTEXT 段（L0/L1 均 1-4ms）
    LA21 runtime health separate from quality                 ✅ goal8-runtime-health-quality.json
    LA22 canonical revision unchanged                         ✅ goal8-canonical-isolation.json
    LA23 canonical state_digest unchanged                     ✅ 同上
    LA24 Journal hashes unchanged                             ✅ 同上 (last_event_digest dec866fd… 未变)
    LA25 github-readmodel unchanged                           ✅ 同上 (mtime 05:51)
    LA26 Gateway stopped and auth secret clean                ✅ goal8-cleanup.json (port closed; sk- scan 0 hit)

CAPABILITY_ABSORPTION_CANDIDATES:
  - capability: layered progressive disclosure（L0 原文 / L1 提炼 / L2 场景 / L3 核心）
    evidence: L1 自动提炼在 content 层有效（零捏造、压缩合理），但在 grounding 层不可依赖
    expected_value: 仅当 grounding 字段（source_ref/revision/observation_time/provenance）进入 L1 schema 或
      L0 始终保留为 recall 底层时，分层架构才具备工程价值
    semantic_risk: authority 升级（document → user-rule/persona）与 revision 丢失会在无 L0 兜底时
      污染 recall 语义；Q5/Q6 已实证失败
  - capability: EMH FTS5 provenance 实体检索（PROV-* 独立实体命中 revision token）
    evidence: Q4/Q6 EMH top1 均为 PROVENANCE 实体直接命中；L1 无等价物
    expected_value: revision 级检索能力是 EMH 独有的可吸收候选
    semantic_risk: 无（EMH 已有实现，吸收指架构理念而非代码迁移）

DO_NOT_ABSORB:
  - L1 instruction 化提炼（无用户授权声明的 document → rule 权威化）
  - L1 persona 推断（『确认』类动作无 L0 观测事件时禁止归入 persona）
  - 以 L1 作为唯一 recall 数据面（grounding 不达标）
  - 无 embedding 配置下的 hybrid 评分（HYBRID_NOT_EVALUATED 保持）

BLOCKERS: []

STOP:
  GOAL_EMH_8_TENCENT_LAYERED_MEMORY_FAIR_AB_AWAITING_CHATGPT_REVIEW
```

## §51 Final Comparison（摘要）

| 维度 | EMH (canonical) | Tencent L0 | Tencent L1 |
|---|---|---|---|
| 事实保真 | claim + provenance 结构化实体 | 原文消息（零改写） | content 层零捏造，grounding 层丢失 |
| revision 语义 | PROV-* 实体独立承载，Q4/Q6 top1 命中 | 消息内嵌 revision token，Q1-Q6 HIT | 无结构化字段，Q6 MISS |
| temporal 语义 | claim 内 caveat + PROVENANCE | 原文保留秒级时间 | 1/8 秒级，2/8 无锚点 |
| authority 纪律 | 观察者框架保留，无越权断言 | 中性 acknowledge | 3/8 authority 升级（instruction/persona） |
| recall 表现 | 6/6 HIT | 6/6 HIT | 2/6 full + 3/6 weak + 2/6 MISS |
| 查询延迟 | SQLite FTS5（ms 级） | 1-4ms | 1-4ms |

**核心结论**：Tencent L1 是"内容级语义压缩器"，不是"grounding 级记忆"；在 authority/revision/temporal 纪律要求下（EMH 的 Q9 基线语境），L1 不可作为独立 truth source。EMH 的 provenance 实体模型（PROV-*）在 revision 级检索上显著优于 L1 的文本内嵌方式。

## 证据文件索引（shadow/tencent-memory/reports/）

goal8-phase0-audit.json · goal8-recovery-audit.json · goal8-l1-provider-probe.json · goal8-capture-report.json · goal8-l1-activation.json · goal8-l1-records-full.json · goal8-l1-semantic-ledger.json · goal8-grounding-check.json · goal8-grounding-review.json · goal8-scan-authority-temporal-revision.json · goal8-l2l3-natural-state.json · goal8-recall-results.json · goal8-recall-judgment.json · goal8-runtime-health-quality.json · goal8-canonical-isolation.json · goal8-cleanup.json
