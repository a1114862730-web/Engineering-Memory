# DELIVERY_MANIFEST — 修正轮 CORRECTION-1

任务：`TASK-EMH-CONFIRMED-TRUST-BOUNDARY-REPAIR-1-CORRECTION-1`
日期：2026-09-18
执行体：DEEPSEEK / CONSTRUCTOR（**非独立复核体**）

## 0. 本包是什么

**增量修正包**，不是重建包。基线**完整保留**：

| 边界 | 提交 | 含义 |
|---|---|---|
| 主仓基线 | `dc0c34d2` | 主仓 master HEAD，**全程未改** |
| 建立轮基线 | `dffc280b48de50aa01bf570b25f50fee99b2f68d` | 原 17 个提交的末端，**保留** |
| 本包末端 | `881489f` | 修正轮追加 2 个提交 |

`dc0c34d..dffc280b` = 17 提交（建立轮，未推倒）
`dffc280b..HEAD` = 2 提交（本轮修正）

## 1. 本轮两个提交做了什么

| 提交 | 类型 | 内容 |
|---|---|---|
| `ca3a8ab` | **产品修复（P0）** | 读门 B1 由"逐行自洽"改为**权威对照**：投影 state digest vs `engine.state.aggregate_digest()`（自 Journal 重建）。附 6 例产品回归 |
| `881489f` | 文档 / 勘误 | 本 handoff 第 11 章：修正记录、豁免审计、`d74593b7` 归因**撤回**、未完成项清单 |

## 2. 目录导航

| 目录 | 内容 |
|---|---|
| `00_ENTRY/` | **`REPAIR_CONSTRUCTION_HANDOFF.md`** —— 唯一入口交付物（含新增第 11 章修正记录） |
| `01_EVIDENCE/` | 冻结的机器证据：提交清单、HEAD 身份、工作树状态、三段 diff、回归原始输出、攻击前后 JSON、豁免审计 |
| `02_SOURCE_FINAL/` | 本卡触及且被证明依赖的最终源码（含新增回归测试） |
| `03_DIFFS/` | `build`（17 提交）/ `correction`（2 提交）/ `full`（19 提交）三段补丁 |
| `04_RERUNNABLE/` | 可重跑的攻击驱动：读门攻击、`data_version` 语义否证、豁免审计 |

## 3. 冻结证据索引

| 文件 | 说明 |
|---|---|
| `commit_list.txt` | `dc0c34d..HEAD` 逐提交 |
| `head_ids.txt` | HEAD / `dffc280b` / `dc0c34d` 精确 SHA |
| `worktree_status.txt` | 冻结时工作树状态 |
| `diff_range_build.patch` | 建立轮 17 提交全量（59 文件，+10160/−51） |
| `diff_range_correction.patch` | 本轮 2 提交全量 |
| `diff_range_full.patch` | `dc0c34d..HEAD`（80 文件，+11653/−51） |
| `reg_readgate_FROZEN.txt` | **10 passed**（新 6 例 + 原 4 例读门回归） |
| `reg_runtime_ingestion_FROZEN.txt` | **606 passed + 96 subtests** —— 与建立轮基线一致，**无退步** |
| `reg_full_R2_FROZEN.txt` | **2044 passed / 0 failed / 11 skipped + 96 subtests**（835s）。`CAND-COPY` 修正后首次全绿 |
| `reg_full_FINAL_FROZEN.txt` | **2057 passed / 0 failed / 11 skipped + 96 subtests**（845.87s）。含本轮新增的 B3 守护（7 例）与 B2 就绪回归（6 例） |
| `R1_PRE.json` / `R1_POST*.json` | 读门攻击**修正前**复现与**修正后**结果 |
| `C1R2_EXEMPTION_AUDIT.md` / `.json` | 豁免审计代码事实 + 4 件武器机器结果 |

## 4. 修正后的读门攻击矩阵（6/6 正确）

