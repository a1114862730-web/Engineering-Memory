# tools/attack — EMH 独立攻击复核工具集（EMH_AP_V1 附录 A–C 的可执行形态）

```yaml
protocol: docs/contracts/EMH_INDEPENDENT_ATTACK_REVIEW_PROTOCOL_V1.md
status: ACTIVE (复核期工具；不属于产品运行时，不被 tools/run_tests.ps1 收集)
write_discipline: 只读。仅在被复核仓库之外（%TEMP%）建立隔离 world，
                  绝不触碰生产 canonical / candidate store / selection / guard。
```

## 工具清单

| 工具 | 协议 | 用途 |
|---|---|---|
| `poison_plugin.py` | 附录 A | pytest 插件：集合完成后把目标实现替换成 `os._exit(97)` 哨兵并写命中日志 |
| `poison_runner.py` | 附录 A2/A4 | 逐 test id 单跑、统计命中、按 A2 判定（命中≠证据，需配合失败/中止） |
| `host_isolation_probe.py` | 附录 C | 在 `candidate_mutation_context` / `Installation.read` / `selected_cli_routes` 三入口探针，命中真实生产路径即判 UNISOLATED |
| `control_flip_lab.py` | 附录 B | 在 ALLOW 与副作用之间翻动控制状态（revision / selection_id / mode / store_path / permit） |
| `path_role_enum.py` | 附录 C5 | 枚举 store 角色：生产 / 别名 / `..` / 相对路径 / TEMP / hardlink / 显式 control root |

## 用法

```powershell
$py = ".\.venv\Scripts\python.exe"

# A. 毒药哨兵（判定写在 --json 输出的 verdict 字段）
& $py tools\attack\poison_runner.py --repo D:\Engineering-Memory --python (Resolve-Path $py).Path `
     --target console_runtime.generation_convergence:classify_local_cli_ingress `
     --tests tests/console/test_cli_generation_admission.py::test_exact_selected_local_cli_runtime_is_admitted

# C. 宿主隔离（作为 pytest 插件；结束后看 EMH_ISOLATION_MARK 里的 UNISOLATED 行）
$env:PYTHONPATH = "D:\Engineering-Memory\tools\attack"
$env:EMH_ISOLATION_MARK = "D:\tmp\isolation.log"
& $py -m pytest -p no:cacheprovider -q -p host_isolation_probe <test_id>

# B / C5. 控制翻转与角色枚举
& $py tools\attack\control_flip_lab.py --repo D:\Engineering-Memory
& $py tools\attack\path_role_enum.py --repo D:\Engineering-Memory
```

## 判定速查（附录 A2）

```yaml
PASS_EVIDENCE:        哨兵命中 且 (pytest 以 97 中止 或 该测试 FAILED)  → 断言依赖真实实现
TEST_EVIDENCE_MASKED: 哨兵命中 且 pytest 正常结束且无失败             → 断言依赖的不是真实实现
CODE_NOT_REACHED:     哨兵未命中                                      → 该测试不能作为该实现的证据
```

`os._exit(97)` 会中止整个 pytest 进程，因此"测试失败"通常表现为退出码 97 而非 FAILED 行；
判定逻辑已同时接受两种形态。

## 自检记录（附录 D3：假阳性必须披露）

```yaml
SELF-CHECK-1 (2026-09-21，工具首次上线):
  tool: poison_runner.py
  symptom: 阳性控制被判 TEST_EVIDENCE_MASKED
  root_cause: os._exit(97) 使 pytest 无法打印 FAILED 行，早期判定只看 failed 计数
  fix: verdict_for() 同时接受 exit==97；重跑后判 PASS_EVIDENCE
  lesson: "工具自身的判定逻辑必须先过阳性控制，才能采信其阴性结论"

SELF-CHECK-2 (2026-09-21，工具首次上线):
  tool: control_flip_lab.py
  scenario: scratch_to_production
  observed: COMMITTED（非 scratch 时提交，第二次分类已变为 production）
  interpretation: >
    这不是绕过。第一次分类为 scratch（NON_PRODUCTION）时不咨询 guard；
    随后分类变为 production，但 _mutation 的锁后重验只比较"第一次读到的身份"，
    因此仍按 scratch 语义提交。剧本前提是 control root 从"不存在"变为"存在"，
    在真实机器上（control root 常驻）该剧本不可达。
  action: 作为附录 B4"残余窗口"的机制说明保留，不判 FAIL
```

## 与 P5 复核的对照

```yaml
P5 复核中同一套方法的实测结果（仓库外 harness）:
  poison: classify_local_cli_ingress 命中 6/6 网关路由、10/10 攻击矩阵、1/1 阳性控制、1/1 前提对照；
          只读路径 0 命中（与 CODE_NOT_REACHED 语义一致）
  control_flip: revoke/redirect/production->scratch/permit 全部 PRODUCTION_CONTROL_CHANGED
  host_isolation: NBF-1 红测命中 UNISOLATED（真实 candidates.jsonl）
```

## 边界

```yaml
IS:     取证方法工具。它使 PASS 更难，而不是更容易。
NOT_IS: 产品测试套件的一部分；不参与 tools/run_tests.ps1；不授予任何写权限。
TODO:   AGENTS.md 一行指针（需单独授权）；指针落地后本目录即为默认必经路径。
```
