"""Runtime Capture Crash & Concurrency 测试（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §50/§52）。

Crash recovery（§50）：
- .partial 临时残留 / 损坏 pending 文件不得阻断 flush（跳过 + 继续）
- submit 后、receipt 写前崩溃（pending 残留）-> 重试 flush 幂等收敛
- 重复 flush（空队列）幂等

Multiprocess concurrency（§52）：
- 并发 CLI capture 不同事件 -> 全部 durable persist（无丢失 / 无 .partial 残留）
- 并发 CLI capture 同 stable key -> 只保留一份逻辑 pending（原子 replace）

全部 isolated tmp world（EMH_RUN_DIR / EMH_WORKSPACE 指向 tmp）。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_WORKSPACE))
sys.path.insert(0, str(_WORKSPACE / "console"))

from console_runtime.runtime_capture.bridge import (  # noqa: E402
    RuntimeCaptureBridge)
from console_runtime.runtime_capture.outbox import (  # noqa: E402
    DurableOutbox, STATUS_ACKNOWLEDGED, STATUS_ACKNOWLEDGED_DUPLICATE,
    STATUS_QUARANTINED)
from console_runtime.runtime_events.dedup import stable_event_key  # noqa: E402
from console_runtime.runtime_events.emitter import now_iso  # noqa: E402

_EMH_PATH = _WORKSPACE / "console" / "emh.py"


def valid_event(**overrides):
    event = {
        "runtime_event_version": "0.1",
        "event_type": "TASK_STARTED",
        "source_type": "MACHINE_GENERATED",
        "occurred_at": "2026-08-12T00:00:00.000Z",
        "summary": "synthetic task started",
        "project_id": "project:quant",
        "goal_id": "GOAL-CRASH",
        "task_id": "TASK-CRASH-1",
        "source_ref": "crash://bridge/unit-1",
    }
    event.update(overrides)
    return event


@pytest.fixture()
def outbox(tmp_path):
    return DurableOutbox(str(tmp_path / "outbox"))


# ---------------------------------------------------------------------------
# Crash recovery（§50）
# ---------------------------------------------------------------------------
def test_crash_partial_write_leftover_ignored(outbox):
    """mkstemp 后崩溃 -> .partial 残留；不得被当作 pending，不得阻断。"""
    key = stable_event_key(valid_event())
    outbox.persist_pending(valid_event(), key)
    # 模拟崩溃残留：两个 .partial 临时文件（一个合法 JSON 前缀，一个空文件）
    (outbox.pending_dir / ".tmp-zzz-other.json.partial").write_text(
        "", encoding="utf-8")
    (outbox.pending_dir / ".tmp-aaa-key.json.partial").write_text(
        "{\"partial\": true}", encoding="utf-8")
    pending = outbox.load_pending()
    assert len(pending) == 1  # 只认合法 pending（.partial 不属于 *.json）
    assert pending[0]["key"] == key
    # status 只数 *.json（.partial 不计数）
    assert outbox.status()["pending_count"] == 1


def test_crash_corrupted_pending_does_not_block_flush(outbox):
    """损坏的 pending 文件（非 JSON）atomic move -> quarantine；其余照常 flush（§10）。"""
    good_key = stable_event_key(valid_event(
        source_ref="crash://bridge/good", task_id="TASK-CRASH-2"))
    bad_key = "corrupted-pending-file"
    outbox.persist_pending(valid_event(
        source_ref="crash://bridge/good", task_id="TASK-CRASH-2"), good_key)
    (outbox.pending_dir / (bad_key + ".json")).write_text(
        "{not valid json", encoding="utf-8")

    class OneShotSubmitter:
        def __init__(self):
            self.calls = 0

        def submit(self, event):
            self.calls += 1
            return {"accepted": True, "reason": "CANDIDATE_CREATED",
                    "duplicate": False, "candidate_id": "c-1",
                    "event_key": good_key, "mapped_candidate_type": "X"}

    submitter = OneShotSubmitter()
    result = RuntimeCaptureBridge(outbox=outbox,
                                  submitter=submitter).flush()
    # 2 条结果：损坏文件 quarantine + 好事件 ACKNOWLEDGED；好事件未被阻断
    assert len(result["results"]) == 2
    quarantined = [r for r in result["results"]
                   if r["outbox_status"] == STATUS_QUARANTINED]
    assert len(quarantined) == 1
    assert quarantined[0]["event_key"].startswith("opaque-")
    assert quarantined[0]["reason"] == "UNPARSEABLE_PENDING"
    assert result["results"][1]["outbox_status"] == STATUS_ACKNOWLEDGED
    assert submitter.calls == 1
    # §11：status 反映真实可处理队列（损坏文件已移出 pending）
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["quarantine_count"] == 1
    assert len(outbox.load_pending()) == 0
    # Final Closure §2（P0）：quarantine != raw payload archive——
    # 只存 sanitized record（unreadable-<stem>-<stamp>.json）：来源 hash /
    # 大小 / 白名单元数据；原始损坏 pending 删除（不再保留 .bin 副本，
    # 那只是换了目录藏内容）
    metas = [p for p in outbox.quarantine_dir.glob("unreadable-*.json")]
    assert len(metas) == 1
    sidecar = json.loads(metas[0].read_text(encoding="utf-8"))
    assert sidecar["stable_event_key_if_known"].startswith("opaque-")
    assert sidecar["reason_code"] == "UNPARSEABLE_PENDING"
    assert sidecar["quarantined_at"]
    assert sidecar["source_filename"].startswith("pending/opaque-")
    assert sidecar["source_sha256"] and sidecar["source_size"]
    assert "event" not in sidecar  # 禁止复制原始 payload
    # 原始 pending 已删除（P0 顺序：sanitized record durable 后删除）
    assert not (outbox.pending_dir / (bad_key + ".json")).exists()
    # 全文扫描：原始损坏内容不得出现在 quarantine 中
    assert "{not valid json" not in metas[0].read_text(encoding="utf-8")


def test_crash_after_submit_before_receipt_retry_idempotent(outbox):
    """submit 已受理但 receipt 写前崩溃 -> pending 残留；重试 -> duplicate。"""
    event = valid_event()
    key = stable_event_key(event)

    class Submitter:
        def __init__(self):
            self.receipts = iter([
                {"accepted": True, "reason": "CANDIDATE_CREATED",
                 "duplicate": False, "candidate_id": "c-1", "event_key": key,
                 "mapped_candidate_type": "X"},
                {"accepted": True, "reason": "DUPLICATE_RUNTIME_EVENT",
                 "duplicate": True, "candidate_id": None, "event_key": key,
                 "mapped_candidate_type": "X"},
            ])

        def submit(self, ev):
            return next(self.receipts)

    # 第一次：模拟 submit 成功后、drop pending 前崩溃 -> pending 保留
    outbox.persist_pending(event, key)
    bridge = RuntimeCaptureBridge(outbox=outbox, submitter=Submitter())
    first = bridge._submit_one(key, event, captured=True)
    assert first["outbox_status"] == STATUS_ACKNOWLEDGED
    # crash：pending 未被清理（人工模拟：重新放回 pending）
    outbox.persist_pending(event, key)
    assert outbox.status()["pending_count"] == 1
    # 重试 flush -> collector 已受理过 -> duplicate 视为 delivery 成功
    result = bridge.flush()
    assert result["results"][0]["outbox_status"] == STATUS_ACKNOWLEDGED_DUPLICATE
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["receipt_count"] == 1


def test_flush_empty_outbox_idempotent(outbox):
    result = RuntimeCaptureBridge(outbox=outbox).flush()
    assert result["flushed"] == 0
    assert result["results"] == []
    assert outbox.status()["pending_count"] == 0


# ---------------------------------------------------------------------------
# Multiprocess concurrency（§52）：并发 CLI capture
# ---------------------------------------------------------------------------
def _run_capture_cli(tmp_path, *extra, env_extra=None):
    env = dict(os.environ)
    env["EMH_WORKSPACE"] = str(tmp_path / "workspace")
    env["EMH_RUN_DIR"] = str(tmp_path / "run")
    if env_extra:
        env.update(env_extra)
    cmd = [sys.executable, str(_EMH_PATH), "capture",
           "--event-type", "TASK_STARTED",
           "--source-type", "MACHINE_GENERATED",
           "--commit", "--no-submit"] + list(extra)
    return subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", env=env,
                            cwd=str(_WORKSPACE))


def _wait_all(procs):
    outputs = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=120)
        outputs.append({"rc": proc.returncode, "stdout": stdout,
                        "stderr": stderr})
    return outputs


def test_concurrent_capture_different_events_all_persisted(tmp_path):
    """4 个并发 CLI capture 不同事件 -> 全部 durable persist，零丢失。"""
    run_dir = tmp_path / "run"
    procs = []
    for i in range(4):
        procs.append(_run_capture_cli(
            tmp_path,
            "--summary", "concurrent task %d" % i,
            "--occurred-at", "2026-08-12T00:00:0%d.000Z" % (i + 1),
            "--project-id", "project:quant",
            "--goal-id", "GOAL-CONC", "--task-id", "TASK-CONC-%d" % i,
            "--source-ref", "conc://%d" % i))
    outputs = _wait_all(procs)
    for output in outputs:
        assert output["rc"] == 0, output
        receipt = json.loads(output["stdout"])
        assert receipt["accepted"] is True
    outbox = DurableOutbox(str(run_dir / "runtime-event-outbox"))
    assert outbox.status()["pending_count"] == 4
    assert len(outbox.load_pending()) == 4  # 全部可加载（无损坏）
    leftovers = [p for p in outbox.pending_dir.glob("*")
                 if p.name.endswith(".partial")]
    assert leftovers == [], "并发原子写不得残留 partial"


def test_concurrent_capture_same_key_single_pending(tmp_path):
    """2 个并发 CLI capture 同 stable key -> 只保留一份逻辑 pending。"""
    run_dir = tmp_path / "run"
    common = ["--summary", "same event", "--occurred-at",
              "2026-08-12T00:00:00.000Z", "--project-id", "project:quant",
              "--goal-id", "GOAL-CONC", "--task-id", "TASK-CONC-SAME",
              "--source-ref", "conc://same"]
    procs = [_run_capture_cli(tmp_path, *common),
             _run_capture_cli(tmp_path, *common)]
    outputs = _wait_all(procs)
    for output in outputs:
        assert output["rc"] == 0, output
        assert json.loads(output["stdout"])["accepted"] is True
    outbox = DurableOutbox(str(run_dir / "runtime-event-outbox"))
    assert outbox.status()["pending_count"] == 1  # 同 key 单份（原子 replace）
    entry = outbox.load_pending()[0]
    assert entry["event"]["source_ref"] == "conc://same"
    leftovers = [p for p in outbox.pending_dir.glob("*")
                 if p.name.endswith(".partial")]
    assert leftovers == []
