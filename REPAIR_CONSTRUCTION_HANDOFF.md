# REPAIR_CONSTRUCTION_HANDOFF — TASK-EMH-CONFIRMED-TRUST-BOUNDARY-REPAIR-1

> ## ⚠️ 当前结论以 Correction-2 入口为准
>
> 本文件的第 1–11 章是**建立轮 + Correction-1 的历史事实**，保留不改。
> 它记录的终态（`881489f` / `d67238e` / `200d1a53` 三种身份、`hidden_room_count`
> 权限取舍、"豁免没有信任坏投影"等结论）**已被替代**。
>
> **当前终态与结论请看：**
> `.repair/correction2/pkg/00_ENTRY/REPAIR_CONSTRUCTION_HANDOFF.md` §12
> —— 它是本包**唯一**的当前入口，包含身份收口的机械证据、IR-C1-F01..F06 的根因与
> 证明、`FRICTION_FEEDBACK` 与 `UNRESOLVED` 清单。两处冲突时以 §12 为准。
>
> 终态源码身份：`7adc15fef49afc250c5eb4796f99a89d26ac450f`（tree
> `3c06e578ceeee8ab7f95369df2631837f05ec798`）。

> **本文件是本轮施工的唯一入口交付物。** 结构化账本、可重跑驱动、原始测试输出作为依赖随之提供。
> **施工者不给自己签发独立 PASS。** 最终变更范围仍须走独立复核。

```yaml
TASK:                          TASK-EMH-CONFIRMED-TRUST-BOUNDARY-REPAIR-1
PROJECT:                       project:engineering-memory
EXECUTOR:                      DeepSeek / CONSTRUCTOR
BASELINE_AUTHORITY:            dc0c34d25f94520224e165473fdad53cb4d28574 (master, actual HEAD at start)
REPAIR_WORKTREE:               D:\Engineering-Memory-wt-repair-1
REPAIR_BRANCH:                 repair/confirmed-trust-boundary-1
BASELINE_DRIFT_AT_START:       NONE (every target file byte-identical to the audit commit)
MAINLINE_INTEGRATION:          NOT_AUTHORIZED_BY_THIS_CARD  -> NONE
PRODUCTION_RUNTIME_CHANGE:     NONE
LIVE_CANONICAL_CANDIDATE_CHANGE: NONE
FORMAL_EMH_BUSINESS_WRITE:     NONE
SHARED_GIT_CONFIG_OR_INDEX_LOCK_REPAIR: NONE
PUSH_RELEASE:                  NONE
ORIGINAL_AUDIT_WORKTREE_CLEANUP: NONE
INDEPENDENT_REVIEW:            required after construction; not replaced by self-review
```

---

## 1. 三十秒摘要

- **阶段 A 完成并已提交**：`SECRET_SENSITIVITY_COVERAGE` 根因族（W-01 = IDCHAIN-003）关闭。
  15/15 已证实凭据形态**在首次持久化之前**被拦，真实落盘扫描 **0 泄漏**，合法工程文本 **0 误伤**，
  **5/5 产品负向变异被抓住**。
- **阶段 B1/B2/B3 完成并已提交**：读门（RC-13/RC-17）、readmodel 就绪证明（RC-26/RC-25）、
  Room 可见性（RC-34）。读路径回归 **187 passed**，B2 矩阵 **8/8**，B3 矩阵 **15/15**。
- **阶段 C 未落地**：修复已实现并**独立证明有效**，但因需要同步改造一个既有测试夹具，
  我在其引发反复失败后**主动停止**，把改动封存为补丁（`.repair/stageC/IR-RT-04-A_backup_gate.patch`），
  树保持全绿。**这是本轮最重要的未完成项。**
- **阶段 D 未开始**（时间/预算耗尽），如实登记，不伪装。
- **一个未收口的回归信号**：`tests/console` 全量运行中出现 1 个失败，尚未定位到具体用例（见 §6）。

**三个提交**：`17b272d`（A）、`60110f0`（B1+B2）、`a1244ba`（B3）。

---

## 2. 精确源码身份

| 项 | 值 |
|---|---|
| 基线 commit | `dc0c34d25f94520224e165473fdad53cb4d28574` |
| 施工分支 | `repair/confirmed-trust-boundary-1` |
| 提交 | `17b272d` → `60110f0` → `a1244ba` |
| 与审计 commit 的差异 | 21 文件 / +2464 −9 |
| 未 merge / 未 push | 是 |

### 2.1 产品源码改动（按阶段）

| 文件 | 阶段 | 改动性质 |
|---|---|---|
| `runtime/readmodel_builder.py` | A | 共享规则集：**前 8 条索引不变**，新增形态**只追加**；新增 `_pattern_containing()` 与 UNC/本地路径语义句柄 |
| `tests/ingestion/test_secret_sensitivity_coverage.py` | A | 新增：断言**产品谓词**，含合法负向对照 |
| `tests/ingestion/secret_coverage_mutation.py` | A | 新增：产品负向变异驱动（5 臂） |
| `console/console_runtime/canonical.py` | B1 | 新增 `read_gate()` / `require_current_projection()` / `CanonicalProjectionStaleError`（稳定码 `CANONICAL_PROJECTION_NOT_CURRENT`） |
| `console/console_runtime/recall.py` | B1 | 在 recall 入口强制读门 |
| `console/console_runtime/orchestrator.py` | B1 | 在 `_context`、inspect(relations/authority)、`project_discover` 强制读门 |
| `console/console_runtime/api.py` | B1 | 10 个读端点强制读门 |
| `console/console_runtime/readmodel_artifact.py` | B2 | 新增：制品存在性/非空/逐文件 SHA-256/manifest 自绑定，四维分别报告 |
| `console/console_runtime/health.py` | B2 | `readmodel_health` 不再把自报 READY 当就绪 |
| `console/console_runtime/recall.py` | B3 | `_scope_block` 尊重 `catalog_discoverable` / `summary_readable` |
| `tests/console/test_read_generation_gate.py` | B1 | 新增：读门回归（4 例） |

**未触碰**：Journal 权威语义、事件 schema、历史内容、Actor Registry、认证架构、正式 Gateway/Tunnel、计划任务、共享 Git 元数据、`index.lock`。

---

## 3. 阶段 A：凭据零落盘根因族（P0）

**根因定位**：`ingestion/sensitivity.py` 的 `classify()`、`_secret_diagnostic()`、
`classify_structured_source()` **全部消费同一个** `HIGH_RISK_SECRET_PATTERNS`
（定义于 `runtime/readmodel_builder.py`）。因此这是**单一共享根因点**——修复只在此处扩展，
不在各 receipt 入口分别贴规则（与独立复核"合并一个修复根因族"的裁决一致）。

**修前失败 → 修后通过**（`.repair/stageA/PRE_failure.json` / `POST_fixed.json`）

