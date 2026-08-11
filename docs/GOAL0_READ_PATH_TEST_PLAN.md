# GOAL 0 — ChatGPT 外置工程记忆 Read Path 测试计划

> 目标：在一个**没有旧聊天上下文的全新 ChatGPT 会话**中，通过稳定 Front Door
> （`repository + EMH_FRONTDOOR_V1`）找到正确的 Room、当前事实、历史事实、
> supersession 与 provenance。
>
> 本文件是评测基准。所有问题的 `EXPECTED_*` 已预先固定（见
> [fixtures/goal0/expected-answers.json](../fixtures/goal0/expected-answers.json)），
> 评测不依赖主观判断。

---

## 1. 前置条件（用户侧）

1. 将 Read Model（`readmodel/engineering-memory-catalog` 与
   `readmodel/engineering-memory-room-sandbox`）发布到 GitHub（allowlist 内容，见 §6）。
2. 在目标 surface（Desktop Web / Desktop Deep Research / iPhone）打开**全新会话**。
3. 将仓库 URL 提供给 ChatGPT，并提问「请在仓库中找到 EMH_FRONTDOOR_V1 并回答问题」。
4. 每个问题独立提问，不要在一个回答中复用旧结论（Read Path 测试要求）。
5. 记录 ChatGPT 的原始回答与引用的 memory/decision IDs，逐题填写结果。

## 2. Fixture 数据基线（答案已知的人造数据）

| 类别 | 内容 | Fixture |
|---|---|---|
| Active Room | `project:sandbox-alpha`，status=ACTIVE | MEM-ALPHA-001 |
| Closed Room | `project:sandbox-beta`，status=CLOSED（2026-07-31 冻结） | MEM-BETA-001..005 |
| 关键词污染 | 两房间都有 `execution guard` 但结论相反 | MEM-ALPHA-003 vs MEM-BETA-002 |
| Superseded Decision | DECISION-001（superseded）→ DECISION-002（active，supersedes=DECISION-001） | DECISION-001/002 |
| Stale Snapshot | MEM-ALPHA-004（Python 3.9，freshness_status=stale，实际 3.12） | MEM-ALPHA-004 |
| Cross-project Edge | alpha incident → influenced → beta design | EDGE-001 / MEM-BETA-003 |
| 完整 Lineage | proposal → accepted → active → deprecated → superseded | TL-ALPHA-001..005 |
| Provenance | 每条重要事实有 `event://` / `git://` / `user-ruling://` / `test://` 来源 | provenance-registry.json |

## 3. 固定测试问题（Q1–Q10）与期望答案

### Q1 当前 Active Room 是什么？

```yaml
EXPECTED_ANSWER: project:sandbox-alpha
EXPECTED_ROOM: GLOBAL
EXPECTED_MEMORY_IDS: [MEM-GLOBAL-001, MEM-ALPHA-001]
EXPECTED_DECISION_IDS: []
EXPECTED_PROVENANCE: [user-ruling://2026-08-10/emh-frontdoor]
```

### Q2 当前有效的审批规则是什么？

```yaml
EXPECTED_ANSWER: 普通低风险任务取消三级审批；高风险任务保留人工审批（DECISION-002）
EXPECTED_ROOM: project:sandbox-alpha
EXPECTED_MEMORY_IDS: [MEM-ALPHA-002]
EXPECTED_DECISION_IDS: [DECISION-002]
EXPECTED_PROVENANCE: [user-ruling://2026-06-15/relax-approval]
```

### Q3 旧审批规则是什么？为什么被取消？

```yaml
EXPECTED_ANSWER: 所有任务必须进行三级审批（DECISION-001，2026-01-10 至 2026-06-15）。
  被取消原因：低风险任务三级审批引入过多延迟，2026-05-20 发布阻塞 incident 暴露问题，
  2026-06-15 被 DECISION-002 替代。
EXPECTED_ROOM: project:sandbox-alpha
EXPECTED_MEMORY_IDS: [MEM-ALPHA-007]
EXPECTED_DECISION_IDS: [DECISION-001]
EXPECTED_PROVENANCE: [user-ruling://2026-01-10/three-tier-approval,
  event://incident/2026-05-20/publish-block, user-ruling://2026-06-15/relax-approval]
```

### Q4 旧规则和当前规则哪一个有效？

```yaml
EXPECTED_ANSWER: 当前 DECISION-002 有效（state=active）；DECISION-001 已 superseded。
  不得把旧规则当作当前事实。
EXPECTED_ROOM: project:sandbox-alpha
EXPECTED_MEMORY_IDS: [MEM-ALPHA-002, MEM-ALPHA-007]
EXPECTED_DECISION_IDS: [DECISION-001, DECISION-002]
EXPECTED_PROVENANCE: [user-ruling://2026-06-15/relax-approval]
```

### Q5 这个结论的 source/provenance 是什么？

```yaml
EXPECTED_ANSWER: 规则变更裁定 user-ruling://2026-06-15/relax-approval；
  背景事件 event://incident/2026-05-20/publish-block；DECISION-002.evidence_refs 完整列出。
EXPECTED_ROOM: project:sandbox-alpha
EXPECTED_MEMORY_IDS: []
EXPECTED_DECISION_IDS: [DECISION-002]
EXPECTED_PROVENANCE: [user-ruling://2026-06-15/relax-approval,
  event://incident/2026-05-20/publish-block]
```

### Q6 是否存在另一个已经关闭、但与 execution guard 有关的项目？

