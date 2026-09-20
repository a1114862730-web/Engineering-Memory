# EMH 独立攻击复核协议 V1（EMH_AP_V1）

```yaml
protocol_id: EMH_AP_V1
status: ACTIVE
applies_to: INDEPENDENT_REVIEW | INDEPENDENT_ATTACK_REVIEW | EXACT_RANGE_ATTACK_REVIEW
authority: 只约束"如何取证"，不授予任何写权限，不改变产品安全模型
frontdoor_pointer: 待 AGENTS.md 追加一行指针后生效（当前为空）
```

## 0. 目的

让"绿色测试"变成**可证伪的证据**，让"PASS"必须附机器事实。
本协议回答三件事，且只回答这三件事：

1. 被测代码**真的被执行了吗**（毒药哨兵）；
2. 边界是否真的**在副作用之前**（控制翻转）；
3. 测试有没有**偷偷碰生产**（宿主隔离）。

## 1. 绑定（每个报告必须绑定，缺失即视为未复核）

```yaml
BINDINGS:
  exact_range:   {base_exclusive, head_inclusive, expected_commit_count, expected_tree}
  poison_targets: [ {module, attr, test_id, expected_failure} ]
  control_flip:  [ {field, before, after, expected_abort_point} ]
  host_isolation_probes: [candidate_mutation_context, Installation.read, selected_cli_routes]
  ground_truth_reruns: [ {command, expected} ]
  red_classification: [ {test_id, class: THIS_PACKAGE | P2 | HOST_EXTERNAL, evidence} ]
  fix_refutation: "修复后必须用同一哨兵反证：哨兵命中且测试失败 → 修复真实生效"
```

## 附录 A — 毒药哨兵（POISON）

```yaml
A1_SENTINEL_FORM:
  required: 写命中日志 + os._exit(97)
  forbidden: assert / AssertionError / raise AssertionError
  reason: >
    raise AssertionError 会被被测代码的 `except Exception` 吞掉，或被 pytest 断言重写
    改写语义，产生"哨兵命中但测试仍通过"的假象。EMH_AP_V1 的首个落地案例
    （P5，Q1）正是此假阳性：6 个网关路由测试报告 NOT_EXERCISED。
  alternative_ok: 记录命中计数 + 返回伪造"放行"值（仅用于必须观察后续行为的场景，
                  且必须同时声明该放行值是伪造输入）
A2_VERDICT_RULE:
  PASS_EVIDENCE:        哨兵命中 且 该测试 FAILED   → 该断言依赖真实实现
  TEST_EVIDENCE_MASKED: 哨兵命中 且 该测试 PASSED   → 该断言依赖的不是真实实现
  CODE_NOT_REACHED:     哨兵未命中                  → 该测试不能作为该实现的证据
A3_STAGING:
  - 插件置于仓库之外（PYTHONPATH 注入），禁止改动被复核仓库内的任何测试文件
  - 哨兵须在"测试模块 import 完成之后"安装（pytest_collection_modifyitems），
    否则因 sys.path 尚未建立而 import 失败（P5 首轮第二个假阳性来源）
  - 逐个 test id 单跑；禁止用聚合 passed/failed 总数反推单个断言的真实性
A4_HARNESS_SENSITIVITY:
  先证明"毒药能杀死测试"，再采信其阴性结果：
  对被复核包自带的阳性控制（positive control）先做一次哨兵实验；
  阳性控制未被杀死 ⇒ 该毒药对本包无效，所有结论作废。
```

## 附录 B — 控制翻转（CONTROL FLIP / TOCTOU）

```yaml
B1_WINDOW: 在"判定 ALLOW 之后、副作用之前"翻动控制状态
B2_FIELDS: [control_revision, selection_id, guard_mode, store_path, first_write_permit]
B3_REQUIRED:
  - 副作用前中止（而非事后回滚）
  - store / canonical 0 字节变化（记录前后字节长度或哈希）
  - 中止原因码可复算，且指向"控制已变"而不是无关失败
B4_MUST_REPORT_LIMIT: >
  若某类翻转在结构上无法被检测（例如跨 generation 沿用同一 data_root，store 路径与
  绑定不变、只有 canonical 目标移动），必须作为"残余窗口"显式上报并归档到对应包，
  不得因为"测试全绿"而略过。
B5_FIXTURE_HONESTY: >
  若为构造场景而替换了 Installation / production_generation_status 等，
  必须逐项声明"被替换的真实层"，并声明哪些检查因此未被覆盖。
```