| 观测 | 修前 | 修后 |
|---|---|---|
| 策略漏过（15 例中） | **10** | **0** |
| 真实落盘泄漏（candidate store + journal 字节扫描） | **10** | **0** |
| 合法负向对照误伤 | 0 | **0** |

- 修前漏过的 10 例：`JWT_bare`、`github_pat`、`github_fine_grained`、`gitlab_pat`、`slack_bot`、
  `stripe_live`、`google_api`、`npm_token`、`aws_secret_assign`、`db_url_with_password`。
- 与独立复核的数字**精确吻合**（10 接受 / 5 拒绝）。

**过程中发现并修掉的两处真实缺口**（不是补正则能覆盖的）：
1. **dict key 左侧绕过**：结构化扫描把 dict 的 key 单独当字符串检查，此时 key 不含 `=`，
   既不匹配赋值规则也匹配不到其它形态 → 新增"凭据键名单独出现"规则。
2. **`secret_access_key` 类复合键名**：下划线是词字符，`\b<prefix>*secret` 的写法**实测无效**，
   改为显式列出复合键名。

**两次自我纠错（如实登记）**：
- 第一版在列表**中间插入**新规则，把 UNC 规则索引从 7 挪到 12，导致 4 个既有测试失败
  （测试硬编码索引）。修正为**只追加**，并把"索引稳定性"写成回归测试。
- "凭据键名"规则第一版把 `api_key=\nabcdefghijklmnop`（字面两字符转义）误判为 secret，
  触发既有语义测试。修正为只认可"引号或字母数字开头的值"。

**产品负向变异（`MUTATIONS_CAUGHT`，5/5）**：分别移除 `jwt`、`github_pat_`、`xox*` 分段、
复合键赋值、DSN scheme 五条规则，回归测试**每一次都失败**——证明测试依赖产品谓词，
而不是自证。

**残余缺口**：当前 15 例是**回归样本，不是完整安全证明**。有限字符串匹配不等于识别任意真实秘密；
高熵但合法的 digest/ID 不在规则集内（由合法负向对照保护）。**发现真实凭据暴露需单独的受控处置**，
本卡未授权。

---

## 4. 阶段 B：读到的事实与声称的身份相符

### 4.1 B1 共用读门（RC-13 / RC-17）

**机制**：`engine` 由 Journal 全量重放建立内存态，SQLite 投影是**另一条链**，
由 ingestion 管道在 approve 之后推进。`CanonicalSession.open()` 过去**只打开、不比对代次**，
于是"旧投影实体 + engine 最新 revision/state_digest"被打包返回。

**修复**：`read_gate()` 四态判定 + `require_current_projection()` fail-closed。
强制点**只限读入口**（recall / project_context / inspect / project_discover / API 读端点）；
**写路径、health、lag 报告路径刻意不动**——它们本来就需要看到落后状态。

**三世界实测（真实读入口）**

| 世界 | 造法 | gate | recall | 结论 |
|---|---|---|---|---|
| W1 同代 | 合法写入后读 | `OK` | `OK` | **合法路径必须成功** ✅ |
| W2 下游失败落后 | 在 `SQLiteProjection._apply_transaction` 注入失败 → journal 30 / projection 28 | `STALE_PROJECTION` | `ERROR` / `CANONICAL_PROJECTION_NOT_CURRENT` | fail-closed ✅ |
| W3 投影内容被改 | 改写投影实体**并同步重算 entity_digest** | `PROJECTION_INTEGRITY_FAILED` | `ERROR` / 同上 | fail-closed ✅ |

W3 特意同步重算 digest，以便证明**内容级证明**（而非序列比对）才是抓住它的那一层。

**设计取舍（写进代码注释）**：只比对序列 + 内容证明（带按文件身份缓存），
不逐实体校验、不做隐式 rebuild、不获取 writer lock、不重试。
**残余缺口**：`-wal` 中未 checkpoint 的帧不在内容证明范围内。

### 4.1.1 成本与一次语义收缩（主线正在做延迟，必须量化）

读门的内容证明会被主线延迟目标直接感受到，因此我实测并优化：

| 世界规模 | `verify()`（含全表聚合） | `read_gate()` 冷 | `read_gate()` 热 |
|---|---|---|---|
| 78 实体 | 9.8 ms | 10.3 ms | **0.1 ms** |
| 228 实体 | 29.3 ms | 30.4 ms | **0.1 ms** |
| 828 实体 | 112.3 ms | 111.3 ms | **0.1 ms** |

两处修正：

1. **缓存键去掉 journal 序列**。原键含 `engine_seq`，导致 journal 每前进一次就
   作废一次证明；而证明只依赖**投影文件本身**。改后写入之后的连续读全部命中缓存。
2. **每读做逐行证明、全表聚合移出热路径**。新增
   `SQLiteProjection.verify_rows()`：逐行校验 `canonical_json` 可解析、
   `entity_digest` 与内容一致、实体内部 id 与行一致、`updated_sequence` 未越界。
   828 实体由 112 ms 降到 **58 ms**，并保持抓住"行被改写"的能力。

**⚠️ 语义收缩（已写入代码注释，供独立复核）**：逐行证明**抓不住"整行缺失或多余"**
——那需要聚合 `state_digest` 比较，已保留在 `_aggregate_attestation()` 与
health/verify 路径，**不进读热路径**。因此本门的覆盖是
**"代次一致 + 每行内容可信"**，**不是**"行集合完备"。

### 4.2 B2 readmodel 就绪证明（RC-26 / RC-25）

**机制**：`readmodel_health()` 过去只看 `manifest.json` 与 `catalog.json` 是否存在 +
`build_status` 是否**自报** READY。删掉其余文件只留两份最小 JSON，制品仍被判就绪。

**修复**：新增 `readmodel_artifact.py`，四维分别判定（存在性 / 非空 / 逐文件 SHA-256 /
manifest `output_digest` 自绑定），任一不成立即降级为 `INCOMPLETE_ARTIFACT`。

**矩阵实测 8/8 正确**

| 用例 | 结果 |
|---|---|
| 健康制品 | `OK` ✅（合法输入必须通过） |
| **合法 0 字节文件（空世界知识图）** | **`OK`** ✅ —— 见下"假阳性修正" |
| 只留两份最小 JSON（复核者用例） | `INCOMPLETE_ARTIFACT` |
| 删一个声明文件 | `INCOMPLETE_ARTIFACT` |
| 把一个文件截断（哈希不再相符） | `INCOMPLETE_ARTIFACT`（**content** 维度命中） |
| 改内容但不改声明哈希 | `INCOMPLETE_ARTIFACT`（content 维度命中） |
| 改清单条目、`output_digest` 失绑 | `INCOMPLETE_ARTIFACT`（content 维度命中） |
| 改清单条目**并重绑** digest | `INCOMPLETE_ARTIFACT`（content 维度命中，**证明内容校验确实会触发**） |
| revision 漂移 | `STALE`（不是 OK） |

