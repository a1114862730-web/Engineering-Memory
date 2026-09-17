"""RT-03 / IR-RT-04-A：真实旧/新兼容边界验证（替换原来的同义反复断言）。

原测试 `test_v02_store_remains_an_explicit_old_binary_fail_closed_boundary`
在 `pytest.raises` 里**抛出自己构造的异常**——它对产品零断言（独立复核已用变异
实验证实）。本模块改为驱动**真实的旧模块副本**（由 `git archive` 从父提交导出）
作为独立子进程，因此它验证的是产品行为，而不是测试自己的期望。

冻结的兼容语义（合同 `EMH_INSTALLATION_TRANSFER_PLAN_V1` 与既有实现一致）：
  * 新程序可读、可写旧存储；
  * **不认识新事件的**旧程序遇到含新事件的存储必须 fail closed（拒绝，而不是改写）；
  * 不通过删除新事件或重写 Journal 来制造"兼容"。

**兼容边界是机械的**：`STATE_COMMITMENT` 由提交
`e8c77a7 feat(runtime): trial v0.2 Journal-bound state commitments` 引入
（同一提交把它加入 `runtime/envelope.py` 的 `EVENT_TYPES`）。
因此"会拒绝的旧程序"定义为**该提交之前的版本**——本项目里即它的父提交。
（注意：`e8c77a7` 以及其后的一切版本都**认识**该事件，因此它们读写 mixed 存储是
**正确行为**，不是缺陷。审计阶段观察到的拒绝来自更早的 `d74593b7`。）

覆盖矩阵：
  引入前的旧 reader 读 v0.1   -> 打开成功
  引入前的旧 reader 读 mixed  -> 读写**都**拒绝，且拒绝前后 canonical 字节不变
  当前 reader 读 mixed        -> 打开成功
  当前 reader 读 v0.1         -> 打开成功

依赖：需要 `git` 可执行。旧版本由**格式引入提交的父提交**机械导出；若该提交不可用，
本模块**明确 skip**（诚实标注为环境缺口，不用假通过掩盖）。
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "console"))
sys.path.insert(0, str(ROOT / "tests" / "runtime"))

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.engine import JournalEngine  # noqa: E402
from runtime.state_commitment import COMMITMENT_EVENT  # noqa: E402

#: 引入 STATE_COMMITMENT 的提交（机械定位，不人工挑选）。
FORMAT_INTRODUCING_COMMIT = "e8c77a7"

DRIVER = r'''
import json, sys
from pathlib import Path
store = Path(sys.argv[1]); oldbin = Path(sys.argv[2]).resolve()
sys.path.insert(0, str(oldbin)); sys.path.insert(0, str(oldbin / "console"))
import runtime
out = {"runtime_loaded_from": str(getattr(runtime, "__file__", "?"))}
from runtime.engine import JournalEngine
eng = JournalEngine(str(store))
try:
    eng.open(); out["open_write"] = "OK"
except Exception as exc:
    out["open_write"] = "FAIL:%s" % type(exc).__name__
    out["open_write_msg"] = str(exc)[:200]
if out.get("open_write") != "OK":
    try:
        eng2 = JournalEngine(str(store)); eng2.open(read_only=True); out["open_read_only"] = "OK"; eng2.close()
    except Exception as exc:
        out["open_read_only"] = "FAIL:%s" % type(exc).__name__
        out["open_read_only_msg"] = str(exc)[:200]
else:
    try:
        eng.close()
    except Exception:
        pass
print(json.dumps(out, ensure_ascii=False))
'''


def _git(*args):
    return subprocess.run(["git", "-C", str(ROOT)] + list(args),
                          capture_output=True, text=True)


def _export_pre_format_version(dest):
    """Export the tree of the commit BEFORE the format was introduced.

    That is the mechanical definition of "an old program that does not know the
    new event"; any version at or after the introducing commit knows it and is
    therefore expected to read/write a mixed store.
    """
    rev = _git("rev-parse", FORMAT_INTRODUCING_COMMIT + "^")
    if rev.returncode != 0:
        return None
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    tar = dest.parent / "old.tar"
    r = _git("archive", "--format=tar", rev.stdout.strip(), "-o", str(tar))
    if r.returncode != 0:
        return None
    subprocess.run(["tar", "-xf", str(tar), "-C", str(dest)], check=True)
    # sanity: the exported tree must really lack the new event vocabulary
    envelope = (dest / "runtime" / "envelope.py").read_text(encoding="utf-8")
    if "COMMITMENT_EVENT" in envelope:
        shutil.rmtree(dest)
        return None
    return rev.stdout.strip()


def _run_old(oldbin, store):
    driver = oldbin.parent / "_driver.py"
    driver.write_text(DRIVER, encoding="utf-8")
    proc = subprocess.run([sys.executable, str(driver), str(store), str(oldbin)],
                          capture_output=True, text=True, timeout=300, cwd=str(oldbin))
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {"driver_output": proc.stdout[-400:], "driver_err": proc.stderr[-400:]}


def _mixed_world(root):
    """A real canonical store that already contains a STATE_COMMITMENT event."""
    canonical = root / "canonical"
    world = build_world(canonical)
    eng = world["eng"]
    eng.publish_state_commitment()
    events = list(eng.journal.events)
    assert any(e["event_type"] == COMMITMENT_EVENT for e in events), \
        "fixture did not produce a commitment event"
    eng.close()
    world["proj"].close()
    return canonical


def _plain_world(root):
    canonical = root / "canonical"
    world = build_world(canonical)
    events = list(world["eng"].journal.events)
    assert not any(e["event_type"] == COMMITMENT_EVENT for e in events)
    world["eng"].close()
    world["proj"].close()
    return canonical


@pytest.fixture(scope="module")
def oldbin(tmp_path_factory):
    dest = tmp_path_factory.mktemp("oldbin")
    rev = _export_pre_format_version(dest / "src")
    if rev is None:
        pytest.skip("PRE_FORMAT_COMMIT_UNAVAILABLE: cannot export a pre-%s module tree"
                    % FORMAT_INTRODUCING_COMMIT)
    return dest / "src", rev


def test_old_reader_opens_v01_store(oldbin, tmp_path):
    old, rev = oldbin
    canonical = _plain_world(tmp_path)
    out = _run_old(old, canonical)
    assert out.get("runtime_loaded_from", "").startswith(str(old)), \
        "the OLD modules were not the ones loaded: %r" % out
    assert out.get("open_write") == "OK", out


def test_old_reader_fails_closed_on_mixed_store_without_rewriting(oldbin, tmp_path):
    """旧 reader 必须拒绝含新事件的存储，且拒绝前后不改变 canonical 字节。

    注意：`writer.lock` 的持有者元数据（pid/时间戳）在任何打开写入时本来就会变，
    它不是事实内容；因此字节不变性针对**事实文件**（journal、两个 head、checkpoint）。
    """
    old, rev = oldbin
    canonical = _mixed_world(tmp_path)

    def factual_bytes():
        out = {}
        for name in ("events.jsonl", "journal_head.json", "checkpoint_head.json"):
            p = canonical / name
            if p.is_file():
                out[name] = p.read_bytes()
        for ckpt in sorted((canonical / "checkpoints").glob("*.json")):
            out["checkpoints/" + ckpt.name] = ckpt.read_bytes()
        return out

    before = factual_bytes()
    out = _run_old(old, canonical)
    assert out.get("runtime_loaded_from", "").startswith(str(old)), out
    assert out.get("open_write", "").startswith("FAIL"), \
        "old reader must refuse to OPEN a mixed store for writing: %r" % out
    assert out.get("open_read_only", "").startswith("FAIL"), \
        "old reader must refuse to OPEN a mixed store read-only too: %r" % out
    after = factual_bytes()
    assert before == after, "the refusing old reader changed factual canonical bytes"


def test_new_reader_opens_mixed_store(tmp_path):
    canonical = _mixed_world(tmp_path)
    eng = JournalEngine(str(canonical))
    eng.open(read_only=True)
    try:
        assert any(e["event_type"] == COMMITMENT_EVENT for e in eng.journal.events)
    finally:
        eng.close()


def test_new_reader_opens_v01_store(tmp_path):
    """新程序必须继续能读旧存储。"""
    canonical = _plain_world(tmp_path)
    eng = JournalEngine(str(canonical))
    eng.open(read_only=True)
    try:
        assert eng.head["last_event_sequence"] > 0
    finally:
        eng.close()


def test_new_writer_can_write_v01_store(tmp_path):
    """新程序对旧存储必须仍可**写**（合同：新读旧、新写旧）。"""
    from readmodel_fixture_world import make_memory  # noqa: E402
    from runtime.ids import new_event_id, ulid  # noqa: E402

    canonical = _plain_world(tmp_path)
    before = (canonical / "events.jsonl").read_bytes()
    eng = JournalEngine(str(canonical))
    eng.open()
    try:
        # clone a real, schema-valid entity that the world already contains
        template = None
        for ev in eng.journal.events:
            if ev["event_type"] == "ENTITY_CREATED" and ev["payload"]["entity_type"] == "MEMORY":
                template = ev["payload"]["entity"]
                break
        assert template is not None, "fixture world has no MEMORY to clone"
        entity = dict(template)
        entity["memory_id"] = "MEM-" + ulid()
        entity.pop("entity_digest", None)
        eng.append_event(event_id=new_event_id(), event_type="ENTITY_CREATED",
                         producer="INGESTOR",
                         payload={"entity_type": "MEMORY",
                                  "entity_id": entity["memory_id"],
                                  "entity": entity})
    finally:
        eng.close()
    after = (canonical / "events.jsonl").read_bytes()
    assert len(after) > len(before), "the new writer did not append to the old store"
