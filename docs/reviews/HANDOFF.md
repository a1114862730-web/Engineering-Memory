# EMH 复核/施工 交接板（HANDOFF）— 跨窗口继承唯一事实源

```yaml
handoff_id: EMH-HANDOFF-2026-09-21-P5
written_by: P5 CLI GENERATION BINDING 独立精确区间攻击复核 #1 执行体
written_at_commit: b6a54c98b4090f29e86a55ed7993ae335b2038d8
protocol: docs/contracts/EMH_INDEPENDENT_ATTACK_REVIEW_PROTOCOL_V1.md (EMH_AP_V1)
authority: >
  本文件只是 POINTER/CONTEXT。它不授予任何写权限，不代表 Canonical，
  也不得覆盖任务卡 / 用户直接指令 / live Canonical。新窗口必须重验，不得沿用结论。
```

## 0. 新窗口第一跳（若任务卡未给包号/区间/授权）

```yaml
read_order:
  1: AGENTS.md                                        # 必经入口
  2: docs/contracts/EMH_INDEPENDENT_ATTACK_REVIEW_PROTOCOL_V1.md
  3: tools/attack/README.md                           # 工具与判定速查
  4: docs/reviews/HANDOFF.md                          # 本文件
  5: docs/reviews/P5_CLI_GENERATION_BINDING_INDEPENDENT_ATTACK_REVIEW_1.md   # 上一棒残留
then: 至少抽查一项重跑（附录 E2），禁止直接沿用历史结论
```

## 1. 当前阶段

```yaml
P5_CLI_GENERATION_BINDING:
  status: INDEPENDENTLY_CLOSED
  evidence: docs/reviews/P5_CLI_GENERATION_BINDING_INDEPENDENT_ATTACK_REVIEW_1.md
  range: {base_exclusive: 108995c098f8b0dfc4af9ee87a5364f89f1cf651,
          head_inclusive: b6a54c98b4090f29e86a55ed7993ae335b2038d8,
          commit_count: 1}
  mixed_generation_local_write_window: CLOSED
  caveat: NBF-1（测试隔离缺陷）仍开放，见 §3
NOT_CLAIMED: [PRODUCTION_ADMISSION_PASS, PRODUCTION_CUTOVER_READY, PRODUCT_SUCCESS]
emh_submission: 未提交（该轮 EMH_WRITE_AUTHORIZED=false）；如需入库走 Executor Front Door
```

## 2. 固定路线（由用户/ChatGPT 决定，不由执行体改变）

```yaml
sequence: [P5 ✅, P3, P6, P4, P2, FRESH_PRODUCTION_ADMISSION_2]
notes:
  P3: Tunnel 依赖 / 重启闭合
  P6: OLD_B 回滚闭合（须吸收 P5 报告 §4M 的"同一 data_root 跨 generation"残余窗口）
  P4: WorkBuddy / C4 兼容
  P2: 受保护测试夹具资格化（EMH_G1_TEST_ROOT / EMH_SC_TEST_ROOT）
```

## 3. 下一棒候选（任务卡未指定时按此推进，但仍需用户确认包号与授权）

```yaml
candidate_A:
  package: P3
  type: INDEPENDENT_EXACT_RANGE_ATTACK_REVIEW
  status: BLOCKED_ON_INPUT
  needs_from_user: [head_commit, base_exclusive, expected_commit_count]
  note: 区间无法由执行体从 HANDOFF 推定；必须由任务卡或用户给出
candidate_B:
  package: NBF-1-MINIMAL-ISOLATION-FIX
  type: BOUNDED_TEST_ISOLATION_FIX
  status: READY_WHEN_AUTHORIZED
  needs_from_user: [test_edit_authorized: true]
  target: tests/mcp/test_relation_gateway.py::test_local_cli_is_the_production_confirmation_entry
  reproducer: >
    python -m pytest -p no:cacheprovider -q
    tests/mcp/test_relation_gateway.py::test_local_cli_is_the_production_confirmation_entry
    → exit 2, {"status":"BLOCKED","reason_code":"PRODUCTION_GUARD_NOT_ESTABLISHED"}
  direction: 让该测试隔离自身根（EMH_RUN_DIR / EMH_DATA_ROOT 指向合成 world，或按
    test_cli_generation_admission.py 的方式 patch candidate_mutation_context/Installation）；
    禁止削弱门本身（该拒绝在 pytest 之外同样发生，是正确行为）
  verification_required: >
    修复后用 tools/attack/host_isolation_probe.py 反证该测试不再命中真实生产路径
    （预期 verdict: ISOLATED），并按附录 A2 确认相关断言仍依赖真实实现
```

