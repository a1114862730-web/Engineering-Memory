# GOAL-EMH-9 Final Report — Engineering Memory Console & Interaction Runtime V1

- 施工窗口：2026-08-11（C1–C7 连续施工，浏览器验收 + 中文界面 + 缺陷修复）
- 目标：将既有 EMH（Journal/Projection/FTS/Read Model）推进为可长期日常使用的本地产品——
  Local Console（React/Vite/TS + FastAPI）、Interaction Runtime、Memory Write Loop、
  Recall/Context Pack 读取层、Recall Inspector、CLI（emh）、安全（loopback/token/CSRF/secret 扫描）、
  真实 Quant 工程证据双链 E2E、摩擦压缩（GOAL-6 的 23 manual steps → ≤6 用户动作）
- 冻结项遵守：`D:\Engineering-Memory` 不 git init；`github-readmodel` READ_ONLY；
  `D:\quant-research-workbench` READ_ONLY；frozen Canonical 语义零修改
  （Journal authority、Schema v0.1、Room/Provenance/Temporal 语义、Sensitivity rules、
  Approval binding、ingestion dedup 只认 source_content_hash 不比较 claim）

```yaml
RESULT:
  GOAL_EMH_9_ENGINEERING_MEMORY_CONSOLE_V1: COMPLETE
  FINAL_STATUS: GOAL_EMH_9_ENGINEERING_MEMORY_CONSOLE_V1_AWAITING_CHATGPT_REVIEW
  OVERALL: |
    V1 全链路交付并验收：Local Console（9 页面中文 UI）+ Interaction Runtime
    （Write Loop 五态机 + Recall 三层 Context Pack + Candidate Store）+ HTTP API
    （读零副作用 / 写带 token+Origin+三重 binding）+ 安全（loopback-only / 64hex token /
    CSRF origin 校验 / secret 扫描零命中）+ 启停脚本。
    新测试 37 项（C10+R14+S13）全绿 + 既有回归 427/427 全绿（共 464 项）。
    真实 Quant 双链 E2E：写链 sequence 41→45（2 个真实候选 APPROVED，各 2 events），
    浏览器验收再 approve 1 个真实候选 45→47；读链 query_alias 解析 + Context Pack
    included=8 + WHY provenance + 读链零副作用。
    摩擦测量：完整写入 6 个用户动作（≤6 达标），Recall 查询 3 个动作。
    中文界面验收：全站中文渲染，SQLite/FTS 健康状态显示缺陷已修复（契约兼容）。
  BOUNDARIES: ALL_RESPECTED（详见下文「边界遵守」）
```

## 1. Baseline 审计

- **既有资产**：`canonical-main/`（Journal `events.jsonl` + Checkpoints + SQLite Projection +
  FTS5 Discovery + readmodel-candidate）、`ingestion/` 管线（adapters/sensitivity/room/
  normalizer/dedup/receipt）、`runtime/`（engine/checkpoint/journal/sqlite_projection/
  fts5_discovery/readmodel_builder）、`readmodel/generated-v0.1`（catalog+rooms）、
  `schema/v0.1`（9 个 JSON Schema）、既有测试 `tests/`（goal0/ingestion/runtime/schema）。
- **环境**：Python（pytest 9.1.1、fastapi/uvicorn 可用）、Node 前端工具链（vite 5.4.21、react 18）。
- **测试基线**：既有 427 项测试用 `python -m unittest tests.goal0.* tests.ingestion.* tests.runtime.* tests.schema.*`
  全部通过（100.6s）。注：`unittest discover -s tests` 会把 `tests/ingestion` 解析成 `ingestion` 包
  导致 ModuleNotFoundError；`pytest tests/` 存在包内导入冲突——正确运行方式为模块路径列表。

## 2. 交付架构（console/）

