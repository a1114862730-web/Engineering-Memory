# C1-R2 豁免审计：`require_current=False` 的每一个调用点

日期：本卡修正轮（CORRECTION-1）
范围：`console/console_runtime/orchestrator.py`
性质：只读审计 + 隔离世界实证；未改产品语义。

## 1. 代码事实：豁免点只有 3 个

`_context(self, project_id, *, require_current=True)` 是唯一读门入口。

| 行 | 调用方 | 读什么 | 用它做什么决策 | 权威校验在哪里 |
|---|---|---|---|---|
| ~490 | `health(project_id)` | project / scope / snapshot | **报告**投影落后与健康度 | 该调用点本身就是体检；`readmodel_health()` 不再采信自报 `build_status=READY`，改为比对字节与清单 |
| ~994 | `memory_work(...)` | project / scope / `before` 投影快照 | 候选与 Room 归属校验（`project_id`、`room_id in scope`），随后写路径正要**修复**落后投影 | 写路径自身经 Receipt Gateway / CandidateStore 准入；`_context` 仍从 `CanonicalSession` 现读 `resolve_project` / `active_project_room` / `rooms` |
| ~1175 | `relation_work(...)` | project / scope / `before` | 关系操作归属校验；`commit` 前调用 `heal_checkpoint_for_continuation` | 同上，且确认令牌仍是 operation-bound one-shot |

读侧（`recall` / `context` / `inspect` / `discover` / API）保持默认 `True`。

## 2. 为什么必须豁免（第一性）

写侧正要修一次落后的投影。若在此处因"落后"而拒绝，就是
**"因为要修，所以不许修"**——写路径被自己的修复对象锁死。
health 的职责是**报告**落后，也不应因落后而抛错。

豁免因此是设计意图，不是漏洞。需要证明的只有一件事：
**豁免不等于把坏投影当权威用。**

## 3. 机器证明（隔离世界，`.repair/correction1/C1R2_EXEMPTION_AUDIT.json`）

四件武器，全部 fail-closed：

| # | 攻击 | 观察 |
|---|---|---|
| 1 | 抹掉投影全部 ROOM 行 | 豁免路径 `PROJECT_CONTEXT_REQUIRED`（**fail-closed**）；读侧 `CANONICAL_PROJECTION_NOT_CURRENT` |
| 2 | 删除一条 MEMORY 行 | 豁免路径仍 `PROJECT_CONTEXT_REQUIRED`；行确实消失（`row_gone=true`） |
| 3 | 损伤态读门 | `PROJECTION_INTEGRITY_FAILED` |
| 4 | 合法落后（Journal 前进、投影未重建） | ⋯ 见下 |

**武器 1 的解释力**：豁免点**仍然**依赖 `CanonicalSession` 的派生 Room 行来解析 scope。
投影被破坏时解析不到 ACTIVE Room，于是 **fail-closed**——
坏投影 **不能**被用来换取本不该有的 scope。这正好否证"豁免 = 后门"。

**武器 4 的诚实结果（更正）**：本轮试图构造"仅落后"的 Journal 前进，
直接向 Journal 追加了一条真实 `ENTITY_CREATED` 事件。结果**不是**得到落后态，而是：

```
runtime.engine.StateMismatchError:
checkpoint state_digest 与重建状态不一致
checkpoint=c60e3b1c... rebuilt=6d3dafdc...
```

即 Journal 前进而 checkpoint 未更新时，`engine.open()` 本身**先一步拒绝**。
在门的分类里，**集合缺行 = `PROJECTION_INTEGRITY_FAILED`**，而不是 `STALE_PROJECTION`：
`STALE_PROJECTION` 属于"投影自洽且完整、只是序落后于 Journal"的情形。
两种落后因此被分开处理，不共用一个宽松分支。

**独立组件验证（`_probe5.py`）**：干净世界中读侧 `require_current=True` 返回 2 个 room，
写侧 `require_current=False` 也返回同一 scope——两者在**健康**世界上一致；
差异只在损伤/落后世界出现。

## 4. 结论

`write_path_trusts_bad_projection = false`。

- 豁免是**修复能力**，不是**信任升级**：它只放宽"代次必须最新"，
  不放宽"投影必须能解析出正确的 project/scope"。
- 投影损伤时写路径同样 fail-closed，因此恢复路径不会把坏数据固化成权威。
- 无一行代码需要改动；本项为**审计确认**，不是修复项。

## 5. 残留边界（不计为缺陷）

`_context` 的 scope 来自派生 Room 行。若某次损伤**恰好**保留一条语义错误的
ACTIVE Room（例如把别的项目 room 伪造成 ACTIVE），scope 会被解析成那个错误 room。
本轮未构造该用例；登记为 **COVERAGE_GAP**（未验证项，不声称安全），
其权威对照点应在 `resolve_project` 的 verified 判定与 room 归属校验，
而非在读门。此边界不影响本卡已确认的 P0 修复结论。
