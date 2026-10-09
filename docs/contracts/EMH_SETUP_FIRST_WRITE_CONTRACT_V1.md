# Setup 首写授权增量 V1（隔离开发候选）

本增量由 Installation 唯一控制者实现。它增加控制状态责任，不代表原合同零变化，也不代表已对 R6 生效。

## 状态与正式入口

- 原 Selection V1、pending=null、split_setup 保持不变，直到正式 Setup 已形成当前完整的项目 Genesis。当前 Candidate 路径必须不存在。此事实只描述当前可观察状态，不证明历史从未写入。
- 已选择制品的本机控制入口：emh installation initialize-setup-writes --control-root ... --project-id ... --operation-id <32hex> --expected-control-sha256 <sha256>。
- setup run 可显式传入 --write-operation-id 和 --expected-control-sha256，在原初始化与读回完成后调用同一 Installation 方法。操作身份/摘要参数本身不授予权限：仍须真实 Owner SID、选定的受保护制品执行载体、根绑定、当前完整状态及锁证明。
- 一次原子 CAS 将 V1 转为既有 V2 的 guard.local_write 明确子类型，分类 V2_SETUP_WRITABLE。没有新控制版本、常驻 lease、凭据或另一个 writer。
- 首写阶段新增 V1_SETUP_WRITE_ESTABLISH、V2_SETUP_WRITE_PROMOTE_FULL，两项历史保持。前向衔接另增 V2_SETUP_FORWARD_PREPARE、V2_SETUP_FORWARD_ADVANCE。既有 42 项不删除、改名或合并；当前总数 46，其中 production 43、bootstrap 1、reserved-denied 2。历史 overlay 及先前 44 项阶段事实保留。
- local_write 绑定 schema、operation_id、原 control 摘要、完整 selection 摘要、控制/安装/资源/数据/运行/配置目录物理身份，以及初始项目/Room/checkpoint revision/head 摘要。
- 同一操作重复调用仅在绑定一致且当前完整性仍可证明时返回 written=false。控制提交后崩溃/响应丢失须先回读；原 operation + source digest 可合法确认已生效结果，不能换身份掩盖未知效果。

## 写入与锁

初始化持有 Installation → Candidate → Canonical 三把真实 WriterLock；后两把为非阻塞获取，竞争拒绝并释放，不强拆。只有单一控制 writer save() 能持久化，并在锁内重新验证原控制摘要、选定执行载体、当前 Genesis 和目录身份。初始化不手建空 Candidate 文件；首次追加仍由 CandidateStore 原 O_CREAT 路径完成。

普通写入每次核验 local_write、当前 SID、制品、根、完整 Canonical 和 Candidate 数据；Candidate 锁前和锁内仍执行原 admission recheck。普通 Receipt 使用原 Gateway → WriteLoop → IngestionPipeline → Canonical。local_write 的 Gateway 提交复用已有 first-write-scope 生命周期锁，前向操作以相同锁先排除未结束提交，再取得 Installation → Candidate → Canonical 锁；不把 Candidate 单锁当作整个提交已结束。已准备实体的 ID + 原 review-packet digest 允许覆盖“Canonical 已提交、Candidate 尚未发布 APPROVED”的合法间隙，不从人工自报猜效果。该比较使用既有 ingestion.approval 的实体摘要定义。

缺 Candidate 只在当前纯 Genesis 时可保持待首次创建；已有业务而 Candidate 缺失、完整行损坏、部分尾、未提交 Journal 尾、根漂移、物理别名、未知文件或状态均拒绝，不修剪、不恢复、不伪装空库。

Windows 的控制记录原子替换若遇到访问/共享/锁拒绝（5/32/33），既有控制 writer 可在原锁内短时等待普通读者释放：每次重试前必须重验临时文件和原目标的物理身份及完整字节均未变化，并受一秒重试期限及调用方更早的操作 deadline 限制。提交已发生但响应丢失、对象消失或未知变化均不重放；持续拒绝仍传播原异常。其他错误和非控制记录不获得该重试，权限、锁、CAS 与持久化路径保持。

本地准入验证实际选定进程载体和模块位置；transport 名称不是授权。MCP 身份认证、Actor/Project membership、Room唯一解析及来源摘要继续成立。MCP 外层仅由服务端固定 Receipt 注册路由选择 Setup 分支，Candidate/Relation 不获得该能力。继续读取真实 runtime contract、匹配 selected manifest，并使用原 external ingress attestation 分类器；缺失、旧协议或不匹配 header 仍拒绝。local_write 不证明网络来源。测试通过真实 ASGI HTTP/MCP ClientSession 与注册工具执行两条不同 Receipt 及全文读回，未启动实网服务；保护载体/OS边界替代层另列。

## FULL 前向边界

旧路径反例保留：request("start") 仍拒绝 local_write 的任意 pending/WRITE_BLOCKED；prepare_v2_rollout 仍只接受原 V1 来源；原 recover-cold/activate/first-write 仍要求 PURE_LEGACY。新流程不借用旧出生证明、不 flatten、不修改旧全局 store token validator。

新流程只接受同一 Installation、相同 Owner/selection/制品/根、已存在业务且每个 Candidate 已 APPROVED 并带 Canonical 引用的完整 V2 链。尚无首笔业务的 Genesis 明确返回 SETUP_FORWARD_BUSINESS_CHAIN_REQUIRED，不混入此流程。当前版本不更换制品或根；制品升级仍走独立正式生命周期。

