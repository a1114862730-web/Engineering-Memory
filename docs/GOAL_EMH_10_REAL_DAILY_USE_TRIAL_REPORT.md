# GOAL-EMH-10 — Real Daily-Use Operational Trial 最终报告

GOAL_ID: GOAL-EMH-10
TITLE: Engineering Memory Hub Real Daily-Use Operational Trial
PRODUCT_STAGE: V1_REAL_OPERATION
MODE: LARGE_CONTINUOUS_GOAL
日期: 2026-08-11

---

## RESULT

```
Final Ruling: PASS_WITH_V1X_OBSERVATIONS

EMH Console V1 在真实工程（quant-research-workbench）中完成了第一次
连续真实使用：Trial A-E 全部执行、CLOSED Room 隔离复验通过、1 条真实
记忆经人工 APPROVE 入库（含两次真实机器级拒绝）、Runtime 重启后新记忆
被消费、Resident Runtime（Task Scheduler 登录自启动 + 薄 Watchdog）
完成受控 crash recovery 且 canonical 零副作用。
修复 3 个真实缺陷（P1×2 + P2×1），全部带 targeted tests。
唯一未闭环项：Windows 真实登录自启动验收需用户本人执行一次重新登录
（WINDOWS_LOGON_E2E: AWAITING_USER_LOGON_ACCEPTANCE，未伪造 PASS）。
```

## BASELINE

- GOAL-EMH-9 验收基线：sequence=47；37 Console tests + 427 regression = **464 PASS**
- 本 Goal 结束时全量回归：**console 46 PASS + runtime 260 OK + ingestion 173 OK = 479**（含新增 targeted tests 15 个：RW×9 + PM×5 + UI 相关 1；未改写任何冻结测试语义）

## CANONICAL_BEFORE

- sequence=47，revision=`journal:8daf2fe4c05d…`（Trial A 时点）

## CANONICAL_AFTER

- sequence=49，revision=`journal:9b194e8e763d15f1954ead974f7227dfa42f33479ce34241eaf7db886c49eb00`
- state_digest=`da6252d2…`；rooms=4；entities: DECISION 2 / INCIDENT 1 / MEMORY 20 / PROMOTION 1 / PROVENANCE 17 / RELATION 4 / ROOM 4
- 增量仅来自 **1 次真实人工 APPROVE**（Trial C）；Resident 运行全过程零额外推进（见 CANONICAL_ZERO_SIDE_EFFECT）

## REAL_PROJECT

- D:\quant-research-workbench（**READ_ONLY**，未修改、未创建任何测试提交、未伪造工程事件）
- HEAD=f03b0d2（M2-4 Event Intelligence Architecture Repair-1，AWAITING_DELTA_ARCHITECTURE_RED_TEAM）
- 事实板：docs/project/CURRENT_ROUTE_STATUS.md（权威事实源）

## TRIAL A — 真实范围化召回

请求：EMH_RECALL_REQUEST_V1 `{"query": "继续量化项目", intent: CURRENT_CONTEXT, budget: 16000}`（执行 2 次，pack_1/pack_2，证据见 `console/run/goal10/trialA_pack_*.json`）

- 召回：**8 条记忆**（included.memories=8；decisions=0 / incidents=0 / constraints=0；excluded 全桶 0）
- Quant ground truth 对照（CURRENT_ROUTE_STATUS.md @ f03b0d2）：
  - **expected**：M2-4 当前路线状态（权威决策）、测试/环境纪律（README）、项目定位（PROJECT_POSITIONING）
  - **recalled**：8 条相关记忆（定位/数据政策/回测规则/测试纪律等），无 wrong_room、无 false
  - **MISSING**：M2-4 当前路线状态未入库（当时 canonical 无该决策）→ Trial C 由 C1 补入
  - **STALE 观察**：历史 observation A/B（GOAL-EMH-9 期间录入）以 FRESH 状态存在，其内容已被后续真实发展覆盖——recall 如实返回，但暴露"历史观察未随真实工程演进标记"的录入质量观察（V1X）
