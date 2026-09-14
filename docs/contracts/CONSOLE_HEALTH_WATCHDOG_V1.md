# Console 健康探测与 Watchdog 结果合同

本合同仅覆盖 Console `console_runtime.server` 与 `resident.py`。MCP Gateway、
Tunnel、安装转移、Actor/Project/Credential authority、Canonical 校验与写入权限不变。

## 三种事实

1. **进程存在性**：读取正式 Scheduler 目标、PID 文件、进程创建时间/可执行文件/
   主体/实际参数、监听 PID；缺证据返回 UNKNOWN，错误实例不能提供恢复证明。
2. **应用响应能力**：`GET /api/ready?nonce=<32 lowercase hex>` 在同一个 Console
   FastAPI event loop 执行，返回请求 nonce、服务名、PID、incarnation、源码 Console
   根、运行根、Canonical 根。返回值不包含业务健康结论，不读取 Journal、Candidate
   全量快照或 Receipt 历史。客户端禁代理与重定向，并将结果绑定独立 OS 观察；探测
   前后身份变化则拒绝。实例标识不是凭证，也不是新增认证体系。
3. **业务完整健康**：`GET /api/health` 继续调用唯一 `health.build_health`，保留
   Canonical、SQLite、FTS、readmodel、Candidate 与历史审计必要校验及原报告字段。
   ready 成功不能覆盖 health 的 ERROR 或 HTTP 失败。

## 完整 health 调度

每个 Console app 最多有一个实际深检查。独占单工作线程等待一个按需创建、检查结束
即退出的子进程；子进程调用原 build_health 并新建既有只读会话，没有监听端口、
守护循环或重启能力。这样 CPU 密集 replay 不占用 Console 主解释器的 GIL。
不将 SQLite/Canonical 对象跨请求传递，不复制业务内核，不改变
Canonical 并发权限。普通同步 API 继续使用原 AnyIO 执行池。ready 由同一应用
event loop 直接处理，主应用 event loop 不响应时探测必须失败。

深检查运行期间的新 health 请求立即得到 `503 DEEP_HEALTH_BUSY` 与 `Retry-After: 3`，
没有等待队列。单个 HTTP 等待预算为 120 秒，到时返回 `504 DEEP_HEALTH_STILL_RUNNING`；
这不是业务健康结果，也不是后台工作终止证明。客户端取消、断连或等待超时都不释放
运行中的名额。工作真正完成/异常后才能接收下一次检查；异常仍通过原错误路径返回。
服务关闭后禁止新增工作；已运行检查仍按下述有界生命周期完成。此边界不承诺修复
任意慢普通查询自身的 replay 成本。

### B2 Correction #1：隔离 worker 生命周期

时间预算在测试中冻结：从 spawn 前的 monotonic 时点开始，结果等待最多 110 秒，
最终清理最多 5 秒，总内部 deadline 为 115 秒，保留 HTTP 120 秒上限及调度余量。
提前收到 payload、EOF、异常退出或非法消息时立即进入清理，不等待完整结果预算。
完整接收在专用 IPC reader 中进行；监督线程不调用可能无界的 `recv()`，因此仅
pipe 可读但消息不完整也不能阻塞 deadline 检查。deadline 到达产生
`504 DEEP_HEALTH_WORKER_DEADLINE`，不会伪造业务健康结果。

清理只作用于本次创建的 deep-health Process 对象：最多自然等待 0.5 秒，仍未退出
则 terminate 并有界 join，必要时一次 kill/join。所有等待共用剩余 cleanup budget，
不逐步追加完整预算。确认 child 退出并 reap，等待 IPC reader 退出，关闭 IPC 和
process handle 后 future 才能完成、名额才能复用。取消/断连/外层 HTTP timeout
均不取消这个 supervisor，也不提前释放名额；没有隐藏队列或脱离监督的重试任务。
worker 使用 spawn，daemon 标志只禁止其再创建 multiprocessing 子进程，不增加
任何常驻服务；当前目标调用链不创建其他进程。