**矩阵 9/9 正确。**

#### 4.2.1 一次真实假阳性（我自己抓到的，已修）

第一版的完备性规则把**任何 0 字节声明文件**当作"截断"阻断。但产品自己的
state genesis 路径会为**空的 synthetic 世界**合法地生成 0 字节的
`catalog/knowledge-map.jsonl` —— 结果我这条规则**误拒了产品自己生成的合法制品**，
`tests/console/test_setup_phase3.py` **29 个用例**报 `synthetic state health is not ready`。

判断：**截断**的正确信号是**哈希不符**（已在 content 维度），不是"是否为空"。
修正后 0 字节只作为信息项 `empty_files` 报告，`test_setup_phase3` **100 passed**，
且 B2 矩阵新增的"合法空文件 = OK"对照通过。

> 这条值得独立复核者注意：**保护过度与保护不足同样是缺陷**，
> 而它是由既有测试套件抓出来的，不是我事后想到的。

### 4.3 B3 Room 可见性（RC-34）

**机制**：`_scope_block` **只按 status** 决定是否可发现，完全忽略
`catalog_discoverable` / `summary_readable`。

**修复**：区分"授权范围内"与"仅可发现"；显式不可发现 → **连 room_id 都不返回**；
可发现但 `summary_readable=false` → 不回传 title；新增 `hidden_room_count`
（报告"有隐藏发生"而**不泄漏隐藏了谁**）。**保留**公开 CLOSED 与跨项目公开 CLOSED 的既有发现语义。

**矩阵实测 15/15 通过**：同项目/跨项目 × 公开/隐藏 × CLOSED/ARCHIVED × 可发现但不可摘要。

**过程中的一处自我纠错**：B3 驱动器最初直接向 canonical 追加房间而**不推进投影**，
结果被 B1 的新读门正确拦下（`CANONICAL_PROJECTION_NOT_CURRENT`）。**是驱动器错，不是门错**；
改为追加后绑定投影，矩阵随即全绿。这同时是读门的一次真实正向验证。

### 4.4 一次只有全量套件才抓得到的真实缺陷（`6b2a73b`）

**现象**：`tests/mcp/test_relation_gateway.py::test_checkpoint_failure_retry_heals_without_duplicate_relation_event`
报 `assert 'ERROR' == 'COMMITTED_CHECKPOINTED'`。

**根因（是我的过度应用）**：读门被放在 `_context()` 里，而 `_context()` **同时被读侧和
写侧调用**。于是：

- **relation commit 的 checkpoint 续跑**：该用例故意注入一次 checkpoint 失败，产生
  "journal 已前进、投影落后"的状态，**随后由重试去修复它**。但重试要先取上下文，
  而取上下文时读门因"投影落后"拒绝——**变成"因为要修，所以不许修"**。
- **`health()` 同样被拒**：它的职责恰恰是**报告**落后状态。

**修法**：`_context(project_id, *, require_current=True)`；`memory_work`、`relation_work`
与 `health` 传 `False`；**所有读入口保持强制**。

**为什么值得单独记一笔**：当时我跑的定向子集（读门 4 例 + 读路径 272 例 + rollout 40 例）
**全绿**，只有 console+mcp 全量才把它打出来。
这直接说明任务卡要求"官方全量运行前完成测试域清单"是有代价依据的——
**定向绿灯不等于没坏**。

---

## 5. 阶段 C：格式操作备份门与真实兼容（**已落地**）

### 5.1 修复已实现并**独立证明有效**

`tools/state_commitment_rollout.py` 的 `_backup_manifest()` 过去只能证明
**"所列文件符合它自己声明的哈希"**——独立复核已证实：无关文件、甚至 **live Journal 自身**
都能满足它，随后格式操作照常执行（新增观察 `IR-RT-04-A`，P1）。

新增 `_assert_recoverable_backup()`，四维分别判定：
`physical_separation`（不得位于 live canonical root 内，也不得是其中文件的同一底层文件）、
`minimal_asset_set`（journal 段 + 两个 head 指针 + checkpoint 记录）、
`baseline_correspondence`（备份自身的序/修订必须等于声明基线）、
`restore_verification`（在临时空白根中**实际打开备份**并核对状态）。

**独立证明（不依赖任何测试）**

| 攻击面 | 结果 |
|---|---|
| 只给无关文件 | `REJECTED: BACKUP_MINIMAL_ASSET_SET_INCOMPLETE` ✅ |
| **拿 live Journal 自身当备份** | `REJECTED: BACKUP_INSIDE_LIVE_CANONICAL_ROOT` ✅ |

### 5.2 落地过程（三次迭代，含两次我自己的错误）

启用该门后，`tests/console/test_fastpath_rollout.py` 的 4 个既有用例失败——
因为它们的备份夹具**只列了一个 asset（仅 journal 字节）**，既无 head 指针也无真实备份目录，
**在恢复意义上从来就不是一个备份**。也就是说：**仓库里原本不存在"完整备份"的样例**。

落地需要三处判断，其中两处我第一次做错了：

1. **夹具升级为真实完备备份**（journal 段 + 两个 head 指针 + checkpoint 记录，复制到
   canonical 之外）。第一次我把 drift 用例声明的基线也改成"漂移值"，等于**改了测试意图**，
   被 `BACKUP_MANIFEST_BASELINE_MISMATCH` 暴露；已回退。
2. **基线对的语义**：恢复性证明比对的是「备份字节 vs manifest 自己的声明」，
   **不是** vs 调用方期望——后者是 `_backup_manifest` 既有的另一道门。
3. **顺序（关键）**：可恢复性只在**本次调用真的会追加**时才要求。
   精确重复执行（`action=NO_CHANGE`，不追加任何字节）**不应被要求提供恢复点**——
   既有的 canary / crash-resume 用例正是拿"最初那次操作的备份"去重放。
   因此校验点从"进入 execute 时"移到 `journal_append_required` 已知之后。

**取舍理由（任务卡明文）**：不得为过测试放松 fail-closed。三处修正都不放松门，
而是把门放到语义正确的位置。

### 5.3 阶段 C 判定矩阵（真实 `execute()` 入口，5/5）

| 用例 | 期望 | 实测 |
|---|---|---|
| A 完备、物理分离的备份 | 操作**放行** | `PROCEEDED` ✅ |
| B 只给无关文件 | **拒绝** | `REFUSED: BACKUP_MINIMAL_ASSET_SET_INCOMPLETE` ✅ |
| C **拿 live Journal 自身当备份** | **拒绝** | `REFUSED: BACKUP_INSIDE_LIVE_CANONICAL_ROOT` ✅ |
| D 声明的基线与备份字节矛盾 | **拒绝** | `REFUSED: BACKUP_SEQUENCE_MISMATCH` ✅ |
| E 精确重复（不追加） | **放行且不要求恢复点** | `PROCEEDED`，`reason=NOT_REQUIRED_NO_MUTATION` ✅ |

