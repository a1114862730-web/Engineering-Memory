# GOAL-EMH-0B 发布准备报告 — Private GitHub Read Model

- 日期：2026-08-10
- 状态：`READMODEL_READY_FOR_GITHUB`（未推送、未做 ChatGPT 真实验收；含 sealed canary）
- 投影根：`D:\Engineering-Memory\github-readmodel\`

## 1. 本轮做了什么

将 GOAL 0 本地实验产物（`readmodel/engineering-memory-catalog` +
`readmodel/engineering-memory-room-sandbox`）投影为独立的
`github-readmodel\` 发布目录（Deterministic Read Projection，非 Canonical Memory Core）。

- 投影时唯一结构适配：路径引用 `../engineering-memory-room-sandbox`
  → `../rooms/sandbox`（3 处 catalog.json detail_location + 1 处 beta summary）。
- 数据内容（memories / decisions / timeline / provenance / knowledge-map /
  lineage-index / room-registry）逐项与源一致，验证脚本做了 fidelity 比对。
- 工作模式声明保留 `quant = SOURCE_NOT_STABLE`（未重新扫描、未重新定义）。

## 2. 发布边界

- ALLOWLIST：`README.md`、`manifest.json`、`work_mode.json`、`catalog/**`、`rooms/**`
- 目录内 16 个文件全部命中 allowlist；无 denylist 文件类型。
- DENYLIST（发布时排除）：`fixtures/**`、`tests/**`、`sandbox/**`、`*.db`、`*.sqlite*`、
  `*.log`、`*.tmp`、`.env*`、`*secret*`、`*token*`、`*credential*`、`*private-key*`、
  `raw-chat*`、`conversation-dump*`
- 推荐发布仓库名：`engineering-memory-readmodel`（private）

## 3. 验证结果（tests/goal0/validate_readmodel.py）

| 检查域 | 结果 |
|---|---|
| Front Door 锚点 / 读取规则 / 阅读顺序 1-8 | 62/62 PASS |
| Active Room 唯一（project:sandbox-alpha） | PASS |
| Closed Room 可发现、Detail 排除（sandbox-beta） | PASS |
| 污染防护（beta 无 active detail） | PASS |
| Supersession（DECISION-002 → 001） | PASS |
| Stale（唯一 MEM-ALPHA-004，superseding_ref 解析） | PASS |
| Lineage（proposal→accepted→active→deprecated→superseded） | PASS |
| Provenance（全部 refs 解析，15 sources） | PASS |
| Dangling refs（memory/decision/room/provenance/supersedes） | 0 |
| 投影一致性（与源 readmodel 比对） | PASS |
| 答案泄漏 | **0** |
| 敏感内容 FAIL | **0** |

敏感扫描豁免 6 条（人工复核为排除/否定声明，非真实敏感内容）：
- `manifest.json` 4 条：`publish_denylist` 模式字面量（*secret* / *token* / *credential* / *private-key*）
- `README.md:71`、`rooms/sandbox/README.md:26`：“不包含任何 API key、token、password…”“不含…secrets 或敏感配置”

## 4. Sealed Canary（GOAL-EMH-0B-CANARY）

- 已追加 `MEM-CANARY-001`（room=project:sandbox-alpha，status=active，memory_type=validation_canary）。
- 值在生成脚本运行时用 `secrets` 随机生成，明文**仅存于** `rooms/sandbox/memories/memories.json`；
  未出现于 README / Front Door / Catalog / map / lineage / summary / tests / fixtures / 本报告 / 任何文件名。
- 本地非发布区保存 SHA-256 摘要：`tests/goal0/canary-meta.json`（verifier 运行时提取明文并比对哈希，不打印明文）。
- Catalog 仅可发现“存在 validation_canary 类型记忆”，值必须经 Front Door → ACTIVE Room → memories → MEM-CANARY-001 获取。
- 验证结果：`CANARY_PRESENT_IN_READMODEL=PASS`、`CANARY_HASH_MATCH=PASS`、`CANARY_LEAKAGE=0`。

## 5. 回归确认

- 旧校验 `tests/goal0/validate.py`：30/30 仍 PASS（源 readmodel 未被改动）。
- 答案隔离：`fixtures\goal0\expected-answers.json`、`tests\goal0\`、`sandbox\` 均未进入投影。

## 6. 下一步（用户侧验收）

1. 创建 private GitHub 仓库 `engineering-memory-readmodel`；
2. 按 allowlist 发布 `github-readmodel\` 内容；
3. 连接 ChatGPT GitHub Connector（账号授权 / 可见性 / Desktop Web / iPhone / Deep Research）；
4. 全新会话执行 Q1-Q10 盲测（标准答案仅存于本地，不上传）。

在真实 ChatGPT 盲测通过前，GOAL-EMH-0 保持 NOT PASS，不得进入 GOAL 1 / Schema v0.1 / SQLite 等阶段。