清理异常但最终资源均已回收时记录脱敏 `DEEP_HEALTH_CLEANUP_RECOVERED` 诊断。
若 OS 拒绝终止、join 或 handle close，使回收无法确认，则 supervisor 有界失败，
保留资源所有权，后续请求明确返回 `503 DEEP_HEALTH_CLEANUP_UNCONFIRMED`。
该状态是可诊断的 fail-closed quarantine，不能误报恢复或允许第二个 worker。
预算依赖 OS 的进程创建/终止与 handle 操作正常返回；不声称能从任意 OS 故障恢复。

### B2 Review Follow-up #1：请求结果与后续准入

request outcome 与 subsequent admission state 是两个正交维度：当前请求为什么失败，
不决定下一次 worker 是否可以启动。独立的 retained quarantine record 在原 executor
线程内、owner future 完成前发布；future 的 exception type 不再是隔离状态的唯一来源。
`HealthWork.future` 仍是当前 slot 的 owner reference，准入检查、submit 和 future 发布
之间没有 await；cleanup 不清空 owner，不写回 READY，不引入新的生命周期管理器。
准入先读取一次 owner completion，再读取 quarantine；若工作在读取间完成，最多
保守拒绝一次 BUSY，不能把旧的无隔离观察与更新的 completed 状态组合成错误放行。

| 场景 | 当前响应 | 后续准入 |
| --- | --- | --- |
| 健康成功且清理确认 | 200 原 health 结果 | 允许 |
| worker 仍在执行 | 原请求继续 | 503 DEEP_HEALTH_BUSY |
| worker deadline + cleanup confirmed | 504 DEEP_HEALTH_WORKER_DEADLINE | 完成后可复用 |
| worker deadline + cleanup unconfirmed | 504 DEEP_HEALTH_WORKER_DEADLINE | 503 DEEP_HEALTH_CLEANUP_UNCONFIRMED，不创建新 worker |
| 已处于 terminal quarantine | 503 DEEP_HEALTH_CLEANUP_UNCONFIRMED | 不创建新 worker |

deadline 与 cleanup-unconfirmed 同时发生时必须保存两项事实：当前 future 保留
HTTPException 504，内部隔离记录保留清理原因和未确认释放的资源；不能用清理异常
将该响应覆盖成 generic 500。对于没有 deadline 的其他错误路径，原异常行为保留。
terminate 与 kill 均失败且 child/reader 仍存活时，禁止强行 close receiver/process、
丢弃 owner 或假装资源已释放。终态不自动衰减，也不因稍后资源状态改变而自动恢复。

后续 503 保持 JSON `detail: DEEP_HEALTH_CLEANUP_UNCONFIRMED`，通过现有 HTTP
响应头提供无需日志的诊断：`X-EMH-Health-State` 为上述状态，
`X-EMH-Health-Terminal: true`，`X-EMH-Health-Cleanup-Reasons` 为清理操作标签与
异常类型（或 `resources_still_active`），不包含异常原文、路径或业务 payload。
已持有 Process 对象可提供 PID 时附带 `X-EMH-Health-Worker-Pid`；该数字仅作诊断，
不是不可变 worker identity，不用于 OS 重新查找、终止或准入判断。
终态 503 及其关联的 deadline 504 均省略 `Retry-After`：没有“三秒后自动恢复”承诺。
BUSY、外层等待超时和清理已确认的 deadline 路径保留既有 Retry-After 行为。

受控终止权限仅限该只读 worker：`build_health` → read-only CanonicalSession /
CandidateStore / Receipt 文件读取，无 writer lock、Pipeline commit、Canonical 写入、
credential 或 Scheduler 身份。禁止终止 Console resident、Gateway、Tunnel、
Scheduled Task resident 或其他服务。

Windows 验收包含真实 spawn 的无 payload 且 pipe open、EOF、异常退出、非法消息、
payload 后仍存活、spawn/cleanup 故障、取消、HTTP timeout 与下一次名额复用。
process handle 证据记录该句柄实际成功的 CloseHandle 调用；不能事后查询可能被
Windows 复用的整数句柄。旧进程退出与无后代独立检查。数据零副作用验收只使用
测试副本，先封存其 WAL 再取基线，在真实 SQLite/FTS 只读会话打开后注入停滞；
终止后比较 Canonical、SQLite、FTS、Journal、checkpoint、Candidate/Receipt 全文件
哈希及 WAL/SHM 文件集合。仍有 live WAL 的副本，其既有 SHM 读锁元数据可因正常
只读访问变化，不能把这种副本误称为静态字节基线；该现象不授权修改 Canonical 内核。