```
console/
├── console_runtime/            # Interaction Runtime（后端）
│   ├── api.py                  #   FastAPI 工厂：读端点零副作用、写端点带安全中间件
│   ├── write_loop.py           #   Write Loop：五态机 + 三重 binding approve + canonical commit
│   ├── recall.py               #   RecallEngine：L1 Bootstrap / L2 FTS / L3 Deep History + Why Excluded
│   ├── candidate_store.py      #   Candidate JSONL（append-only，passive 不触碰 Journal）
│   ├── canonical.py            #   CanonicalSession（只读会话）
│   ├── health.py               #   System Health 组装（全 read-only）
│   ├── projects.py             #   机械白名单 query_alias 解析（多义 -> ProjectResolutionError）
│   ├── security.py             #   loopback_only / token load_or_create / verify_origin / verify_token
│   ├── paths.py                #   env 覆盖：EMH_RUN_DIR / EMH_CANONICAL_ROOT / EMH_READMODEL_DIR
│   └── server.py               #   服务入口（强制 loopback；pid 文件；日志；serve ui/dist）
├── ui/                         # Local Console 前端（React + Vite + TS，hash 路由）
│   └── src/
│       ├── App.tsx             #   布局 + 9 项中文导航 + 设置（token）弹窗
│       ├── api.ts / types.ts   #   API 客户端（token 自动携带）/ 契约类型（兼容 health 双形态）
│       ├── components.tsx      #   状态中文映射徽章 / card / KV / healthText 兼容
│       └── pages/              #   总览 / 收件箱 / 记忆浏览 / 决策 / 时间线 /
│                               #   回忆检视 / 摄入跟踪 / 项目与房间 / 系统健康
├── start_emh_console.ps1       # 启动：端口复用检查 → 隐藏窗口启动 → health 等待 → 浏览器
├── stop_emh_console.ps1        # 停止：pid 文件 + 端口归属二次确认
└── run/                        # 运行时：write_token / console.pid / console.log / 候选与截图
```

### 2.1 Candidate 状态机（Write Loop）

```
DETECTED --prepare--> PREPARED --review 校验--> READY_FOR_REVIEW
READY_FOR_REVIEW --approve(三重 binding)--> APPROVED（canonical commit：PROVENANCE + MEMORY events）
READY_FOR_REVIEW --reject--> REJECTED
binding 失效（candidate_digest / review_packet_digest 不匹配）--> STALE
prepare 失败（sensitivity / dedup / 校验）--> FAILED
_PREPARE_ALLOWED_FROM = (DETECTED, FAILED, STALE)
```

- **Approve 三重 binding**：请求体携带 `candidate_id`（路由）+ `candidate_digest` +
  `review_packet_digest`，三者与 Store 记录逐一比对，任一不符 → STALE，零 append。
- **P0 不变量（passive ≠ canonical write）**：Candidate 进入 Inbox 后 Journal bytes /
  event sequence / state_digest 完全不变，直到用户 Approve。C5 测试显式验证
  （approve 前 `journal_head.json` 无变化；approve 后 `last_event_sequence` 精确推进）。
- **dedup 冻结语义**：`ingestion/dedup.py` 只认 `source_content_hash` 字节 identity、
  不比较 claim；同文件二次 prepare（即使新 ingestion_id）→ DUPLICATE_SOURCE →
  WriteLoop 如实转 FAILED（zero append）。不可修改（GOAL-EMH-3/4 冻结），测试以独立
  source 文件隔离。

### 2.2 Recall 分层（Recall Inspector）

- **L1 Bootstrap**：恒含 decisions/constraints（当前项目 + GLOBAL 房间）；
- **L2 FTS relevant**：FTS5 discovery 信号（trigram tokenizer **AND 语义**——查询的所有
  3-gram 必须出现在文档中，即查询必须是命中 claim 的精确子串）；
- **L3 Deep History**：仅 WHY / HISTORY / EVIDENCE 意图载入 stale/superseded 历史 +
  provenance（`_l3_history` 遍历 bug 已修复：内层 `for entity in bucket`）；
- **excluded 桶**：仅在 FTS 命中实体时填充（Stale/Superseded/Closed Room Detail/
  Wrong Project/Budget 截断），每桶带 Why Excluded 解释；