> 驱动器最初用 `run_operation()`，而它会**重新生成 manifest**、把攻击性 manifest 覆盖掉——
> 那是**驱动器的错**，改用 `execute()` 直接调用后 B/C 才如实被拒。

### 5.4 真实旧/新兼容测试：**已完成**（`0d9e639`）

任务卡要求用**真实独立旧模块**替换假装 old-binary 的测试。已落地
`tests/console/test_format_compatibility_real.py`：用 `git archive` 从
**格式引入提交的父提交**机械导出旧模块树，作为**独立子进程**运行。

**覆盖矩阵 5/5 通过**

| 用例 | 结果 |
|---|---|
| 引入前的旧 reader 读 **v0.1** | 打开成功 ✅ |
| 引入前的旧 reader 读 **mixed v0.2** | **读写皆拒绝**，且拒绝前后**事实文件字节不变** ✅ |
| 当前 reader 读 mixed | 打开成功 ✅ |
| 当前 reader 读 v0.1 | 打开成功 ✅ |
| 当前 writer **写 v0.1** | 成功追加（合同：新读旧、新写旧） ✅ |

**同时替换了那个同义反复**（`test_v02_store_remains_an_explicit_old_binary_fail_closed_boundary`）：
它过去在 `pytest.raises` 里抛自己构造的异常、对产品零断言。现在断言产品事实，
并且我用**产品变异**证明它有判别力——把格式操作标记的事件版本从 0.2 改成 0.1，
该测试**变红**而对照通过（`MUTATION_CAUGHT`）。

#### 5.4.1 一个推翻我自己期望的发现

我原以为"父提交的旧程序"会拒绝 mixed 存储（审计阶段确实观察到 `d74593b7` 拒绝）。
实测发现：**父提交的 `EVENT_TYPES` 已经包含 `STATE_COMMITMENT`**——它属于"认识新事件"
的版本，因此它能读写 mixed 存储是**正确行为**，不是缺陷。

兼容边界由**已知的格式引入提交**机械定义：

```
e8c77a7  feat(runtime): trial v0.2 Journal-bound state commitments
         （同一提交把 COMMITMENT_EVENT 加入 runtime/envelope.py 的 EVENT_TYPES）
```

**该提交之前的版本**才是不认识新事件、必须 fail-closed 的"旧程序"。
本轮的测试按这个定义取版本，而不是按 HEAD~1 取——后者会给出**错误的期望**。

> 这一条对主线有直接影响：**"旧二进制写入 round trip"这个验收条件，
> 其失败范围比原报告描述的窄**——不是"所有旧版本都不行"，而是"格式引入之前的版本不行"。
> 原报告的 `RT-03` 定级依据应据此收窄（已在本文件 §10 与 §12 登记）。

---

## 6. 未完成项与残余缺口（不隐瞒）

| # | 项 | 状态 | 说明 |
|---|---|---|---|
| 1 | ~~`tests/console` 全量运行出现 1 个失败（未定位）~~ | **已定位并修复** | 用例为 `tests/console/test_candidate_health.py::test_readmodel_health_requires_manifest_revision_convergence`。它断言"只含 manifest.json + catalog.json 的空壳制品 = OK"，正属 RC-26 修复范围内的**被修复行为**；夹具已改为构造**真实完备制品**，测试原意图（revision 收敛）保留。已提交 `73a1a1c`。**全量 console 复跑结果见 §6.1。** |
| 2 | ~~阶段 C 备份门落地~~ | **已完成并落地** | `75fb641`。见 §5：门已实现且矩阵 5/5；夹具升级为**真实完备备份**；可恢复性证明**只在真的会追加时**要求。 |
| 3 | ~~真实旧/新兼容测试替换~~ | **已完成** | `0d9e639`。见 §5.4：真实旧模块子进程矩阵 5/5；同义反复的断言已被替换，并由**产品变异**证明有判别力。**且发现原报告的 `RT-03` 定级依据范围过宽**——认识新事件的版本不受影响。 |
| 4 | 阶段 D（QUIESCENCE 作用域、本地/远程信任契约） | **部分完成** | D1 RT-01 已落地（`08210fd`）；D2 IDCHAIN-001/002 已评估（`30004c8`），作为待人类裁决点（§11）；**RT-02 完整 Windows 停机路径仍未端到端验证** |
| 5 | 官方全量套件 | **未运行** | 分域运行；任务卡未要求全量 |
| 6 | `test_projection_copy_cost` 的 `CAND-COPY` 失败 | **未处理（有意）** | 任务卡要求先找原合同再决定修测试还是实现；未擅自改断言。见 §12 |
| 7 | B1 内容证明的语义收缩 | **已量化并登记** | 见 §4.1.1 与 §12：逐行证明抓"行被改写"，**抓不住"整行缺失/多余"**（后者保留在 health/verify 路径） |
| 8 | 阶段 A 的 15 例只是回归样本 | 残余缺口 | 不是完整安全证明 |
| 9 | ~~读门被过度应用到写路径与 health~~ | **已修复** | `6b2a73b`。见 §4.4：**这是全量套件才抓出来的真实缺陷**，定向子集当时全绿 |

### 6.1 分域回归

**冻结代码后的一次完整运行（修复 `6b2a73b` 之前）**

| 域 | 结果 |
|---|---|
| `tests/console` | **1073 passed / 1 failed / 11 skipped**（失败=§12 的 `CAND-COPY`，按卡暂缓） |
| `tests/mcp` + `tests/contracts` + `tests/goal_ledger` + `tests/goal0` | **282 passed / 1 failed** → 那 1 个是 `test_relation_gateway` 的真实缺陷，已由 `6b2a73b` 修复 |
| `tests/ingestion` + `tests/runtime` | **606 passed + 96 subtests**，0 failed |

**修复后的最终运行（`6b2a73b` 之后，代码冻结）**

| 域 | 结果 |
|---|---|
| `tests/console` + `tests/mcp` + `tests/contracts` + `tests/goal_ledger` + `tests/goal0` | **1361 passed / 1 failed / 11 skipped**（12 分 03 秒） |
| `tests/ingestion` + `tests/runtime` | **606 passed + 96 subtests / 0 failed** |

> **唯一失败** = `tests/console/test_projection_copy_cost.py::test_store_all_isolation_filters_and_persistent_identity`
> —— 即 §12 中**按任务卡要求有意暂缓**的那一个（先找原合同，再决定修测试还是修实现）。
> **除它之外全绿。** 施工者不把这当作独立 PASS；原始日志见 `.repair/FINAL2_all.txt`、`.repair/FINAL2_ing.txt`。