公开入口依次为 `emh installation prepare-setup-full`、`advance-setup-full`、`setup-full-status`、`promote-setup-writes`。准备传入 operation-id、expected-control-sha256、expected-revision 和 setup-tunnel-plan 文件；后续推进/提交继续携带相同 operation-id 及最新摘要/revision。Tunnel 输入仅为既有公共引用和依赖身份，不承载密码。

| Intent | 来源 → 目标 | 可改变字段 | 额外机器证明 |
| --- | --- | --- | --- |
| V2_SETUP_FORWARD_PREPARE | V2_SETUP_WRITABLE → V2_SETUP_FORWARD | pending、guard.local_write/generation/mode/revision | 稳态源、原摘要/revision、数据及根身份、选定载体、停止/无 runtime-owner、任务计划 |
| V2_SETUP_FORWARD_ADVANCE | V2_SETUP_FORWARD → 同态 | pending、guard.revision | 每次仅下一效果 planned→intent 或 intent→observed；重算数据/制品/任务计划和真实效果 |
| V2_SETUP_WRITE_PROMOTE_FULL | V2_SETUP_FORWARD → V2_COMMITTED | pending、guard.mode/revision、setup_full_completion | 九项效果明确、同数据身份、真实三角色/依赖 convergence |

pending.kind 固定为 setup_full；阶段闭集为 prepared/effects/ready。内含原 local authority、source control 摘要/revision、相同 target、原 boot、Tunnel 引用、三角色 XML/identity 及九项有序效果：gateway/console/tunnel 各 register，随后各 enable，再各 start。普通 CLI/MCP 在原准入门拒绝；Candidate 锁内仍再检验。旧 intent 不能创建、推进或清除新 pending。

数据证明绑定 Candidate 物理文件身份、完整字节摘要/大小、行数、链头/序号及完整性；Canonical journal/head/checkpoint/source 文件集合的身份、大小和字节摘要经确定性聚合绑定。源内容摘要另与原 review packet 核对，原 Room/Genesis 保持。每阶段重算，不把磁盘路径同名视作同对象。证明存摘要而非业务正文，保持控制记录有界。

准备要求旧 runtime/launch 记录不存在、runtime-owner 可取得、监听者不存在、目标 Task 无实例且禁用、固定 legacy Tasks 不可重启且无实例。已有 V2 源不需要格式迁移或伪造第一次 V2 写入，亦不凭“已 V2”跳过在途提交和进程排除。此版本要求同 boot；途中重启保留阻写并返回 BOOT_CHANGED，不自动恢复或重放。

每项外部动作先 CAS 保存 intent，再调用原 Scheduler，之后观察实际身份。Gateway 启动仅发起一次，不在持父锁时等待子 readiness；原 run_controller 在专用 pending 下保持 WRITE_BLOCKED，使用原 suspended child、launch/runtime 记录、所有权/readiness 校验。子控制器只发布启动完成证据，无权解除阻写；末端仍由 promote_setup_writes 调用原 production_generation_status 决定。Tunnel attestation 是既有 V3 格式；Setup 分类只识别其有界闭集结构，运行身份和 carrier 字节仍由原 convergence 独立复核。

同操作恢复：register/enable 的明确原状态返回 NO_EFFECT，可在身份相同下重试；已观察匹配结果返回 COMMITTED 并只补记 observed。start intent 后即使 Task 处于停止，也无法排除“已运行后退出”，返回 UNKNOWN，不再次 start。已有 live Gateway 必须通过原 observe_v2；不能用 Task running 单独确认。最终提交保存 setup_full_completion 的源操作、源 authority/数据/效果/目标 generation 摘要；响应丢失可按相同 operation 回读 COMMITTED。无自动 rollback/cancel，未知效果保留原 pending 和阻写。

setup_full 的前台 advance、后台 launch 与 readiness 末锁，各自使用不超过 5 秒的绝对取锁期限，等待真实 WriterLock 正常释放；这不是整个启动流程的总时限，也不改变旧生命周期的默认取锁语义。前台取锁后仍核验调用方的 operation、revision 与 control 摘要；后台两处末锁重新核验完整 control、原始字节摘要及同操作的数据/根/计划证明。等待期间的真实状态漂移或期限耗尽仍拒绝，保留阻写和未知效果，不重复 start。

setup_full 控制器出错后，恢复分支若无法取得控制锁，不得以第二个锁错误覆盖原始启动错误：原异常继续向外抛出，次生取锁异常作为显式 cause 保留。此路径不签发新的恢复权限，不强拆锁，不写未经证明的恢复状态。独立屏障证明的是本包确定的竞争机制，不据此回填 full5 历史失败的缺失原因。

## 当前验证与限制

本候选测试将 OS ACL/SID、Scheduler/进程/版本探测及选定 CLI 进程观察替换为显式 fixture。前向贯通使用真实制品目录字节校验、原 run_controller、运行记录写入/读回、guard、convergence、末端提交与业务链；没有 mock CONVERGED 或拼接 control。控制提交后 exit97 使用真实子进程；新效果边界还使用显式响应丢失注入，具体覆盖以最终测试证据为准。隔离通过不等于真实 R6、三角色部署、制品构建、生产激活或父 Goal 完成。