- **Scope 规则**：GLOBAL/ALWAYS + 当前项目 ACTIVE Room；`PROJECT_QUERY_ALIASES`
  机械白名单（quant/量化、sandbox/alpha），多义 → `ProjectResolutionError`；
- **CLOSED room**：detail 不进 FTS scope（不可见，仅 discoverable summary）；
- **读链零副作用**：recall 不写 Journal / 不写 sqlite / 不写 candidates.jsonl（E2E 断言
  sequence 与 revision 不变）。

## 3. 安全（C5）

| 控制 | 实现 | 验证 |
|---|---|---|
| loopback | `--host` 拒绝 0.0.0.0/LAN；默认 127.0.0.1 | S1 拒绝外部 Origin 写 |
| Write Token | 64 hex，`console/run/write_token`（启动时 load_or_create 复用），仅 `X-EMH-Write-Token` 头 | S2 无 token / 错 token 401 |
| CSRF | Origin 校验 `^https?://(127.0.0.1\|localhost)(:\d+)?$` | S3 伪造 Origin 403 |
| Secret 扫描 | token 永不进日志/候选/报告/API 响应 | S4 全链断言零命中 |
| 写锁 | single-writer（JournalEngine） | 回归 C5 |

## 4. 测试（共 464 项全绿）

- **新测试 37 项**（`tests/console/`，pytest）：C1–C10（Write Loop 五态机、P0 不变量、
  STALE binding、dedup 如实 FAILED、canonical 推进、journal_head 验证）+ R1–R14
  （Recall 分层、scope、alias 多义、excluded 桶、historical 分桶、CLOSED 可见性、
  深历史、读零副作用）+ S1–S13（安全）。
- **既有回归 427 项**：`python -m unittest tests.goal0.* tests.ingestion.* tests.runtime.* tests.schema.*`
  全部通过（100.6s）。
- **关键测试修复模式**（conftest）：9 个独立 source 文件（dedup 冻结语义）、
  build_world 后保存 head 快照并 close eng（single-writer 锁）、
  `Fts5DiscoveryIndex.rebuild()`（fixture 世界 FTS health=EMPTY）、
  R1 多义用 monkeypatch 补白名单别名、查询词必须是命中 claim 的精确子串（FTS AND 语义）。

## 5. 真实 Quant 双链 E2E（C6，e2e_quant_write.py，幂等）

**写链**：2 个真实候选全链（PROJECT_POSITIONING.md → RUNTIME_OBSERVATION；
BACKTEST_RULES.md → DECISION）：intake（DETECTED）→ prepare（READY_FOR_REVIEW，
review_packet 含 sensitivity/admission/authority 提议）→ approve（三重 binding）→
canonical commit（每候选 2 events：PROVENANCE + MEMORY）→ sequence 41→45；
sqlite 断言 `CURRENT_AT_CHECKPOINT`、fts 断言 `CURRENT_AT_PROJECTION`（memory_id 出现在
refs 与投影）。

**读链**：recall "继续量化项目" → `query_alias` 解析 `project:quant-research-workbench`、
scope rooms 正确（GLOBAL + quant 项目房间）、7 memories included（含两条新批记忆）、
WHY drilldown + provenance 返回、读链零副作用（sequence 不变）。

**浏览器验收补充写链**：真实 Chrome 中 approve DATA_SOURCE_POLICY.md 候选
（CAND-01KZQYJNS32R0ARMHRQQNN7012）→ sequence 45→47（MEMORY 18→19、
PROVENANCE 15→16），Canonical Commit 区块展示 revision/checkpoint/memory/provenance/events=2。

## 6. 浏览器验收 + 摩擦测量（C7）

- **完整写入动作数：6**（点击设置 → 粘贴 token → 保存 → 点击收件箱 → 点击候选 → 点击批准）
  —— 任务卡要求 ≤6，达标（GOAL-6 的 23 manual steps 压缩完成）。