**定向子集（用于定位，不用于结论）**

| 子集 | 结果 |
|---|---|
| setup/genesis（假阳性修复后） | **100 passed** |
| rollout + commitment + 真实兼容矩阵 | **40 passed** |
| 读路径 + projection | **272 passed** |
| readmodel + health | **159 passed** |
| A 域 secret/readmodel | **80 passed + 36 subtests** |

> 上述运行各自落盘，命令可原样复跑。**施工者不把这些自跑结果当作独立 PASS。**
>
> ⚠️ 两次**不可信的中途运行**已作废并登记（`console_FINAL.txt`、
> `reg_console3.txt`）：它们是在我**编辑产品代码的过程中**跑的。
> **只认冻结代码后的运行。**

---

## 7. 每条修复保护的不变量、影响入口、最小性

| 修复 | 保护的不变量 | 影响入口 | 替代方案与为何不选 | 最小性 |
|---|---|---|---|---|
| A 规则集扩展 | secret 不得进入 candidate/canonical | 所有经共享 sensitivity 的写入 + readmodel publish gate | 在各 receipt 入口分别加规则：**放弃**，会造成同一根因多实现、必然漏 | 单点扩展 + 只追加，不改判定流程 |
| B1 读门 | 读到的实体必须与其被贴上的代次/完整性相符 | recall / context / inspect / discover / API 读端点 | 只在 bootstrap 补 if：**放弃**，独立复核明确要求共用门 | 新增门 + 5 处强制点，写路径不动 |
| B2 就绪证明 | "就绪"必须可机械验证而非自报 | health / readmodel 消费方 | 引入签名基础设施：**未授权** | 复用 manifest 既有 `files`/`output_digest` |
| B3 可见性 | 显式隐藏意图必须生效 | recall scope 块 | 一律删除跨项目 CLOSED：**放弃**，会破坏合法的公开发现 | 只让显式旗标生效，公开语义不变 |

---

## 8. 第一性原则自我攻击记录

- **同根因兄弟入口**：sensitivity 的四个消费点（`classify`、`_secret_diagnostic`、
  `classify_structured_source`、readmodel publish gate）都吃同一规则集，已在阶段 A 一并覆盖；
  未逐入口打补丁。
- **合法负向对照**：A 用了 10 类合法工程文本（digest、git SHA、UUID、掩蔽路径、开关型
  `token: true`）；B2 用健康制品；B3 用公开 CLOSED。**任何"全拦式通过"都会被这些对照抓住。**
- **产品变异而非删断言**：A 的 5 个变异臂分别移除**产品规则**（不是测试的 assert），
  全部被抓住。
- **我自己的错误**（全部如实登记）：A 的索引插入回归、A 的转义误判、B1 探针误读错误体、
  B3 驱动器漏推进投影、C 的夹具改造反复失败。**没有一次被用来下结论。**
- **未能推翻的结论**：B2 的 `manifest_rebound_hash_mismatch` 一例专门用来验证
  "内容校验是否真的会触发"，结果触发；未能找到绕过。

---

## 9. 边界声明

```yaml
PRIMARY_SOURCE_CHANGE:            NONE
PRODUCTION_RUNTIME_CHANGE:        NONE
LIVE_CANONICAL_CANDIDATE_CHANGE:  NONE
FORMAL_EMH_BUSINESS_WRITE:        NONE
MERGE_PUSH_RELEASE:               NONE
SHARED_GIT_CONFIG_OR_INDEX_LOCK_REPAIR: NONE
ORIGINAL_AUDIT_WORKTREE_CLEANUP:  NONE
INDEPENDENT_REVIEW:               NOT_PERFORMED_BY_THIS_TASK
PRODUCT_RELEASE_VERDICT:          NOT_ISSUED
```

> **施工完成 ≠ 缺陷已关闭；修后测试通过 ≠ 产品正式 PASS。**
> §6 的未完成/缺口必须由独立复核者一并看到。
> 本轮**未**关闭 M7-C1 exact-range 独立审查、既有 ACCEPTED/CONFLICT flake 或任何生产验收事项。

---

## 10. 根因族账本（root-family ledger）

| 根因族 | 成员 | 本轮处置 | 状态 |
|---|---|---|---|
| `SECRET_SENSITIVITY_COVERAGE` | W-01、IDCHAIN-003 | 阶段 A：共享规则集扩展 + 回归测试 + 产品变异探针（5/5 被抓住） | **已修复**（`17b272d`） |
| `CANONICAL_READ_GENERATION_AND_INTEGRITY` | RC-13、RC-17 | 阶段 B1：共用读门 + 5 处强制点 + 回归测试；内容证明改为逐行（含语义收缩登记） | **已修复**（`60110f0`、`9542bb7`） |
| `DERIVED_READMODEL_READINESS` | RC-26、RC-25 | 阶段 B2：存在性 + 内容哈希 + manifest 自绑定三维证明（修掉一处假阳性） | **已修复**（`60110f0`、`9542bb7`） |
| `ROOM_DISCOVERY_VISIBILITY` | RC-34 | 阶段 B3：尊重显式隐藏旗标 | **已修复**（`a1244ba`） |
| `FORMAT_OPERATION_SAFETY` | IR-RT-04-A、RT-03、RT-04 | 阶段 C：备份可恢复性门（矩阵 5/5）+ 真实旧/新兼容矩阵（5/5）+ 替换同义反复断言 | **已修复**（`75fb641`、`0d9e639`） |
| `QUIESCENCE_SCOPE` | RT-01、RT-02 | 阶段 D1：静默声明作用域诚实化（10/10）。**RT-02 完整 Windows 停机路径仍未端到端验证** | **部分**（`08210fd`） |
| `LOCAL_REMOTE_TRUST_CONTRACT` | IDCHAIN-001、IDCHAIN-002 | 阶段 D2：边界已评估并列成**待人类裁决点**，**未改行为** | **待裁决**（`30004c8`） |

> 家族划分沿用独立复核的 `root_cause_family` 裁决。
> 本轮**未**把任何未复核项当作已确认缺陷施工，也**未**重写作者原 68 条总账。

### 10.1 需要独立复核者注意的**定级依据收窄**

| 项 | 原定级依据 | 本轮实测后的收窄 |
|---|---|---|
| `RT-03` 旧二进制 round trip | "旧二进制无法处理新格式" 被泛化为所有旧版本 | **只对"格式引入之前"的版本成立**（引入提交 `e8c77a7`）。其后的版本**本就认识** `STATE_COMMITMENT`，能读写 mixed 是正确行为 |
| `RT-01` 静默声明 | "锁释放即失去阻断" | 复核者已用反例推翻该推论；本轮**只**把声称范围说准确（只覆盖 Candidate Store 准入锁、且返回前已释放），**未**改行为 |
| `W-02` 读放大 | 曾被读成生产端到端延迟 | 是**合成 store、热缓存、单次 `all()`** 的测量；生产端延迟为外推 |
| `RC-13` 内容证明 | —— | 本轮新增的逐行证明**抓不住"整行缺失/多余"**，该维度保留在 health/verify 路径 |