预定隔离验收预算：轻量探测和小型真实 Canonical fixture 上 `/api/projects` 各 3 秒；
完整 health 人为持续超过 3 秒和实际合法 FULL_REPLAY 时仍验证 ready 与普通 API。
性能数字必须同时标注数据规模、执行类别、HTTP 状态与是否注入故障；不得将
fixture 响应时间直接外推为生产历史规模的普通查询耗时。
完整历史规模的普通查询先测独立耗时，并行验收预算为该耗时的 1.25 倍加 2 秒；
此预算检查深 health 引入的额外等待，不代表普通查询自身已满足交互速度目标。

## Watchdog 结果与计数

`HEALTH_TIMEOUT_SECONDS=3`、`BACKOFF_SECONDS=600` 和 Scheduler `IgnoreNew` 保留。
每次检查最多一次正式 `schtasks /Run`。请求前持久化意图及退避时间；记录 rc 后
进行最多 12 秒结果观察，不追加请求、不停止任务、不新增强杀恢复路径。

| 结果 | 证据及含义 |
| --- | --- |
| `healthy` | 目标身份一致，应用响应探测通过 |
| `START_REQUEST_INTENT_RECORDED` | 已持久化请求意图；尚不声称请求已经送达 |
| `START_REQUEST_RETURNED` | 正式启动命令返回，记录 rc；不能等同进程已创建 |
| `scheduler_ignored` | 当前请求时点以后的 Scheduler 结果为 `0x800710E0`，尚未得到恢复证明 |
| `existing_instance_unresponsive` | 原身份仍存在，应用持续不响应；保留人工维护边界 |
| `original_instance_recovered` | 原 PID 和创建身份未变，应用恢复响应 |
| `existing_instance_discovered` | 后来发现的正确就绪实例创建于请求之前，不计入新启动或真实重启 |
| `new_instance_ready` | 请求前确认没有实例，随后正确新实例及其应用就绪 |
| `restart_confirmed` | 原正确进程身份被新的正确身份取代，且新应用就绪；目标配置绑定不得变化 |
| `start_request_failed` | 请求 rc 非零且未观测到就绪；仍保留不确定结果供后续读取 |
| `wrong_instance` / `target_unknown` | 身份不符或无法绑定；不能记成功，目标未知时不启动 |
| `scheduler_disabled` | 已注册目标禁用，不发启动请求 |
| `result_unknown` | 有界等待内没有充分结果证据；保留 pending，下次先观察再行动 |
| `state_unknown` | 状态文件不可读/非法；不得清空历史计数后继续启动 |

只对 `restart_confirmed` 累计 `confirmed_restart_count`；无实例的确认启动另记
`confirmed_start_count`。`start_request_count` 是尝试数，`accepted_start_request_count`
仅表示命令 rc=0。即使 rc 非零，后续独立证明的恢复也按实际身份分类，不从 rc 推导。
pending 在后续监督周期收到同一/新实例恢复证据时才解除，不能把延迟就绪丢成假失败。
新启动或真实重启还要求 OS 创建时间不早于本次请求意图时间；仅 PID 文件重新出现
不足以证明进程刚创建。成功观察也留存 Scheduler 原始结果，因此原实例恢复与
IgnoreNew 的 `0x800710E0` 可以同时记录，而不相互覆盖。

旧 `restart_count`、`last_restart_at`、`last_ok_restart_at`、`failure_count` 原值冻结保留；
迁移语义为 `V2_LEGACY_RESTART_COUNT_FROZEN_START_REQUESTS`。历史真实重启数为
`historical_actual_restart_count: null`，不可重建时维持 UNKNOWN。新增计数从
`evidence_started_at` 起点累计。历史 1,522 是被误记成功的启动请求，不是 1,522 次
真实重启；后续旧代码产生的增量也不能自动改写为真实重启。

## 候选与发布边界

`api.py`、`resident.py` 与复用的 `windows_installation.py` 已在既有制品闭集中。
源码测试、制品闭包检查、artifact-only 入口验证与生产验收分别报告，不能互相替代。
源文件在磁盘更新不证明旧 Console PID 加载了新代码。B2 不操作生产、不改变阈值；
与 A 的 `health.py` 接口汇合后必须在同一个组合版本重新验证。