## 4. 本机事实（机器实测，非经验值；换机需重测）

> ⚠️ **先确认复核边界**：P5 结论只对 **commit `b6a54c98`** 生效（外加当时干净的 tracked 状态）。
> 若本机 HEAD 已前进，或下列两个路径的**工作区字节**已不同于 `b6a54c98`，
> 则 P5 结论**不覆盖新字节**，必须先按 EMH_AP_V1 §1 重取区间并重验，再决定是否沿用。

```yaml
复核边界（2026-09-21 记录）:
  reviewed_commit: b6a54c98b4090f29e86a55ed7993ae335b2038d8
  head_at_handoff: b6a54c98b4090f29e86a55ed7993ae335b2038d8
  working_tree_divergence_at_handoff:      # codex 施工中（未提交）
    - console/console_runtime/generation_convergence.py   # P5 复核覆盖文件，cwd 字节 != b6a54c98
    - console/console_runtime/windows_installation.py     # assert_acl/path_guard 所在，cwd 字节 != b6a54c98
  ⇒ 新窗口第一件事：按 b6a54c98 重新计算这两个文件的哈希并与工作区比较；
    DIFFERS 则 P5 的准入相关结论必须重跑（tools/attack/ 全套 + dossier 重验）
```

```yaml
control_root: C:\Users\Administrator\.emh-installation
control_record_version: EMH_INSTALLATION_SELECTION_V1   # 无 guard → 写入一律拒绝
selected_data_root: D:\Engineering-Memory
production_candidate_store: D:\Engineering-Memory\console\run\candidates.jsonl
canonical: D:\Engineering-Memory\canonical-main  (sequence 2201, events.jsonl 5,979,828 B)
runtime_manifest: 仓库根不存在 runtime-manifest.json → runtime_contract() 返回 None
受保护路径 (path_guard/assert_acl 实测):
  PASS: C:\Users\Administrator\.emh-installation
  FAIL: D:\ 全链、D:\Engineering-Memory、D:\emh-p5-review、系统 TEMP (均 CROSS_USER_WRITABLE_PATH)
  ⇒ EMH_G1_TEST_ROOT / EMH_SC_TEST_ROOT 在本机没有现成合格目录，需要合格化流程
live 写入行为: remember / candidate approve / material-batch / relation confirm-local /
               submit-receipt 全部 DENY，canonical 与 candidate store 逐字节不变
```

## 5. 写权限默认值

```yaml
default_authorization: ALL_FALSE
  (source_edit, test_edit, git_write, commit, push, production_write, canonical_write,
   candidate_mutation, selection_change, guard_change, scheduled_task_change,
   runtime_restart, artifact_rebuild, workbuddy_change, emh_write)
rule: 授权只能来自本轮任务卡或用户直接指令；HANDOFF 永不扩权
```

## 6. 未提交/未跟踪状态（写这份 handoff 时）

```yaml
tracked_modifications: [AGENTS.md]      # 新增"独立攻击复核与跨窗口继承（EMH_AP_V1）"一节
untracked_new:
  - docs/contracts/EMH_INDEPENDENT_ATTACK_REVIEW_PROTOCOL_V1.md
  - tools/attack/                        # 5 工具 + README
  - docs/reviews/P5_CLI_GENERATION_BINDING_INDEPENDENT_ATTACK_REVIEW_1.md
  - docs/reviews/HANDOFF.md              # 本文件
  - docs/reviews/REVIEW_F_02_POST_INTEGRATION_REVALIDATION_1.md 等既有未跟踪件
git_write_done: false
```

## 7. 维护规则

```yaml
update_trigger: 每完成一棒复核/收口包后，由该棒执行体更新本文件 §1 / §3 / §4 / §6
keep_short: 本文件是 POINTER；细节留在对应 docs/reviews/*_REVIEW_*.md
never: 不在本文件宣布 PASS/CLOSED 之外的策略结论，不复制完整报告，不替代任务卡授权
```