---

## 11. 修正轮 CORRECTION-1（不推倒已建成成果）

基线保持：`dffc280b` 起的 17 个提交**全部保留**，本轮为**增量**提交。
建立轮次（`dffc280b48de50aa01bf570b25f50fee99b2f68d`）在修正开始时记录：
仅 `.repair/correction1/` 未跟踪，工作树其余部分干净。

### 11.1 C1-R1：读门 B1 的完整性证明被作者自己打穿（**本轮新确认的 P0**）

作者在建立轮声称 B1 读门"证明内容一致"。该声称**过强**，且被作者自己的攻击推翻：

原证明只做**逐行自洽**（`entity_digest == jcs(entity)`）。
派生数据可以自洽**却与 Journal 不一致**，于是：

| 攻击 | 原读门结果 | 修复后 |
|---|---|---|
| 删除一条实体 | **OK**（漏放） | `PROJECTION_INTEGRITY_FAILED` |
| 插入一条实体 | **OK**（漏放） | `PROJECTION_INTEGRITY_FAILED` |
| 等数量替换（删一加一，行数不变） | **OK**（漏放） | `PROJECTION_INTEGRITY_FAILED` |
| 改内容并**重算**该行摘要 | **OK**（漏放） | `PROJECTION_INTEGRITY_FAILED` |
| Journal 前进、投影未重建（热缓存） | **OK**（漏放） | `STALE_PROJECTION` |
| 同代次正常读 | OK | OK（不误报） |

**修复**：证明改绑**权威**——投影 state digest 与
`engine.state.aggregate_digest()`（自 Journal 重建）对照。集合级任何分歧 fail-closed。

**被否决的更便宜见证（诚实登记）**：曾尝试用 `PRAGMA data_version` 代替全量对照。
它是**每连接**计数器：外来写入者的提交对**已读过的连接**不可见，且连接关闭后条目会被复用。
该路径让 6 个攻击中的 4 个**重新通过**，已**回滚**，并作为注释留在源码中说明为何不用。
（"便宜到漏放"不是优化，是退化。）

**成本（诚实）**：828 实体下冷启 **181.6 ms**、热态 **61.5 ms**。
本轮**未**重跑建立轮的 W-02 合成基准，因此该对比只说明量级，不作严格同环境对照。

**证据**：
- 产品回归 `tests/console/test_read_gate_set_integrity.py`（6/6 通过，已提交）
- 修正前复现 `.repair/correction1/R1_PRE.json`；修正后 `.repair/correction1/R1_POST*.json`
- 定级为 **P0**：读到的事实与声称的身份不符，且是**读到旧数据配新标签**（RC-13 的同一后果面）

### 11.2 C1-R2：`require_current=False` 豁免审计（**审计确认，非修复**）

豁免点共 3 处（`health` ~490、`memory_work` ~994、`relation_work` ~1175）。
详见 `.repair/correction1/C1R2_EXEMPTION_AUDIT.md`，结论：

- 豁免是**修复能力**，不是**信任升级**：只放宽"代次须最新"，不放宽"投影须能解析出正确 scope"。
- 机器证明（4 件武器全 fail-closed）：投影被破坏时豁免路径仍 `PROJECT_CONTEXT_REQUIRED`；
  被删除的行**确实**消失；损伤态读门 `PROJECTION_INTEGRITY_FAILED`。
- **`write_path_trusts_bad_projection = false`**：无一行代码需要改动。
- 残留 **COVERAGE_GAP**（未验证，不声称安全）：若损伤恰好保留一条语义错误的 ACTIVE Room，
  scope 可能解析到错误 room。权威对照点应在 `resolve_project` 的 verified 判定，非在读门。

### 11.3 给复核者的**勘误**：`d74593b7` 归因作废

建立轮（及更早审计）把"旧读取器拒绝新格式"的归因挂到 `d74593b7`。**该归因不成立**，本轮撤回。

机械证据（可重跑）：

```
git cat-file -e d74593b7:runtime/state_commitment.py
  -> fatal: path 'runtime/state_commitment.py' exists on disk,
     but not in 'd74593b7'          # 该提交下文件【不存在】
git log --oneline -1 13d9cfd~1
  -> e8c77a7 feat(runtime): trial v0.2 Journal-bound state commitments
```

推论链：

1. `e8c77a7` 引入 `runtime/state_commitment.py` 并改 `engine.py`（+65 行）等 10 个文件 —— 引入者。
2. `13d9cfd` **直接以 `e8c77a7` 为父提交**，新增 `tools/state_commitment_rollout.py`，
   该工具 `from runtime.state_commitment import (...)` —— 模块装载链的起点。
3. `d74593b7` 下该模块**不存在**，因此该版本的读取器**不可能**认识 `STATE_COMMITMENT`。
   它拒绝新格式是**正确的 fail-closed**，不是缺陷。
4. 该提交的父提交（修正时的 `HEAD~1`）**已经认识** `STATE_COMMITMENT`。

**结论**：`e8c77a7` 是**引入点**；`d74593b7` 仅因**运行了不含该模块的旧版本**才拒绝。
先前"旧版本拒绝新格式 = 兼容性缺陷"的泛化断言**撤回**，`RT-03` 的复核者分割裁决
（旧读取器拒绝新格式是正确 fail-closed）**成立**。

### 11.3.1 C1-R1 两个**新补齐**的维度（本轮真实取得）

目标卡要求"真实 WAL-only 提交"与"验证与消费同一快照"，这两项在上一轮**没有**做到。
本轮补测，且**两次都先失败再修正**，过程一并登记。

**(1) 真实 WAL-only 提交：已证（`caught_by_authority_not_by_stale = true`）**

第一次尝试**失败**，且失败方式是"侥幸拦住"：
投影落在 Journal 后面（`journal_sequence=30` / `projection_last_applied_sequence=28`），
门先报 `STALE_PROJECTION` —— 于是这次 WAL 重写**根本没轮到**权威摘要对照就被拦下了，
**证明不了**目标要证的东西。第二次又因我多追了一条 `STATE_COMMITMENT` 事件而重复同一问题
（`30 / 29`）。第三次才干净：

| 步骤 | 观察 |
|---|---|
| 合法推进 Journal + 重建投影（**不**追加 commitment 事件） | 基线门 = **OK** |
| `wal_autocheckpoint=0`，外来连接**真提交**等数量内容重写，连接保持打开 | `wal_bytes=4152`，主库 45056 B |
| 改动对另一连接**可见**；行数**不变**；序号**不变** | `true_wal_only=true` |
| 门 | `PROJECTION_INTEGRITY_FAILED`，`reason=PROJECTION_SET_OR_CONTENT_MISMATCH` |

