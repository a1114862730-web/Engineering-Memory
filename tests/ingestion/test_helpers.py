"""GOAL-EMH-3 ingestion 测试共享构造。

- build_ingestion_world(root)：build_world + 关闭 engine/projection
  （释放 writer 锁，pipeline 可以写模式打开同一 data_dir）；
- make_envelope(...)：sandbox-alpha 定向的合法 envelope 工厂；
- make_source_file(...)：真实文件 -> LocalFileAdapter 摄入用。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from tests.runtime.readmodel_fixture_world import build_world  # noqa: E402
from ingestion.envelope import build_envelope  # noqa: E402

T_SOURCE_REVISION = "2026-08-11T00:00:00Z"


def build_ingestion_world(root):
    """构建完整 canonical 世界并释放 writer 所有权（pipeline 可写）。"""
    world = build_world(root)
    world["eng"].close()
    world["proj"].close()
    return world


def make_envelope(world, source_bytes, *, source_type="TEST_RESULT", source_ref=None,
                  source_filename="source.txt", producer="INGESTOR",
                  requested_room_id=None, source_revision=None, **kw):
    """合法 envelope 工厂（requested_room_id 缺省 = sandbox-alpha ACTIVE room）。"""
    return build_envelope(
        source_bytes=source_bytes,
        source_ref=source_ref or "file:///test/" + source_filename,
        source_type=source_type,
        requested_room_id=requested_room_id or world["ids"]["active_room"],
        producer=producer,
        adapter_id="local-file-adapter-v1",
        adapter_version="0.1.0",
        source_filename=source_filename,
        source_revision=source_revision if source_revision is not None
        else T_SOURCE_REVISION,
        **kw)


def make_source_file(root, name, content):
    """写真实 source 文件（返回 Path；供 LocalFileAdapter 读取）。"""
    path = Path(root) / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return path
