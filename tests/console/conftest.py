"""GOAL-EMH-9 Console 测试共享 fixture。

复用 tests/runtime/readmodel_fixture_world.build_world 构造真实 canonical
世界（Journal + Checkpoint + bound SQLite Projection），在其上运行
WriteLoop / RecallEngine / API 测试。

世界（project:sandbox-alpha + GLOBAL + CLOSED sandbox-beta）：
- 历史链 MEM-A --SUPERSEDES--> MEM-B（MEM-B STALE）
- 决策链 DEC-A --SUPERSEDES--> DEC-B
- 争议对 MEM-X CONTRADICTS MEM-Y
- CLOSED Room: MEM-CL（默认 Detail 排除）
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

_WORKSPACE = Path(__file__).resolve().parents[2]  # D:\Engineering-Memory
if str(_WORKSPACE) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE))

sys.path.insert(0, str(_WORKSPACE / "tests" / "runtime"))

from readmodel_fixture_world import build_world  # noqa: E402

QUANT_DOC = r"D:\quant-research-workbench\docs\PROJECT_POSITIONING.md"

# 不同 source 内容（每 candidate 一个独立源文件；dedup 只认字节 identity，
# 同文件二次 prepare 会 DUPLICATE_SOURCE——冻结语义，测试必须避开）
_SOURCE_TEXTS = [
    "量化研究工具链采用 Python + pandas + numpy 主栈，回测框架为自研事件驱动引擎。",
    "数据层统一由 Parquet 存储，日频数据按 (symbol, date) 分区。",
    "因子库与回测框架解耦，因子以独立包形式注册。",
    "风险模型每季度重新校准，基准为沪深300 指数。",
    "交易信号生成严格依赖收盘后数据，禁止盘中信号。",
    "组合优化目标为最大化夏普比率，约束为行业中性。",
    "回测必须使用点对点攘合，禁止使用日收盘价近似。",
    "绩效归因按 Brinson 模型拆分为配置与选股效应。",
    "实盘前必须通过至少 100 次参数扰动鲁棒性检验。",
]


@pytest.fixture(scope="module")
def world():
    """真实 canonical 世界（module 级；WriteLoop approve 会追加事件）。"""
    tmp = Path(tempfile.mkdtemp(prefix="emh_console_test_"))
    w = build_world(tmp)
    w["tmp"] = tmp
    # 释放写锁（approve 的 pipeline._commit 需要重新获取 single-writer 所有权）；
    # head 快照保留给测试断言使用
    w["head"] = dict(w["eng"].head)
    w["eng"].close()
    # 构建 FTS 索引（FTS discovery 是 Recall L2 的发现信号）
    from runtime.fts5_discovery import Fts5DiscoveryIndex
    fts = Fts5DiscoveryIndex(str(tmp))
    fts.rebuild()
    fts.close()
    # 生成独立 source 文件（内容唯一 -> source_content_hash 唯一）
    src_dir = tmp / "sources"
    src_dir.mkdir(exist_ok=True)
    w["sources"] = []
    for i, text in enumerate(_SOURCE_TEXTS, 1):
        p = src_dir / ("quant_evidence_%02d.md" % i)
        p.write_text(
            "# Quant Evidence %02d\n\n%s\n" % (i, text),
            encoding="utf-8")
        w["sources"].append(str(p))
    yield w
    w["eng"].close()
    w["proj"].close()
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture(scope="module")
def loop(world):
    """绑定世界的 WriteLoop（run 目录在临时空间，不污染 console/run）。"""
    from console_runtime.write_loop import WriteLoop
    run_tmp = world["tmp"] / "run"
    run_tmp.mkdir(exist_ok=True)
    return WriteLoop(
        canonical_root_dir=str(world["data_dir"]),
        run_dir_path=str(run_tmp),
        readmodel_dir_path=str(world["tmp"] / "readmodel"))


@pytest.fixture(scope="module")
def recall_engine(world):
    from console_runtime.recall import RecallEngine
    return RecallEngine(str(world["data_dir"]))


def journal_snapshot(root):
    """journal bytes + head + checkpoint 快照（不变性断言用）。"""
    root = Path(root)
    journal = root / "events.jsonl"
    return {
        "bytes": journal.stat().st_size if journal.exists() else 0,
        "head": (root / "journal_head.json").read_text(encoding="utf-8"),
        "checkpoint": (root / "checkpoint_head.json").read_text(encoding="utf-8"),
    }