门明细给出两侧摘要：`authority_state_digest=4ff05447…` vs
`projection_state_digest=bd12e911…` —— **拦截完全来自权威对照**，与序号落后无关。
这才是"真实 WAL-only 提交"该有的证明。

**(2) 验证与消费同一快照：顺序段已证（200/200）**

- **顺序段**：单会话内连续 200 轮 `gate → consume → 再取权威摘要`，
  `same_generation_reads = 200`，`mismatches = []`，
  `VERIFY_CONSUME_SAME_SNAPSHOT_OK = true`。
  （首版实现有缺陷：我用 `_authority_digest()`，它是**同会话备忘录**，
  于是 `a1 != a2` 恒为假 —— 那是**同义反复**，已改为 fresh
  `engine.state.aggregate_digest()`。）
- **并发段**：60 轮中 `gate_ok_reads = 0` —— 写线程持续造成内容分歧，
  门每次都报 `PROJECTION_INTEGRITY_FAILED`，**从未放行**。
  因此并发下"门放行但消费到另一代"这一情形**没有被观察到**，
  但它的**覆盖为 0**，属于**未测量**，不是"已证明不存在"。
  并发段唯一可下的结论是：**门没有把坏数据当好消息放过去**。

**(3) 新观察 `READ_SNAPSHOT_UNAVAILABLE`：未能复现 —— `OBSERVED_UNEXPLAINED`**

并发段曾出现
`ProjectionReadOnlyError: READ_SNAPSHOT_UNAVAILABLE: unsafe SQLite projection recovery sidecar state`（2 次）。
随后专门构造复现实验（`.repair/correction1/r5_sidecar_refusal.py`）：诚实读**先** OK，
260 次并发重写期间与停写之后各 12 次读**全部**是 `PROJECTION_INTEGRITY_FAILED`，
**没有任何** sidecar/recovery 文件出现 —— 该消息**未复现**。

倾向解释（**未证实，故不写为结论**）：首次出现的同一驱动当时正在做
`DELETE` + `INSERT` 的非原子等数量替换，并另外产生了
`database disk image is malformed` —— 即**测试世界是我自己弄坏的**，
该消息很可能是"投影确实不健康时的 fail-closed 提示"。
登记为 `OBSERVED_UNEXPLAINED`：不当作产品缺陷，也不声称已排除。

### 11.3.2 `CAND-COPY`：**基线既有测试缺陷**，已按公共 API 修正

上一轮把它记为"未完成项"。本轮做了**同环境基线对照**，结论明确：

| 环境 | 结果 |
|---|---|
| 基线 `dc0c34d`（`git stash` 切过去原样跑） | `FAILED … KeyError: 'CAND-COPY'` @ `test_projection_copy_cost.py:156` |
| 终态（修正前，同一解释器） | `FAILED … KeyError: 'CAND-COPY'` @ **同一行** |

⇒ **非本卡引入**，是基线既有缺陷。

**根因（机械定位）**：`a22e576 setup: make read surfaces genuinely non-mutating`，
`git rev-list --count dc0c34d..a22e576` = **0**（早于基线）。该提交后
`CandidateStore.__init__` 只做 `self._candidates = {}`，**不再调用 `_load()`**；
`get()`/`all()` 改走 `_read_snapshot()` 直接读文件，`all()` 返回深拷贝。
于是 `self._candidates` 恒为空，测试读私有状态的断言**必然** `KeyError`。

**处置**：两处断言改用公共 API，表达同一不变量（改写返回快照不得影响存储）：

```python
assert store.all() == [expected]          # 原：store._candidates["CAND-COPY"] == expected
assert store.get("CAND-COPY") == expected
```

结果：`tests/console/test_projection_copy_cost.py` **27 passed in 17.88s**。

**诚实边界**：这是**测试修正**，产品代码**一行未改**；修正后全绿**不**等于"失败被掩盖"，
根因已由基线复现钉死。完整记录见 `.repair/correction1/CAND_COPY_BASELINE_COMPARISON.txt`。
### 11.3.3 C1-R3：成本在**等价语义**下重测 —— 无可测回退

上一轮只测了量级。本轮用**建立轮同一驱动**（`.repair/stageB/b1_perf_check.py`
的副本，仅改输出落点）在同环境重测，并补做 3 次以给出本轮方差：

| 实体 | 建立轮 冷 | 修正后 冷（3 次） | 建立轮 热 | 修正后 热（3 次） |
|---|---|---|---|---|
| 78 | —— | 17.2 / 15.9 / 17.3 | —— | 6.2 / 5.5 / 5.5 |
| 228 | —— | 44.8 / 45.1 / 46.0 | —— | 15.0 / 15.6 / 15.3 |
| **828** | **181.6** | **164.5 / 165.6 / 178.4** | **61.5** | **55.5 / 55.7 / 60.3** |

冷 **−9%**、热 **−10%**，但 828 档位本轮自身极差 13.9 ms（约 8%），
因此正确措辞是**「无可测回退」**，**不是**「显著更快」。

同环境项已逐条对齐（同一驱动、同一入口、同一清缓存行、
同一冷/热定义、同实体档位、同解释器、两侧 state 均为 `OK`）。
详见 `.repair/correction1/C1R3_COST_EQUIVALENT_SEMANTICS.md`。

**诚实边界**：建立轮只有单次记录、方差未知，Δ 的解释力受限；
这是**合成 store** 测量（与 W-02 同性质），不是生产端到端延迟。
### 11.3.4 B3 `hidden_room_count` 权限问题（此前挂起，本轮给出证据与裁决建议）

**实现事实**（`console/console_runtime/recall.py:343-383`，逐行核对）：

| 分支 | 条件 | 返回什么 |
|---|---|---|
| 在 scope 内 | `rid in scope_rooms` | 完整标识 + `summary_available`（`summary_readable=False` 时 `summary_withheld=True`） |
| 不在 scope 且非 CLOSED/ARCHIVED | `status not in ("CLOSED","ARCHIVED")` | **`continue`——任何列表都不出现** |
| 显式不可发现 | `catalog_discoverable is False` | **`hidden.append(rid)`，但只回传 `len(hidden)`** |
| 可发现但摘要不可读 | 否则 | room_id/状态/类型/项目 + `summary_withheld=True`（**不回传 title**） |

**问题**：报出"有多少个被隐藏"是否等于泄漏？

**证据**：
1. 回传字段是 `hidden_room_count: len(hidden)`，**不是** `hidden` 列表本身；
   该列表在函数作用域内结束，**没有**任何返回路径携带其元素。
   返回字典的键集合为 `room_ids / rooms / discoverable_closed_rooms /
   hidden_room_count / budget / include_history / include_provenance`。