- **authority 边界确认**：EMH Recall 只代表 canonical 已入库事实；Quant repo ground truth 是外部权威。两者不一致时 EMH 如实呈现缺失而非臆测补齐。

## TRIAL B — 真实候选生成（4 个）

全部来自真实已提交工程事实（git committed evidence，intake_git），保存 source/revision/path/evidence：

| ID | 类型 | 内容 | 结局 |
|---|---|---|---|
| C1 | DECISION | M2-4 当前路线状态（CURRENT_ROUTE_STATUS.md @ f03b0d2） | **APPROVED**（Trial C） |
| C2 | DECISION | 同源文档另一事实 | 机器级 **DUPLICATE_SOURCE** |
| C3 | INCIDENT | Chrome 桥根因调查关闭（GOAL-QT-CHROME-…-1） | 机器级 **SECRET_BLOCKED**（文档含用户目录路径，fail-closed 正确） |
| C4 | EXPLICIT_REMEMBER | 测试与结构纪律（README @ f03b0d2） | **REJECTED**（too_operational_and_authority_source_copy） |

真实摩擦（记录为 FRICTION / V1X）：
1. **claim_domain 晚失败**：初投使用非枚举值（ROUTE_DECISION/ENGINEERING_EVENT/OPERATIONAL_DISCIPLINE），prepare 时 provenance_check P4 才拒绝。操作层修正为合法枚举（C1/C4→POLICY，C2/C3→INTERPRETATION）并重算 digest（`_goal10_fix_claim_domain.py`；candidates.jsonl 非 canonical、可重建）。
2. **项目根路径误报 SECRET_BLOCKED**（P1 缺陷，见 BUGS_FIXED）：文档自引用 `D:\quant-research-workbench` 命中绝对路径 secret 模式。

## TRIAL C — 人工审核（1 APPROVE + 1 REJECT + 2 机器级拒绝）

- **C1 APPROVED**：CLI 双重 digest 交互确认（candidate_digest + review_packet_digest）→ canonical commit：sequence 47→49；新增 MEMORY `MEM-038E8138HZFHN4HE1HCBKNNNGM` + PROV-1DWR0H2QTSWE0E1AVW9Z9T58ZQ + CHK-01KZR0HE48EQ6QVTD8KKKAAYSF
- **C4 REJECTED**：理由 = too_operational_and_authority_source_copy（README 纪律已隐含于既有记忆，且属操作指引而非持久决策）
- **C2 DUPLICATE_SOURCE**（机器）：与 C1 同源文档字节 identity，机器级重复裁决，禁止人工放行
- **C3 SECRET_BLOCKED**（机器）：`C:\Users\Administrator\…` 用户目录命中 HIGH_RISK_SECRET_PATTERNS，zero canonical append，hint 不可覆盖——**fail-closed 按设计工作**

## TRIAL D — Canonical Commit 后重启 Runtime 再召回

- 正式 `stop_emh_console.ps1` / `start_emh_console.ps1` 重启（新 Runtime 生命周期，非进程内缓存）
- 重启后 recall：**9 条记忆**（8 + 新 MEM-038E…），`NEW_MEMORY_CONSUMED: True`（证据 `trialD_pack_after_restart.json`）
- 证明：Approval → Canonical → 重启后 Recall 全链路真实生效

## TRIAL E — 历史 WHY 查询（只用 Canonical EMH）

- **WHY1**「为什么要求真实浏览器验收」（project:quant-research-workbench, intent=WHY）：召回 9 条记忆但**均不含浏览器验收证据** → `EVIDENCE_GAP: YES`（如实报告，禁止用 repo/外部知识补齐——遵守"canonical 不足即缺"纪律）
- **WHY2**「为什么 canonical 状态用 SQLite projection」（project:sandbox-alpha, intent=WHY）：机制完整验证：included.decisions=1（Decision B ACTIVE）+ historical: stale 1 / superseded 2 / relations 3（SUPERSEDES 链）/ provenance 2——历史 WHY 深度链路真实工作（证据 `trialE_WHY1/WHY2.json`）

