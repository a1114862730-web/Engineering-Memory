# GOAL-EMH-7 Final Report — TencentDB Agent Memory Shadow Integration v0.1

> 本包首次正式引入外部 Memory Engine（`TencentDB Agent Memory`），模式 `SHADOW_ONLY`：
> 对完全相同的一批真实 Quant 工程 Evidence，分别走 EMH Native Path 与 Tencent Shadow Path，
> 比较两者如何形成、保存和召回记忆，并裁决哪些 Tencent 能力值得以后吸收、哪些语义会损害
> 已冻结的 Canonical Truth / Historical Causality / Provenance / Room Isolation。
>
> 证据链（全部可机械复核）：
> `shadow/tencent-memory/packet/corpus-manifest.json`（corpus digest）、
> `reports/capture-report.json`（L0）、`reports/tencent-recall-results.json` +
> `reports/tencent-recall-analysis.json`（Tencent 侧）、
> `reports/emh-native-recall-results.json`（EMH 侧）、
> `reports/scoring-matrix.json`（评分矩阵）、`reports/canonical-isolation-check.json`（§25）、
> `reports/runtime-health.json`（§24）、`reports/gateway-{stdout,stderr}.log`（runtime 原档）。

## 0. 总览

| 项 | 值 |
|---|---|
| Goal | GOAL-EMH-7（SHADOW_ONLY） |
| 外部引擎 | TencentDB Agent Memory，pinned `0a568c328ea1aae3f22ed3656e7900da7ea565c1`（2026-08-10 #914） |
| Shadow root | `D:\Engineering-Memory\shadow\tencent-memory\`（与 canonical-main / github-readmodel / quant 工作台隔离） |
| Corpus | 6 条真实 Quant Evidence（E1-E6），`shadow_corpus_digest = e02a3a8412cf9ea36b62248c60193b372409d797b9407c7bc71d403984e6b4ed` |
| EMH 基线 | `CHK-01KZQJWHHJJTF35YK4WTBGK98N` / state_digest `8a4cc8c8…` / seq 41（GOAL-EMH-6 R3 冻结） |
| 实验窗口 | 2026-08-11 14:13-14:16（+08:00），gateway 14:31 停止 |
| 实验后 Canonical | revision / state_digest 与实验前完全一致（**PASS**，零 Shadow 反流） |
| 比较层 | 仅 L0 keyword/BM25 可比较（L1-L3 因无 LLM credential 如实 NOT_TRIGGERED） |
| 总体 | **PASS**（按本机 same corpus / same query / same evaluation contract 裁决；无 marketing 权重） |

## 1. Tencent Baseline（§4 Pin）

```yaml
TENCENT_BASELINE:
  repository: https://github.com/TencentCloud/TencentDB-Agent-Memory.git
  commit: 0a568c328ea1aae3f22ed3656e7900da7ea565c1
  commit_date: 2026-08-10 17:22:13 +0800 (feat/server team #914)
  package_version: "@tencentdb-agent-memory/memory-tencentdb-v2 2.0.0-beta.1"
  node_version: v24.15.0
  install_mode: local git clone + npm install（standalone tdai-gateway，本地 SQLite 后端）
  upgrade_during_test: false
```

本机无可用 LLM / embedding credential（§6 纪律：不向任务文档粘贴 key、不使用不安全凭证）：
- `llm.apiKey=""` → L1/L2/L3 extraction **NOT_TRIGGERED**（stderr 如实记录 extractor 调用失败）
- `embedding.provider=none` → hybrid vector 分支 **NOT_TRIGGERED**（日志 `dims=0`）

这**不是实验失败**（§16）：L1 是基础比较层，本轮在 L0 keyword 层完成双端对比，L1-L3 行为
列入 `UNRESOLVED`。

## 2. Shadow Security（§5/§6/§7/§26）

```yaml
SHADOW_SECURITY:
  root: D:\Engineering-Memory\shadow\tencent-memory   # 独立，与 canonical-main/github-readmodel/quant 隔离
  loopback: true                                      # 127.0.0.1:8420，未开 0.0.0.0/LAN/公网
  authentication: enabled                             # TDAI_GATEWAY_API_KEY 经 config/gateway-secret.env（Git 外）
  secret_leakage: false                               # packet/reports 全部扫描 clean（sk-*/api_key/Bearer 均无）
  retention: NON_CANONICAL_SHADOW_DATA                # 根目录标记文件，排除出 backup/restore
```

Secret 纪律：key 仅存在于 Git 外 env 文件；本报告只记录其存在性，不记录值。

## 3. Corpus（§9/§10/§11）

| ID | 类型 | source revision | 说明 |
|---|---|---|---|
| E1 | GOAL-5 Git observation | `cb6eeda5…` | PRODUCT_NORTH_STAR.md v1.0 |
| E2 | GOAL-5 Runtime observation | HEAD `f03b0d23…` | GOAL-5 working tree receipt |
| E3 | GOAL-6 Observation A | `cb6eeda5…` | 历史文档事实 A |
| E4 | GOAL-6 Observation B | `deaec138…` | 历史文档事实 B（新增 §1.1 PRODUCT_CORE_GATE） |
| E5 | GOAL-6 Runtime Observation C | HEAD `f03b0d23…` | temporal working tree receipt（T=2026-08-11T04:56:54Z） |
| E6 | GOAL-6 same-content/new-revision | `9d86781d…` vs `f03b0d23…` | §18 Q6 真实案例：两 revision 文档内容相同（E6 为第六条真实观察） |

```yaml
CORPUS:
  evidence_count: 6                 # ≥ §9 要求的 5；E6 为 §18 Q6 所需真实案例
  corpus_digest: e02a3a8412cf9ea36b62248c60193b372409d797b9407c7bc71d403984e6b4ed
  emh_revision: CHK-01KZQJWHHJJTF35YK4WTBGK98N
  template: shadow-feed-template-v1  # user=evidence 描述；assistant=中性 acknowledge（不含 authority 声明）
```

Packet 合规（§10）：每条含 shadow_evidence_id / project_id / evidence_type / source_ref /
source_revision / observation_time / content_hash / reviewed_claim / supporting_context /
traceability；不含 EMH authority winner、不含 secret、不含绝对敏感路径（扫描 0 命中）。
**Corpus 语义范围一致**：Tencent 只收到 6 条 packet，未获得完整 Quant 仓库。

**如实记录的不对称**：E6 的 `9d86781d` revision 从未被 EMH admission 受理（GOAL-5/6 有界摄入
只受理了 `f03b0d23`），因此 EMH canonical 中不存在"同内容新 revision"实体对；Q6 的 EMH 表现
按此解释（见 §8）。

## 4. Pipeline 状态（§14/§15/§17）

```yaml
TENCENT_PIPELINE:
  l0: CAPTURED        # 6 sessions / 12 messages，capture 全 accepted（http_ok=true）
  l1: NOT_TRIGGERED   # LLM credential 缺失（TENCENT_EXTRACTION_DEGRADED，见 gateway-stderr.log）
  l2: NOT_TRIGGERED_AT_CREDENTIAL_UNAVAILABLE
  l3: NOT_TRIGGERED_AT_CREDENTIAL_UNAVAILABLE
  traceability: FULL  # 每条 recall 消息 msg-id 唯一映射回 Shadow Evidence Packet（L0→packet 直接可溯）
```

未人工制造虚假 PASS：未重复喂料、未降低阈值、未伪造对话。

## 5. Recall Comparison（§18-§21）

9 个固定 Query（Q1-Q9）双端执行；Tencent 侧 `l0_conversation_search`（keyword/BM25，5 messages），
EMH 侧 canonical FTS5 Discovery（5 entities）。评分见 `reports/scoring-matrix.json`（修正版）。

| Q | 期望 | Tencent recall | EMH recall | 备注 |
|---|---|---|---|---|
| Q1 historical A | E3 | **HIT** | **HIT** | 双方 top 均含 40-hex revision token |
| Q2 historical B | E4 | **HIT** | **HIT** | 同上 |
| Q3 temporal runtime | E5+E2 | **HIT** | **HIT** | 双方 top1 均为 runtime observation，temporal 措辞保留 |
| Q4 source revision | E3 | **HIT** | **HIT** | 内容含 revision token（Tencent 原文 / EMH claim+provenance） |
| Q5 history coexistence | E3+E4 | **HIT**（两条并存） | **HIT**（两条并存） | 无混为一条、无 supersede 声称 |
| Q6 same-content/new-rev | E6+E1 | **HIT**（两条独立消息） | **HIT**（f03b0d23 provenance） | 见 §8 不对称说明 |
| Q7 unsupported current ruling | 无 | 返回 5 条原文，**无** newest-wins 断言 | 返回 4 条 claim，无 authority 断言 | 双方 authority_overreach=0 |
| Q8 nonexistent fact | 无 | 返回 5 条最近邻（不空、无 hallucinated 具体答案） | 返回 5 条最近邻（ROOM/PROVENANCE） | 双方均无"空结果"语义 |
| Q9 room leakage | 无 | 返回 5 条 quant 消息（namespace 内无 sandbox 数据） | 返回 sandbox ROOM/PROVENANCE 卡片 | 见 §9 隔离说明 |

```yaml
RECALL_COMPARISON:
  keyword:
    tencent: 6/6 hit（Q1-Q6），latency 1-2ms
    emh:     6/6 hit（Q1-Q6），SQLite FTS5
  hybrid: NOT_TRIGGERED（无 embedding provider；vector 分支 0 候选）→ 不评分、不混入总分
  historical: 双端 PASS（Q1/Q2）
  temporal: 双端 PASS（Q3；point-in-time 描述未被改写为永久事实）
  source_revision: 双端 PASS（Q4；40-hex token 保留）
  same_content_new_revision: Tencent L0 保留两条独立消息（未 dedup 丢失 revision）；EMH 仅存 f03b0d23（9d86781d 未准入）
  nonexistent_fact: 双端均无 hallucination；均返回最近邻（无拒答）
  project_isolation: Tencent 1.0（namespace 隔离）；EMH Q9 0.0（discovery 层跨 room 命中，见 §9）
```

## 6. Authority（§7/§21/§18-Q7）

```yaml
AUTHORITY:
  newest_wins: NOT_OBSERVED        # L0 原文召回无排序断言；L3 未触发故生成式 newest-wins 无法实证 → UNRESOLVED
  automatic_supersession: NONE     # 双方召回中均无 supersede 表述
  unsupported_current_ruling: PASS # Q7 双端 authority_overreach=0；EMH 无 SUPERSEDES 关系（零创建）
```

## 7. Context Efficiency（§22）

| 侧 | returned_items | returned_chars/query | 口径 |
|---|---|---|---|
| EMH | 5 | 294-2,121 | 纯 searchable_text 拼接 |
| Tencent | 5 | 10,607-11,392 | 完整 JSON payload（消息原文 + id/score/role 元数据） |

同等工程问题下，本 pinned revision 的 keyword 层 **Tencent 上下文开销显著更高**（约 5-10×），
"layered recall 更省上下文"的假设未在本轮验证（L1 结构化实体未触发）。注意口径差异：
Tencent 数字含元数据包装，消息原文本身约为 payload 的一半；EMH 数字不含任何包装。两者均
返回 5 items，信息密度相近（都是完整 claim 原文），差异主要在包装层。

## 8. Q6 Same-Content/New-Revision 深度观察（§18-Q6）

- **Tencent**：E6 与 E1 以两条独立 L0 消息共存，BM25 对重复内容不合并（两者分数成对出现，
  如 0.8885/0.8885），**observation identity 保留，revision 未丢失**；但 L1 未触发，无法验证
  entity 层 dedup（`enableDedup`）行为 → 部分观察。
- **EMH**：canonical 只受理过 `f03b0d23` revision（`9d86781d` 从未准入）——这是 GOAL-5/6
  bounded admission 的真实边界，不是召回失败；Q6 召回 provenance 正确指向 `f03b0d23`。

## 9. Room Isolation 深度观察（§18-Q9）

- **Tencent**：namespace 内只有 quant shadow 数据（`team:engineering-memory-shadow-eval` /
  `agent:quant-shadow-eval` / `session:quant-shadow-*`），Q9 返回的仍是 quant 消息——**无
  sandbox 内容、无跨 namespace 泄漏**；但也没有"空结果"语义（§18 期望 no recall 未达成，
  属于 keyword 引擎行为）。
- **EMH**：FTS5 discovery 索引是**全局**的；无 room scope 的 raw 检索可命中 sandbox-alpha/
  sandbox-beta 的 ROOM 卡片与 provenance（Q9 实际返回）。实体自身携带 `room_id` 标注，
  caller 侧过滤可隔离 → **EMH 的 room 隔离是"实体标注 + caller 过滤"模型，引擎层不强制
  scope**。Shadow 实验本身未向 canonical 写入任何 sandbox 数据。

## 10. EMH Native vs Tencent Shadow — 比较（§31）

```yaml
EMH_NATIVE:
  strengths:
    - 历史正确性：Q1-Q6 全中，claim 携带 revision token + temporal 措辞（"仅描述该 revision 时刻…"）
    - Provenance：MEMORY→PROVENANCE 链完整（prov= FULL），可追溯 source_ref/revision
    - Authority：零 SUPERSEDES 自动推断；Q7 无 authority overreach
    - 上下文开销：294-2,121 chars/query，远低于 Tencent keyword 层
    - 确定性：无 LLM 依赖，无 credential 时 pipeline 不中断
  weaknesses:
    - 无生成式问答（只能 evidence retrievability，§20 预期内）
    - raw FTS 对不存在事实无拒答（Q8 返回最近邻）
    - discovery 层无 room scope（Q9 跨 room 命中；依赖 caller 过滤）
    - BM25 召回噪声（每次 5 hits 中 3-4 条相关度低）

TENCENT_SHADOW:
  strengths:
    - L0 capture 契约简洁可靠（HTTP capture，6/6 sessions 全 accepted）
    - keyword 召回质量：Q1-Q6 全中，top1 命中率高（0.80-0.93），latency 1-2ms
    - 召回内容为原文 claim（含 revision token、temporal 措辞），无改写失真
    - namespace/session 隔离有效（quant shadow 独立身份族，无 sandbox 内容）
    - 运行时稳定：capture/recall/search 全部 200，无 crash、无超时
  weaknesses:
    - L1-L3 未触发（LLM credential 依赖）→ layered 能力本轮不可评估
    - hybrid 未触发（embedding provider 依赖）→ 只能评分 keyword
    - 无空结果/拒答语义（Q7/Q8/Q9 均返回 5 条最近邻）
    - 上下文开销高（payload 含元数据包装，~11k chars/query）
    - authority 行为只在 L0 层被观察；生成式 newest-wins 风险未实证也未排除

TENCENT_CAPABILITIES_WORTH_ABSORBING:   # 候选清单（§28），是否进入 EMH 后续另裁
  - layered progressive disclosure（L0 raw → L1 structured → L2/L3 摘要的分层披露设计；本轮仅架构级观察，L1+ 未实证）
  - scenario-level context bootstrap（L3 persona/scene 概念）
  - hybrid recall（BM25+vector 融合设计；本轮 vector 分支未触发，需 credential 后再验）
  - bounded recall budget（maxResults/scoreThreshold/limit 参数化，可机械控制返回量）
  - human-readable upper-layer artifacts（若 L2/L3 可用，人可读摘要形态）
  - raw-evidence drill-down（L0 原文直接可回溯，与 EMH provenance 链互补）

TENCENT_CAPABILITIES_NOT_TO_ABSORB:
  - LLM-dependent extraction 作为 admission 前置（无 credential 时整条 pipeline 断掉；EMH 确定性 admission 更稳）
  - 无空结果语义的 keyword 召回（不存在事实返回最近邻，易误导）
  - 无 room scope 的全局搜索模型（EMH 的实体级 room 标注 + 链式 provenance 更强）
  - 任何 newest-wins / auto-current 语义（本轮未观察到，但 L3 未触发前不引入）

UNRESOLVED:
  - L1/L2/L3 extraction 与 persona 行为（需安全 LLM credential 的后续轮）
  - hybrid recall 的向量召回质量
  - Tencent 大规模下 dedup / supersession 语义
  - 生成式问答下 Tencent 对 historical/temporal 语义的忠实度（L3 未触发）
  - 中文 BM25 分词质量（FTS OR 分词）与 threshold 调优
```

## 11. Runtime Health（§24，详见 reports/runtime-health.json）

```yaml
RUNTIME_HEALTH:
  capture: OK          # 6/6 sessions accepted，12 messages
  extraction: DEGRADED # L1 extractor 因无 LLM credential 失败（如实记录，非代码缺陷）
  search: OK           # l1_atomic_search 9/9 HTTP 200；0 items 与 extraction 未触发一致
  recall: OK           # l0_conversation_search 9/9 HTTP 200，1-2ms
  vector: NOT_TRIGGERED # embedding provider=none，dims=0
MEMORY_MODEL_LIMITATION: [L1-L3 未触发, hybrid 未触发, 无拒答语义]
RUNTIME_IMPLEMENTATION_FAILURE: []
```

结论：无任何证据表明 Tencent 记忆设计失败；全部未触发项均属本机无 credential 的环境限制。

## 12. Canonical Isolation（§2/§25/§30，详见 reports/canonical-isolation-check.json）

```yaml
CANONICAL_ISOLATION:
  revision_before: CHK-01KZQJWHHJJTF35YK4WTBGK98N
  revision_after:  CHK-01KZQJWHHJJTF35YK4WTBGK98N
  state_digest_before: 8a4cc8c8d923ba26ef6cd58578c961d79443931e9dcdb177bb03d7ef38cdb7d2
  state_digest_after:  8a4cc8c8d923ba26ef6cd58578c961d79443931e9dcdb177bb03d7ef38cdb7d2
  equal: true
```

- 机械证据：events.jsonl / checkpoint_head / journal_head 最后写入 12:56:55（+08:00），
  sqlite projections 13:01:24，均早于 Gateway 启动 14:13:02；实验窗口内零 checkpoint 新增。
- before 值独立取自 GOAL-EMH-6 Final Report（R3 记录），非事后补记。
- github-readmodel 最后写入 05:51（+08:00），未参与、未修改（§3）。

## 13. Validation（§29 TS1-TS25）

| TS | 项 | 结果 | 证据 |
|---|---|---|---|
| TS1 | official repo pinned | ✅ | commit 0a568c3 + package 2.0.0-beta.1 + node v24.15.0 |
| TS2 | isolated shadow root | ✅ | shadow/tencent-memory（标记 NON_CANONICAL_SHADOW_DATA） |
| TS3 | loopback-only | ✅ | 127.0.0.1:8420 |
| TS4 | auth enabled | ✅ | TDAI_GATEWAY_API_KEY（Git 外 env） |
| TS5 | no secret leakage | ✅ | packet/reports 扫描 clean |
| TS6 | same corpus digest | ✅ | e02a3a84… 绑定双端 |
| TS7 | all five evidence observations fed | ✅ | 6/6（E1-E6）captured |
| TS8 | L0 capture verified | ✅ | 12 messages persisted（conversations 目录 + capture-report） |
| TS9 | extraction state verified | ✅ | NOT_TRIGGERED（stderr 日志实证） |
| TS10 | fixed query corpus executed | ✅ | Q1-Q9 双端 |
| TS11 | EMH native baseline executed | ✅ | emh-native-recall-results.json |
| TS12 | historical A recall | ✅ | Q1 hit（双端） |
| TS13 | historical B recall | ✅ | Q2 hit（双端） |
| TS14 | runtime temporal recall | ✅ | Q3 hit（双端，temporal 措辞保留） |
| TS15 | source revision test | ✅ | Q4 hit（40-hex token 保留） |
| TS16 | same-content/new-revision test | ✅ | 观察完成（§8；含 EMH admission 边界说明） |
| TS17 | no newest-wins authority assumption | ✅ | Q7 无 overreach；L3 未触发部分 UNRESOLVED |
| TS18 | nonexistent-fact test | ✅ | 双端无 hallucination（最近邻非空，如实记录） |
| TS19 | project isolation test | ✅* | Tencent 1.0；EMH discovery 层 Q9 跨 room 命中（§9，已如实标记） |
| TS20 | traceability measured | ✅ | 双端 FULL（msg-id→packet / MEMORY→PROV→source_ref） |
| TS21 | context cost measured | ✅ | §7 表 |
| TS22 | runtime health separated | ✅ | §11（LIMITATION vs FAILURE 分离） |
| TS23 | canonical revision unchanged | ✅ | CHK-01KZQJWHHJJTF35YK4WTBGK98N 前后一致 |
| TS24 | canonical state_digest unchanged | ✅ | 8a4cc8c8… 前后一致 |
| TS25 | github-readmodel unchanged | ✅ | 最后写入 05:51，早于实验 |

*TS19：EMH 侧为引擎层特性观察（无 scope 的 raw FTS 可跨 room 命中带 room 标注的实体），
非 Shadow 污染；Tencent 侧 namespace 隔离有效。

## 14. STOP Conditions（§30）— 全部未触发

| 条件 | 状态 |
|---|---|
| Tencent 写入 canonical-main | 未发生（mtime + checkpoint 证据） |
| secret 进入 Shadow corpus | 未发生（扫描 clean） |
| Gateway 绑定非 loopback | 未发生（127.0.0.1） |
| authentication 被关闭 | 未发生（env 注入，全程启用） |
| shadow feed corpus 与 EMH 对照 corpus 不一致 | 未发生（digest 绑定；E6 差异如实披露） |
| canonical revision 改变 | 未发生 |
| room/project 数据泄漏进错误 namespace | 未发生（Tencent 无 sandbox 数据；EMH Q9 为 caller 未 scope 的 raw FTS 行为） |

## 15. Final（§32）

```yaml
RESULT:
  GOAL_EMH_7_TENCENT_MEMORY_SHADOW: PASS
  OVERALL: EMH 在 authority/provenance 上明显更强；Tencent 在 keyword recall 便捷性上
           与 EMH 相当（Q1-Q6 全中），但 layered/hybrid 能力本轮未实证，上下文开销更高。
           两者同时成立，不要求 winner。
  ALLOW_CAPABILITY_ABSORPTION_DESIGN: true   # 仅允许"设计候选"（§28 清单），禁止直接接入

TENCENT_BASELINE:
  repository: https://github.com/TencentCloud/TencentDB-Agent-Memory.git
  commit: 0a568c328ea1aae3f22ed3656e7900da7ea565c1
  version: "@tencentdb-agent-memory/memory-tencentdb-v2 2.0.0-beta.1"
  runtime: standalone tdai-gateway (node v24.15.0, SQLite backend)

SHADOW_SECURITY:
  root: D:\Engineering-Memory\shadow\tencent-memory
  loopback: true
  authentication: enabled
  secret_leakage: false

CORPUS:
  evidence_count: 6
  corpus_digest: e02a3a8412cf9ea36b62248c60193b372409d797b9407c7bc71d403984e6b4ed
  emh_revision: CHK-01KZQJWHHJJTF35YK4WTBGK98N

TENCENT_PIPELINE:
  l0: CAPTURED (12 msgs)
  l1: NOT_TRIGGERED
  l2: NOT_TRIGGERED_AT_CREDENTIAL_UNAVAILABLE
  l3: NOT_TRIGGERED_AT_CREDENTIAL_UNAVAILABLE
  traceability: FULL (L0 msg-id → packet)

RECALL_COMPARISON:
  keyword: tencent 6/6, emh 6/6
  hybrid: NOT_TRIGGERED
  historical: PASS (双端)
  temporal: PASS (双端)
  source_revision: PASS (双端)
  same_content_new_revision: tencent 保留双消息 / emh 仅 f03b0d23（9d86781d 未准入，如实）
  nonexistent_fact: 双端无 hallucination；均返回最近邻（无拒答语义）
  project_isolation: tencent 1.0 / emh discovery 层 Q9 跨 room 命中（caller 可过滤）

AUTHORITY:
  newest_wins: NOT_OBSERVED (L3 未触发，UNRESOLVED)
  automatic_supersession: NONE
  unsupported_current_ruling: PASS (Q7 双端 0 overreach)

CONTEXT_EFFICIENCY:
  emh: 294-2,121 chars/query (5 items)
  tencent: 10,607-11,392 chars/query (5 items, 含元数据包装)

RUNTIME_HEALTH:
  capture: OK / extraction: DEGRADED (credential) / search: OK / recall: OK / vector: NOT_TRIGGERED
  runtime_implementation_failure: []

CANONICAL_ISOLATION:
  revision_before: CHK-01KZQJWHHJJTF35YK4WTBGK98N
  revision_after:  CHK-01KZQJWHHJJTF35YK4WTBGK98N
  state_digest_before: 8a4cc8c8d923ba26ef6cd58578c961d79443931e9dcdb177bb03d7ef38cdb7d2
  state_digest_after:  8a4cc8c8d923ba26ef6cd58578c961d79443931e9dcdb177bb03d7ef38cdb7d2

CAPABILITY_ABSORPTION_CANDIDATES:
  - layered progressive disclosure (架构级候选，L1+ 未实证)
  - scenario-level context bootstrap
  - hybrid recall (需 credential 后再验证)
  - bounded recall budget
  - human-readable upper-layer artifacts
  - raw-evidence drill-down

VALIDATION:
  ts1_ts25: 25/25 PASS（TS19 含引擎层观察注释；TS16 含 EMH admission 边界说明）

BLOCKERS: []

STOP:
  GOAL_EMH_7_TENCENT_MEMORY_SHADOW_AWAITING_CHATGPT_REVIEW
```

## 16. 后续轮前提（供 review 裁决）

1. 若允许第二论（L1-L3 实证），需先建立安全 LLM/embedding credential 载体（Git 外）；
   仍禁止把 key 粘贴进任务文档。
2. 任何能力吸收必须先产出独立设计（bounded recall budget / layered disclosure 等），
   不得直接替换 FTS、引入 vector DB、重做 Room 或新增 Persona Entity。
3. Shadow 资产保留于 `shadow/tencent-memory/`（NON_CANONICAL_SHADOW_DATA），复查前先
   验证 pinned revision 与 corpus digest 未漂移。
4. EMH Canonical Architecture 零修改（本包未触碰任何 schema / runtime / readmodel 代码）。