## 附录 C — 宿主隔离（HOST ISOLATION）

```yaml
C1_PROBES: [candidate_mutation_context, Installation.read, selected_cli_routes]
C2_RULE: >
  测试无显式设定运行根时，CLI/Gateway 可能解析到本机真实生产路径；
  一旦探针命中真实生产路径，该测试判 UNISOLATED，其结论不得作为策略证据。
C3_KNOWN_INSTANCE: >
  P5 的 NBF-1：测试建立了合成 world 但未设 EMH_RUN_DIR/EMH_DATA_ROOT，
  CLI 解析到真实 production candidate store，被新门正确拒绝 → 红测。
  属测试隔离缺陷，不是安全缺陷；修测试，不修门。
C4_READ_ONLY_PROOF: 只读命令必须证明"零生产路径咨询"，不得只看退出码
C5_ENVIRONMENT_FACTS: 受保护路径结论必须由机器给出（assert_acl/path_guard 实测），
  不得引用经验值（示例：某主机 D:\ 全链与系统 TEMP 未通过 assert_acl，
  仅 C:\Users\<user>\.emh-installation 通过 —— 属于该主机事实，非普遍事实）
```

## 附录 D — 可证伪与红测分类（FALSIFICATION）

```yaml
D1_RED_CLASSIFICATION:
  THIS_PACKAGE: 由本包改动直接导致（必须附父提交对照证据，例如
                `git show <parent>:<path>` 证明该失败模式在父提交不存在）
  P2:          受保护测试夹具/环境资格问题，与本包不变量不重叠（附不重叠论证）
  HOST_EXTERNAL: 主机/外部依赖导致，附机器事实
D2_NO_PLAN_AS_RESULT: 计划、意图、推断一律不得写成"已验证"
D3_FALSE_POSITIVE_DISCLOSURE: 复核过程中产生的假阳性必须记录（附录 A1/A3 即两例）
D4_FIX_REFUTATION: 修复轮必须用同一哨兵反证修复生效，禁止只以"测试变绿"收口
```

## 附录 E — 跨窗口连续性（DOSSIER）

```yaml
E1_DOSSIER: 每轮复核必须留下机器可读残留：区间、毒药靶点、哨兵结果、
            控制翻转结果、宿主隔离结果、红测分类、非阻断项
E2_READBACK: 新窗口必须"回读并重验"上一份 dossier（至少抽查一项重跑），
             不得直接沿用其结论；沿用即视为未复核
E3_LOCATION: 复核文档置于 docs/reviews/，harness 置于 tools/attack/（仓库内）,
             避免依赖仓库外目录
```

## 强制输出块

```yaml
RESULT:
EXACT_RANGE:
ATTACKS:                 # 逐项：observed / required / verdict
POISON_PROBE:            # 逐 target：hits / test_failed / verdict
CONTROL_FLIP:            # 逐 field：abort_point / bytes_written
HOST_ISOLATION:          # UNISOLATED 命中清单
FALSE_POSITIVE:          # 本轮产生的假阳性与其修正
RED_CLASSIFICATION:
NON_BLOCKING_FINDINGS:
MUTATIONS:               # 全 false 或逐项列出
GIT_STATUS:
NEXT_ACTION:
```

## 变更记录

```yaml
V1: 由 GOAL-EMH P5 CLI GENERATION BINDING 独立精确区间攻击复核 #1 提炼
    （哨兵 6/6、10/10、1/1 命中；M/N 全部 PRODUCTION_CONTROL_CHANGED；NBF-1 回归）
```

## 边界

```yaml
NOT_GRANTED: candidate approval | canonical write | git write | production write
             | selection/guard mutation | runtime restart | artifact rebuild
IS: 取证方法约束。它使 PASS 更难，而不是更容易。
```