| 攻击 | 修正前 | 修正后 |
|---|---|---|
| 同代次正常读 | OK | OK |
| 删除一条实体 | **OK（漏放）** | `PROJECTION_INTEGRITY_FAILED` |
| 插入一条实体 | **OK（漏放）** | `PROJECTION_INTEGRITY_FAILED` |
| 等数量替换（行数不变） | **OK（漏放）** | `PROJECTION_INTEGRITY_FAILED` |
| 改内容并重算摘要 | **OK（漏放）** | `PROJECTION_INTEGRITY_FAILED` |
| Journal 前进 + 热缓存 | **OK（漏放）** | `STALE_PROJECTION` |

## 5. 本包的**自我攻击**（必须与结论一起读）

1. **B1 的原始声称是错的**，且是被执行体**自己**的攻击推翻的 —— 记为本轮新确认的 P0。
2. 修复过程中尝试过更便宜的见证 `PRAGMA data_version`，它让 6 个攻击中的 **4 个重新通过**。
   已回滚，并把"为何不能用"留在源码注释里。**便宜到漏放不是优化。**
3. `d74593b7` 的归因是**错的**，本轮**撤回**，并给出 `git cat-file` 级机械证据。
4. 成本只测了量级（冷 181.6 / 热 61.5 ms @828 实体），**未**重跑建立轮基准做严格同环境对照。
5. 豁免审计存在**未验证边界**（语义错误的 ACTIVE Room），登记为 COVERAGE_GAP，
   **不声称安全**。

## 6. 明确**未**完成（不隐瞒、不视为已关闭）

| 项 | 状态 |
|---|---|
| C1-R3 严格同环境成本重测 | **未做**（只有量级） |
| `WAL-only` 提交、跨连接/重开用例 | **未**单独构造 |
| `CAND-COPY` 基线 vs 最终同环境对照 | **未做**；不是"已妥善延期"，是**未完成项** |
| `RT-02` Windows 完整停机路径 | **未**端到端验证 |
| `M7-C1` 精确区间独立复核 | **未**进行，**未**被任何自审替代 |
| `D2` 本地/远程信任模型 | **待人类裁决点**；真实缺口是"无单一声明处"，不是二选一 |

## 7. 授权声明

本轮 `PRIMARY_SOURCE_CHANGE` / `PRODUCTION_RUNTIME_CHANGE` /
`LIVE_CANONICAL_CANDIDATE_CHANGE` / `FORMAL_EMH_BUSINESS_WRITE` /
`SHARED_GIT_CONFIG_OR_INDEX_LOCK_REPAIR` / `MERGE_PUSH_RELEASE` /
`AUDIT_WORKTREE_CLEANUP` = **NONE**。

所有攻击与修复均发生在**隔离工作树** `D:\Engineering-Memory-wt-repair-1`
（分支 `repair/confirmed-trust-boundary-1`）与其**自建临时世界**内。
主仓 `D:\Engineering-Memory` **未被修改**。未 push、未 merge、未动共享 Git 配置或索引锁。

## 8. 给独立复核者的**最小重跑路径**

```
cd D:\Engineering-Memory-wt-repair-1
# 读门攻击矩阵（修正后应 6/6 正确）
& D:\Engineering-Memory\.venv\Scripts\python.exe .repair\correction1\r1_attack_current_gate.py
# 豁免审计（应 write_path_trusts_bad_projection = false）
& D:\Engineering-Memory\.venv\Scripts\python.exe .repair\correction1\r3_exemption_audit.py
# 产品回归
& D:\Engineering-Memory\.venv\Scripts\python.exe -m pytest tests\console\test_read_gate_set_integrity.py -q
# 归因勘误的机械证据
git cat-file -e d74593b7:runtime/state_commitment.py   # 应失败：该提交下文件不存在
git log --oneline -1 13d9cfd~1                          # 应为 e8c77a7
```