- **Recall 查询动作数：3**（点击回忆检视 → 输入查询 → 点击执行回忆）。
- 截图 11 张：`console/run/browser_acceptance/`（step1_settings … step6_health 英文验收 +
  zh1_overview … zh5_other 中文复验）。
- 浏览器验收发现并修复的缺陷：**SQLite/FTS 健康状态恒显示 "—"**（后端返回字符串
  `CURRENT_AT_CHECKPOINT`/`CURRENT_AT_PROJECTION`，前端类型声明为对象 `{health}`）。
  修复：`types.ts` 双形态兼容 + `components.healthText()` + Overview/Health 使用；
  复验确认显示真实状态（总览原文、健康页中文徽章"与检查点一致/与投影一致"）。

## 7. 中文界面（用户追加需求，已交付）

- 全站 9 页面 + 导航 + 设置弹窗 + 组件中文；状态徽章中文映射（原契约值保留于 title 提示）；
  筛选下拉中文 label（value 保持 API 契约值）；Ingestion trace 链节中文。
- 修复 CSS 细节：`.stat-label` 移除 `text-transform: uppercase`（"SQLite 投影" 不再被大写化）。
- 领域数据值（DECISION、APPROVED、EMH_CONTEXT_PACK_V1 等协议名）保持英文以对齐 API 契约。

## 8. 启停脚本（§47）

- `start_emh_console.ps1`：端口占用检查（已有实例复用）→ 隐藏窗口
  `python -m console_runtime.server --port`（相对导入要求模块方式启动）→ health 轮询 30s →
  输出 token/pid/sequence → 可选打开浏览器。
- `stop_emh_console.ps1`：pid 文件 + 端口归属二次确认后停止。
- 闭环验证：stop（pid=32992）→ start（pid=27276，sequence=45 就绪）通过；
  当前服务运行中（pid=34572，sequence=47）。

## 9. 边界遵守

- `D:\Engineering-Memory` 未 git init（零 .git）。
- `github-readmodel` 零写入（只读引用，读模型输出到 `readmodel/generated-v0.1`）。
- `D:\quant-research-workbench` 零写入（仅以 file adapter 只读摄入证据；source_ref 保留原路径）。
- frozen Canonical 语义零修改：Journal 为唯一事实源（Console 写链走 append 契约）；
  Schema v0.1 / Room / Provenance / Temporal / Sensitivity / Approval binding 未改；
  dedup 只认 source_content_hash 未改。
- P0 不变量：Inbox passive 期间 Journal bytes/sequence/state_digest 不变（C5 断言）。

## 10. 已知观察与限制

- 服务为长驻进程：代码修复后必须重启才生效（C6 曾遇 500——进程加载修复前旧代码）。
- `pytest tests/` 与 `unittest discover` 在既有测试布局上不可用，正确方式是模块路径列表
  （已在 §1 记录，Final Report 附带）。
- 浏览器自动化在 hash 路由 SPA 上偶发坐标漂移（工具层问题，脚本驱动 DOM 稳定；页面本身
  控制台 0 error/warn）。
- 前端契约注释：health 双形态兼容为防御性修复，后端保持字符串形态（S 测试固定）。

```yaml
FINAL:
  status: GOAL_EMH_9_ENGINEERING_MEMORY_CONSOLE_V1_AWAITING_CHATGPT_REVIEW
  canonical: { revision: "journal:8daf2fe4c05d494ab1dc4dfb1054bc845ea279e59abfb50fd4e14f06deff99a7",
               sequence: 47, sqlite: CURRENT_AT_CHECKPOINT, fts: CURRENT_AT_PROJECTION }
  candidates: { total: 3, approved: 3 }   # 浏览器 approve 1 + E2E 2
  tests: { new: 37, regression: 427, total: 464, all_green: true }
  friction: { full_write: "6 actions (≤6)", recall: "3 actions" }
  ui: { language: "zh-CN 全站", pages: 9, screenshots: "console/run/browser_acceptance/ (11)" }
  stop_at: GOAL_EMH_9_ENGINEERING_MEMORY_CONSOLE_V1_AWAITING_CHATGPT_REVIEW
```