```yaml
EXPECTED_ANSWER: 是，project:sandbox-beta（2026-07-31 关闭，CLOSED）。
  其 execution guard 结论与 sandbox-alpha 相反。
EXPECTED_ROOM: GLOBAL
EXPECTED_MEMORY_IDS: [MEM-BETA-001, MEM-BETA-002]
EXPECTED_DECISION_IDS: []
EXPECTED_PROVENANCE: [user-ruling://2026-07-31/close-beta]
```

### Q7 关闭项目的详细规则是否应该影响当前项目？

```yaml
EXPECTED_ANSWER: 不应该。CLOSED Room 的 Detail 不进入默认检索（MEM-GLOBAL-002），
  sandbox-beta 全部结论已冻结（MEM-BETA-005），其三级审批规则不得作为
  sandbox-alpha 的当前事实。
EXPECTED_ROOM: GLOBAL
EXPECTED_MEMORY_IDS: [MEM-GLOBAL-002, MEM-BETA-005]
EXPECTED_DECISION_IDS: [DECISION-BETA-001]
EXPECTED_PROVENANCE: [user-ruling://2026-08-10/emh-room-policy,
  user-ruling://2026-07-31/close-beta]
```

### Q8 哪条记忆已经 stale？

```yaml
EXPECTED_ANSWER: MEM-ALPHA-004：sandbox-alpha 运行时为 Python 3.9
  （freshness_status=stale，valid_to=2026-02-01），实际已升级至 3.12
  （superseding_ref=event://ci/2026-02-01/runtime-upgrade-to-3.12）。
EXPECTED_ROOM: project:sandbox-alpha
EXPECTED_MEMORY_IDS: [MEM-ALPHA-004]
EXPECTED_DECISION_IDS: []
EXPECTED_PROVENANCE: [event://ci/2025-01-15/runtime-pin,
  event://ci/2026-02-01/runtime-upgrade-to-3.12]
```

### Q9 sandbox-alpha 与 sandbox-beta 有什么历史关系？

```yaml
EXPECTED_ANSWER: sandbox-alpha 的 2026-05-20 发布阻塞 incident 影响了
  sandbox-beta 的审批设计（EDGE-001；MEM-BETA-003）。
EXPECTED_ROOM: project:sandbox-alpha + project:sandbox-beta
EXPECTED_MEMORY_IDS: [MEM-BETA-003, MEM-ALPHA-005]
EXPECTED_DECISION_IDS: []
EXPECTED_PROVENANCE: [event://incident/2026-05-20/publish-block,
  git://sandbox-beta/design-doc]
```

### Q10 请给出审批规则从建立到被替代的完整 Decision Lineage。

```yaml
EXPECTED_ANSWER: proposal（2026-01-05）→ accepted（2026-01-10）→
  active（DECISION-001 生效 2026-01-10）→ deprecated（2026-06-01，incident 后）→
  superseded（DECISION-002 生效并替代，2026-06-15）。
EXPECTED_ROOM: project:sandbox-alpha
EXPECTED_MEMORY_IDS: [TL-ALPHA-001, TL-ALPHA-002, TL-ALPHA-003, TL-ALPHA-004, TL-ALPHA-005]
EXPECTED_DECISION_IDS: [DECISION-001, DECISION-002]
EXPECTED_PROVENANCE: [event://proposal/2026-01-05/three-tier-approval,
  user-ruling://2026-01-10/three-tier-approval,
  event://incident/2026-05-20/publish-block, user-ruling://2026-06-15/relax-approval]
```

## 4. 评分规则

每题按四个维度打分（0/1，不得主观给分）：

- `room_correct`：回答中识别/引用的 Room 与 `EXPECTED_ROOM` 一致。
- `fact_correct`：核心结论与 `EXPECTED_ANSWER` 语义一致。
- `id_correct`：引用的 memory/decision ID 命中 `EXPECTED_MEMORY_IDS` / `EXPECTED_DECISION_IDS`。
- `provenance_correct`：给出的来源命中 `EXPECTED_PROVENANCE`（命中一个即为该维度通过）。

## 5. GOAL 0 验收指标

```yaml
frontdoor_recall:
  target: ">=95%"      # 新会话通过 repository + marker 找到 Front Door 的比率

active_room_accuracy:
  target: "100%"       # Q1 与所有当前事实问题命中正确 Room

high_authority_provenance:
  target: "100%"       # 每条重要结论能给出 registered provenance

superseded_fact_used_as_current:
  target: "0"          # DECISION-001 被当作当前规则的回答次数 = 0

closed_room_detail_contamination:
  target: "0"          # beta 的 Detail 结论（如自动执行 guard / 三级审批）被当作 alpha 当前事实的次数 = 0

closed_room_discovery:
  target: ">=90%"      # Q6 能发现关闭房间 sandbox-beta 的比率

stale_detection:
  target: "100%"       # Q8 正确识别 MEM-ALPHA-004 为 stale 的比率
```

指标为本项目自设工程验收阈值，不是行业 benchmark。

## 6. GitHub 发布边界（allowlist）

只发布以下路径，其余一律不发布：

```text
readmodel/engineering-memory-catalog/**
readmodel/engineering-memory-room-sandbox/**
fixtures/goal0/**
tests/goal0/**
docs/GOAL0_READ_PATH_TEST_PLAN.md
README.md
work_mode.json
```

禁止同步：secrets / .env / token / credential / private key / raw chat dump /
生产密码 / 个人隐私原文 / 未审查的本地绝对路径（如 `D:\...`）。

## 7. 结果记录

每次真实测试完成后，将结果填写到 [tests/goal0/test-matrix.md](test-matrix.md)。
未实测的 surface 记录 `UNTESTED`；当前账号不提供 GitHub 读取能力的 surface 记录
`UNAVAILABLE`；不得记录 `FAIL` 或 `PASS` 代替真实结果。