2. 被隐藏 room 的 `room_id` **不出现在**上述任何列表中（第 364 行 `continue`
   跳过了 `rooms` 与 `discoverable` 两个 append）。
3. `canon.rooms()` 是**本项目**的 room 集合（与 `_context` 的 scope 解析同源），
   因此计数**不跨项目**。

**裁决建议（未施工，属权限模型问题，需你或总控确认）**：

- 计数本身**不等于**身份泄漏：它只说明"存在被显式隐藏的 room"。
- 反过来，**不报**计数会让"无隐藏 room"与"有隐藏但被静默过滤"**不可区分**——
  调用方无法判断自己看到的是全部还是被裁剪过的视图。这正是 B3 要修的
  "静默降级"问题。
- 因此当前折中（**聚合可见、身份不可见**）是正确的第一性取舍。
- 定级建议 **P3**：暴露的是存在性聚合，**不含**任何 room_id、title 或内容。

**若总控要求完全不可见**，最小改法是把 `hidden_room_count` 也去掉；
代价是重新引入上述不可区分性。此改动**未**执行（会改变权限模型的对外表现，
超出本卡"不扩成新项目"的边界）。
### 11.3.5 B3 权限裁决现在**有测试守护**（此前为零）

**缺口（本轮新发现）**：`grep hidden_room_count tests/console/*.py` **无任何命中** ——
"隐藏 room 身份不得泄漏"这条不变量此前**没有一条测试守护**，
把 `hidden` 列表直接接进返回值不会被任何用例抓住。

**新增**：`tests/console/test_b3_hidden_room_identity.py`（7 例）锁定：

1. 隐藏 room 的 `room_id` 不出现在返回值**任何位置**（含 JSON 字符串化）；
2. 隐藏 room 的 `title` 不泄漏；
3. 隐藏 room 不被 `rooms` / `discoverable_closed_rooms` 收录；
4. 返回**键集合**恰好是声明的 7 个（多接一个字段就是新泄漏面）；
5. `hidden_room_count` 仍可见且是 `int`（不是容器）；
6. scope 内 room 保留完整标识；可发现 CLOSED room 仍可发现（Closed != Invisible）；
7. scope 外且非 CLOSED/ARCHIVED 的 room 连存在性都不暴露。

**该测试自带变异探针（本轮实测，非声称）**：

| 变异 | 结果 |
|---|---|
| 把 `hidden` 列表接进返回值 | **2 failed**（`id_never_appears_anywhere`、`return_keys_exactly_declared`） |
| 退回"只看 status"（RC-34 原缺陷） | **3 failed** |
| 还原 | **7 passed**，`git status` 对 `recall.py` 干净 |

即该守护**既防身份泄漏，也防 RC-34 回归**；且证明它不是因为写得太松而"恒绿"。

**承载点论证**：`_scope_block` 是 RC-34 修复的**唯一**承载点
（`recall.py:320` 定义，仅被 `:148` 调用），因此以最小 fake canon 直接驱动它
即可精确锁定该不变量，无需构造完整世界 —— 测试 7 例 0.03 s。
### 11.3.6 最终范围复核发现：**B2 此前没有产品守护**（已补）

复核方法：逐阶段核对"该阶段的修复是否有产品测试守护"。

| 阶段 | 产品守护 | 复核结果 |
|---|---|---|
| A（凭据零落盘） | `tests/ingestion/test_secret_sensitivity_coverage.py`、`secret_coverage_mutation.py` | **齐全**，另有 5/5 变异探针 |
| **B2（RC-26 / RC-25 就绪证明）** | —— | **缺失** |
| B3（RC-34） | 本轮新增 `test_b3_hidden_room_identity.py` | 本轮补齐（11.3.5） |
| C（格式操作备份门 / 真实兼容） | `tests/console/test_format_compatibility_real.py`、`test_fastpath_rollout.py` | **齐全** |

**缺口事实**：`verify_readmodel_artifact` 与 `readmodel_health` 在
`tests/console` / `tests/runtime` 下 **`Select-String` 零命中** ——
建立轮只留下独立驱动 `.repair/stageB/b2_readmodel_ready.py`，
**没有可回归的产品测试**。驱动证明过的东西，回归时无人守护。

**已补**：`tests/console/test_readmodel_readiness.py`（6 例，0.42 s），
用**真实 `ReadModelBuilder`** 构建产物后逐维攻击：

| 用例 | 攻击维度 |
|---|---|
| `test_healthy_artifact_is_ok` | 基线对照（不误报） |
| `test_hollow_shell_is_incomplete` | 存在性（复核者原用例：只留 2 个文件） |
| `test_one_declared_file_missing_is_incomplete` | 存在性 + 诊断含缺失文件名 |
| `test_tampered_content_is_detected` | 内容（改字节不动清单） |
| `test_wrong_expected_revision_is_not_ok` | 绑定（revision 不符） |
| `test_self_reported_ready_is_not_trusted` | **自报 `build_status=READY` 不得覆盖机器事实** |

**变异探针（本轮实测）**：

| 变异 | 结果 |
|---|---|
| `readmodel_health` 内产物核验恒判 `OK`（等价于只看自报/存在性） | **6 failed** |
| `verify_readmodel_artifact` 恒返回 `OK` | **6 failed** |
| 还原 | **6 passed**，`git status console/` 干净 |

**过程诚实登记**：第一次探针我**改的是函数名**，结果只是收集期报错，
**不构成有效探针**；重做为"削弱语义"后才是上表结果。这条记下来是因为
"改名式变异"容易伪装成"探针有效"。
### 11.4 本轮**未**完成（不隐瞒）

| 项 | 状态 |
|---|---|
| ~~C1-R3 同语义同环境成本重测~~ | **已完成**（11.3.3）：同一驱动同环境 3 次，冷 −9% / 热 −10%，判为**无可测回退**（非"更快"） |`r`n| 并发下"门放行但消费到另一代" | **覆盖 0**：并发段 60 轮中门从未放行。属**未测量**，非"已证明不存在" |
| 剩余用例（缓存热重复、跨连接/重开） | "Journal 前进"并入 11.1；**真实 WAL-only 提交已补齐并证实**（11.3.1）；跨连接/重开仍未单独构造 |
| `CAND-COPY` 基线 vs 最终同环境对照 | **已完成**（11.3.2）：基线复现同样失败 ⇒ 基线既有测试缺陷，已改公共 API，27/27 通过。产品代码未改 |
| `RT-02` Windows 完整停机路径 | **仍未**端到端验证（单列为残余缺口） |
| `M7-C1` 精确区间独立复核 | **未**进行，也**未**被任何自审替代（执行体为 CONSTRUCTOR） |
| `D2` 本地/远程信任模型 | 仍为**待人类裁决点**；真实缺口是"无单一声明处"，不是二选一 |