## ROOM_SCOPE_EVIDENCE（§11 CLOSED Room 隔离）

- scope.rooms = GLOBAL + project:quant-research-workbench ACTIVE
- sandbox-alpha / sandbox-beta CLOSED Detail **未进入 included**（仅 discoverable_closed_rooms summary 可见）
- `CLOSED_DETAIL_LEAKED_INTO_INCLUDED: False`；wrong_project 泄漏 0

## CANDIDATE_METRICS

```
detected=4  prepared=4  approved=1  rejected=1
duplicate=1  secret_blocked=1  insufficient_evidence=0
CANDIDATE_NOISE: C4 判定为噪声（too_operational + 权威源副本）——人工拒绝生效
（另有 Goal 前 3 条 APPROVED 历史候选：数据源政策/回测规则/项目定位，真实证据）
```

## RECALL_METRICS

```
queries=6（Trial A×2 + D×1 + E×2 + ROOM_SCOPE×1）
correct=8 条相关记忆（Trial A；无 wrong_room、无 false）
missing=1（M2-4 路线状态——Trial A 时未入库；C1 已补）
stale=0（excluded.stale 全 0）
wrong_room=0  authority_violation=0  evidence_gap=1（WHY1，如实上报）
```

## FRICTION（§23 增补后）

```
manual_runtime_start_actions: BEFORE=1（每次使用需手工 start）/ AFTER=0（登录自启动）
runtime_startup_attention_required: BEFORE=true / AFTER=false
console_open_actions: 1（浏览器访问；resident 不自动打开浏览器）
recall_actions: 6 次查询 × ~3 动作（写脚本/运行/读包）≈ 18（CLI 层摩擦）
candidate_review_actions: intake 4 + claim_domain 修正 1 + prepare 4 + approve 1 + reject 1 = 11
canonical_commit_actions: 1（approve，双重 digest 确认）
why_query_actions: 2 × 3 = 6
unnecessary_actions: claim_domain 修正 1 + C1 重跑 1 = 2
值得自动化（V1X）: intake 时提前校验 claim_domain；recall CLI 单命令化
必须保留人工: APPROVE 双重 digest 确认（禁止 auto-approve）
```

## CANONICAL_INVARIANTS

- Journal = Canonical Event Truth；checkpoint digest = canonical revision（全程 health `sqlite=CURRENT_AT_CHECKPOINT`, `fts=CURRENT_AT_PROJECTION`）
- 语义纪律验证（Trial E WHY2）：SUPERSEDES 仅经显式 Canonical Relation；newest≠current 判定正确（Decision A SUPERSEDED 未污染 ACTIVE 决策）
- Resident 运行（自动启动/watchdog/crash recovery 全程）canonical **零写副作用**（见 RESIDENT_RUNTIME.CANONICAL_ZERO_SIDE_EFFECT）

## SECURITY

- 全程 loopback only：server 绑定 127.0.0.1（进程级验证 LocalAddress=127.0.0.1）；无 0.0.0.0/LAN/公网
- write token + Origin/CSRF 等价校验未放松；token 仅存 run/write_token（Git 外、不进日志/报告/候选）
- SECRET_BLOCKED fail-closed 两次真实验证（C3 用户目录 + PM 测试套）
- Resident 任务以 InteractiveToken + LeastPrivilege 注册；watchdog 无任何业务权限（不修改 canonical/候选/房间）

## BUGS_FOUND / BUGS_FIXED

