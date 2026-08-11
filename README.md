# Engineering Memory Hub — GOAL 0

> 验证一个问题：**一个完全新的 ChatGPT 会话，在没有旧聊天上下文帮助的情况下，
> 能否通过一个稳定 Front Door，找到正确的 Room、当前事实、历史事实、supersession 和 provenance？**

当前工作模式：`MEMORY_WORK`（见 [work_mode.json](work_mode.json)）

---

## 机器锚点（Front Door）

```text
EMH_FRONTDOOR_V1
```

- Schema：`EMH_SCHEMA=0.1`（实验 Schema，正式 v0.1 属于下一 Goal）
- 当前 Active Room：`EMH_ACTIVE_ROOM=project:sandbox-alpha`
- 当前快照：`EMH_SNAPSHOT=EMH-SNAP-0001`
- 校验状态：`EMH_VALIDATION=PASS`（fixture schema 与结构校验，见 tests/goal0/validate.py）

Front Door 完整入口位于 [readmodel/engineering-memory-catalog/README.md](readmodel/engineering-memory-catalog/README.md)。
定位方式：**repository + unique marker**，不依赖记住某个具体文件名。

---

## 目录导航

| 路径 | 内容 |
|---|---|
| [docs/GOAL0_READ_PATH_TEST_PLAN.md](docs/GOAL0_READ_PATH_TEST_PLAN.md) | 固定测试问题 Q1-Q10 与期望答案（评测基准） |
| [readmodel/engineering-memory-catalog](readmodel/engineering-memory-catalog) | Catalog：房间注册、知识地图、关闭房间摘要 |
| [readmodel/engineering-memory-room-sandbox](readmodel/engineering-memory-room-sandbox) | Sandbox Room：memories / decisions / timeline / provenance |
| [fixtures/goal0](fixtures/goal0) | 24 条人工 fixture（答案已知的人造测试数据）与期望答案 |
| [tests/goal0](tests/goal0) | 校验脚本与 ChatGPT Read Path Matrix |
| [sandbox](sandbox) | 本地实验载体（未整理输入区说明） |

## 核心规则（GOAL 0 实验范围）

- `GLOBAL + ACTIVE Room` = 默认 Detail Search 空间。
- `CLOSED Room`：Catalog 可发现、Summary 可读、Detail 默认不进入普通检索。
- 本轮不安装任何外部服务（TencentDB / Mem0 / Hindsight / Graphiti / Cognee / MFS / 向量库 / MCP 全部 HOLD）。
- 现有项目仓库为 READ_ONLY_SOURCE，本轮不修改、不提交。
- 不读取/不复制 secrets、token、credentials；不导入真实历史聊天。