| # | 级别 | 缺陷 | 修复 | 验证 |
|---|---|---|---|---|
| B1 | P1 | 项目根绝对路径（D:\quant-research-workbench）误报 SECRET_BLOCKED，真实权威文档无法摄入 | `ingestion/sensitivity.py` 新增 `mask_known_project_paths`；`pipeline.py`/`write_loop.py` 注入 project_roots（**未放松边界**：用户目录/UNC/其他盘符仍阻断） | tests/ingestion/test_project_path_masking.py（PM1-PM5） |
| B2 | P1 | Resident watchdog `restart_runtime` 捕获输出管道 → server 孙进程继承管道写端 → EOF 永不发生 → watchdog 挂起、backoff 失效 | 改 stdout/stderr=DEVNULL（start 脚本自身写文件日志） | test_RW9_restart_no_pipe_capture + 真实 crash recovery |
| B3 | P2 | Console UI 主内容未居中（.page 缺 margin:auto），宽屏右侧大片空白 | `styles.css` `.page { max-width:1200px; margin:0 auto }` | 浏览器实测左右留白对称（210px=210px）+ 截图 |
| B4 | P2 | candidate intake 的 claim_domain 晚失败（prepare 才报错） | 操作层修正脚本 + 记入 V1X_CANDIDATES（不扩建设计） | 修正后 4/4 候选完成 prepare |

## RESIDENT_RUNTIME（§16-§28 增补交付）

```
mechanism: WINDOWS_TASK_SCHEDULER（非 Windows Service，§16.3）
registration: PASS（EMH-Console-Autostart + EMH-Console-Watchdog，XML 导入，/F 可重装）
login_autostart: PASS（注册 + 静态/运行态检查；真实重登验收见 WINDOWS_LOGON_E2E）
hidden_runtime: PASS（-WindowStyle Hidden；不自动打开浏览器 auto_open_browser=false）
watchdog: PASS（薄健康守护：消费 /api/health；HEALTHY no-op / RESTARTED / SKIPPED_BACKOFF / RESTART_FAILED 全路径真实发生）
crash_recovery: PASS（见 WATCHDOG_E2E）
loopback_only: PASS（127.0.0.1:8787，S1 测试 + 进程级绑定验证）
duplicate_start_protection: PASS（start 脚本端口占用复用 + 计划任务 MultipleInstancesPolicy=IgnoreNew）
uninstall_reversibility: PASS（真实执行：任务删除、状态文件清除、canonical 数据字节完好、服务不受影响；可重装）
canonical_zero_side_effect: ZERO（全程 sequence=49 不变；无 approval 不推进 journal/新增 MEMORY/SUPERSEDES）
```

新增文件：`console/install_emh_autostart.ps1`、`console/uninstall_emh_autostart.ps1`、`console/emh_runtime_watchdog.ps1`、`console/console_runtime/resident.py`、`tests/console/test_resident_watchdog.py`（RW1-RW9）

## WINDOWS_LOGON_E2E

```
status: AWAITING_USER_LOGON_ACCEPTANCE（施工环境无法自行 logout/restart，不伪造 PASS）
已完成的注册与静态/运行态检查：
  - 任务 EMH-Console-Autostart：LogonTrigger + UserId=曾滔\Administrator +
    InteractiveToken + LeastPrivilege + Hidden + start_emh_console.ps1 -NoBrowser
  - 任务 EMH-Console-Watchdog：TimeTrigger + Repetition PT5M + ExecutionTimeLimit PT5M
  - 绑定验证：127.0.0.1:8787（无 LAN/公网）

用户执行一次真实重登后按以下清单验收：
  1. 注销/重启 Windows 后重新登录（不要手工运行 start 脚本）
  2. 打开 http://127.0.0.1:8787 → 页面可访问
  3. PowerShell: (Invoke-RestMethod http://127.0.0.1:8787/api/health).canonical
     → sequence 应为 49（若期间无新审批）
  4. 可选：PowerShell 运行 python console\console_runtime\resident.py --console-dir console
     → 输出 WATCHDOG_ACTION=healthy
```

## WATCHDOG_E2E（真实 crash recovery 记录）

```
17:20:08  server 30076 由 Task Scheduler watchdog 自动重启启动（RESTARTED rc=0）
17:20:50  SKIPPED_BACKOFF 45s（backoff 拒绝快速重启）
17:25:05  SKIPPED_BACKOFF 300s
17:28:43  SKIPPED_BACKOFF 517s（schtasks /Run 手动触发同样被拒）
17:30:05  SKIPPED_BACKOFF 600s（backoff 边界）
17:31:29  RESTARTED rc=0 → server 22588 恢复，Health PASS
恢复前后 canonical: sequence=49 / revision=journal:9b194e8e… 完全一致（ZERO 副作用）
backoff 连续 4 次正确拒绝快速重启循环（bounded retry 实证）
```

## MANUAL_START_ACTIONS_BEFORE / AFTER

```
MANUAL_START_ACTIONS_BEFORE: 1（每天/每次使用手工 start_emh_console.ps1）
MANUAL_START_ACTIONS_AFTER: 0（Windows 登录自动存在；用户不需要启动 EMH）
```

## V1X_CANDIDATES（不施工，仅记录）

1. CLI intake 提前校验 claim_domain（prepare 前失败，减少一次无用 prepare + 修正动作）
2. recall CLI 单命令化（当前脚本式调用 3 动作/次）
3. 历史 observation 的时效标记（FRESH 语义的工程演进提示）
4. Windows Service 评估前置条件：出现"用户未登录也必须运行"的真实需求

## DAILY_USE_ASSESSMENT（产品判断 A-H 摘要）

- A. 真实召回是否满足工程上下文？**部分满足**：8 条相关记忆 + 1 条新路线决策入库后 9 条；决策/约束类仍稀疏（decisions=0）
- B. 候选是否真实有价值？**是**（M2-4 路线状态被批准入库，这是本次最重要的真实记忆）
- C. 机器级拒绝是否正确？**是**（DUPLICATE_SOURCE 字节级；SECRET_BLOCKED fail-closed）
- D. 人工审核是否必要且可行？**必要**（C4 被人工正确拒绝）；CLI 双重 digest 确认可行但摩擦存在
- E. WHY 查询是否可用？**机制可用**（WHY2 完整链路）；**证据不足如实上报**（WHY1 EVIDENCE_GAP）——诚实性符合产品纪律
- F. Room 隔离是否可靠？**是**（无泄漏）
- G. 常态化运行是否成立？**是**（登录自启动 + watchdog 自动恢复 + 零副作用）
- H. 是否 Ready for continued daily use？**是，PASS_WITH_V1X_OBSERVATIONS**

## KNOWN_LIMITATIONS

1. WINDOWS_LOGON_E2E 待用户真实重登验收（本报告不伪造 PASS）
2. 决策型记忆稀疏：真实工程的主要决策流（红色评审、架构裁决）尚未系统入库——依赖持续真实使用
3. 历史 observation 时效语义待 V1X（无 supersede 机制触发时 FRESH 可能误导）
4. watchdog 恢复窗口：backoff 10min + 周期 5min → 最长约 15min 自愈（防循环优先，可接受）

## FILES_CREATED

- console/console_runtime/resident.py（watchdog 核心，可测试）
- console/emh_runtime_watchdog.ps1、console/install_emh_autostart.ps1、console/uninstall_emh_autostart.ps1
- tests/console/test_resident_watchdog.py（RW1-RW9）
- tests/ingestion/test_project_path_masking.py（PM1-PM5）
- console/run/goal10/*.json（Trial A/D/E 证据）、console/run/browser_acceptance/goal10_ui_centered_*.png
- console/run/_goal10_*.py（操作层脚本，可重建）

## FILES_MODIFIED

- ingestion/sensitivity.py、ingestion/pipeline.py、console/console_runtime/write_loop.py（P1 路径掩蔽）
- console/ui/src/styles.css（P2 居中）
- console/ui/dist/（重建产物）

---

**停止点**: GOAL_EMH_10_REAL_DAILY_USE_OPERATIONAL_TRIAL_AWAITING_CHATGPT_REVIEW
（附 RESIDENT_RUNTIME 全套字段回报，见会话最终回报）
