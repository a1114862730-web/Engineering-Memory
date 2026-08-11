"""H2 — Single Writer Mechanical Enforcement 测试（W1-W5 + crash + read-only 并存）。

WRITER_MODEL: mode=SINGLE_WRITER / enforcement=MECHANICAL（平台原生文件锁）。
Windows 语义（如实说明）：msvcrt.locking 基于 Windows LockFile API——
字节范围锁为进程级，进程终止（含 crash）时 OS 自动释放；同进程内第二个
fd 对同一范围加锁同样失败（ERROR_LOCK_VIOLATION）。锁文件 writer.lock
常驻（不删除，避免 TOCTOU），持有者元数据仅诊断用途、非 authority。

运行：python -m unittest tests.runtime.test_writer_lock
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import EngineError, JournalEngine
from runtime.ids import new_event_id
from runtime.writer_lock import LOCK_FILENAME, WriterAlreadyActiveError, WriterLock
from tests.runtime.test_journal_engine import create_payload, make_memory


def _append_memory(eng, claim="test"):
    mem = make_memory(claim=claim)
    ev = eng.append_event(event_id=new_event_id(), event_type="ENTITY_CREATED",
                          producer="INGESTOR", payload=create_payload(mem))
    return ev, mem


class WriterLockTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = str(Path(self._tmp.name))
        self._engines = []

    def tearDown(self):
        for eng in self._engines:
            eng.close()
        self._tmp.cleanup()

    def new_engine(self, root=None):
        eng = JournalEngine(root or self.root)
        self._engines.append(eng)
        return eng

    # ======================================================================
    # W1-W5
    # ======================================================================
    def test_W1_first_writer_acquires(self):
        eng = self.new_engine()
        eng.open()
        self.assertTrue(eng._writer_lock.held)
        ev, _ = _append_memory(eng)
        self.assertEqual(ev["sequence_number"], 1)

    def test_W2_second_writer_same_root_rejected(self):
        engA = self.new_engine()
        engA.open()
        engB = self.new_engine()
        with self.assertRaises(WriterAlreadyActiveError):
            engB.open()  # append 前阻止：open for writing 即拒绝
        # A 不受影响，仍可写
        ev, _ = _append_memory(engA)
        self.assertEqual(ev["sequence_number"], 1)
        # 锁文件已存在且含持有者元数据（诊断信息；第 1 字节被锁定，从偏移 1 读取）
        lock_path = Path(self.root) / LOCK_FILENAME
        self.assertTrue(lock_path.exists())
        holder = WriterLock(self.root)._read_holder()
        self.assertIsNotNone(holder)
        self.assertIn("pid", holder)

    def test_W3_first_writer_closes_next_succeeds(self):
        engA = self.new_engine()
        engA.open()
        engA.close()
        engB = self.new_engine()
        engB.open()  # 所有权已释放 -> 成功
        ev, _ = _append_memory(engB)
        self.assertEqual(ev["sequence_number"], 1)

    def test_W4_independent_root_succeeds(self):
        root2 = str(Path(tempfile.mkdtemp(prefix="emh2-w4-")))
        try:
            engA = self.new_engine()
            engA.open()
            engB = self.new_engine(root2)
            engB.open()  # 不同 Journal Root -> 互不影响
            evA, _ = _append_memory(engA)
            evB, _ = _append_memory(engB)
            self.assertEqual((evA["sequence_number"], evB["sequence_number"]), (1, 1))
        finally:
            import shutil
            shutil.rmtree(root2, ignore_errors=True)

    def test_W5_two_writers_cannot_generate_duplicate_sequence(self):
        engA = self.new_engine()
        engA.open()
        seqs = []
        for i in range(3):
            ev, _ = _append_memory(engA, claim="w5-%d" % i)
            seqs.append(ev["sequence_number"])
        # 第二个 writer 从未成功打开 -> 不可能双写
        engB = self.new_engine()
        with self.assertRaises(WriterAlreadyActiveError):
            engB.open()
        ev, _ = _append_memory(engA, claim="w5-last")
        seqs.append(ev["sequence_number"])
        self.assertEqual(seqs, [1, 2, 3, 4])  # 严格 +1，无重复、无并发分配

    # ======================================================================
    # crash 行为
    # ======================================================================
    def test_W_crash_leaves_no_permanent_false_lock(self):
        lockA = WriterLock(self.root)
        lockA.acquire(writer_id="A")
        self.assertTrue(lockA.held)
        # 模拟进程崩溃：不调 release，直接关闭 fd（OS 层自动释放该进程全部锁）。
        # 真实崩溃语义由平台保证：Windows LockFile / POSIX flock 均在进程终止时释放。
        fd = lockA._fd
        os.close(fd)
        lockA._fd = None
        lockA._writer_id = None
        # 锁文件残留但无锁 -> 新 writer 必须能获取（无永久 false lock）
        lockB = WriterLock(self.root)
        lockB.acquire(writer_id="B")
        self.assertTrue(lockB.held)
        lockB.release()
        self.assertFalse(lockB.held)

    def test_W_release_idempotent(self):
        lock = WriterLock(self.root)
        lock.acquire(writer_id="X")
        lock.release()
        lock.release()  # 幂等，不抛
        self.assertFalse(lock.held)
        lock2 = WriterLock(self.root)
        lock2.acquire(writer_id="Y")
        lock2.release()

    def test_W_same_instance_reacquire_rejected(self):
        lock = WriterLock(self.root)
        lock.acquire(writer_id="A")
        with self.assertRaises(WriterAlreadyActiveError):
            lock.acquire(writer_id="A")
        lock.release()

    # ======================================================================
    # read-only scan/replay 与 writer 并存
    # ======================================================================
    def test_W_read_only_replay_coexists_with_writer(self):
        engA = self.new_engine()
        engA.open()
        for i in range(2):
            _append_memory(engA, claim="ro-%d" % i)
        # 只读引擎与活动 writer 并存
        engR = self.new_engine()
        engR.open(read_only=True)
        self.assertEqual(engR.head["last_event_sequence"], 2)
        self.assertEqual(len(engR.journal.events), 2)
        with self.assertRaises(EngineError):
            _append_memory(engR)  # read-only 禁止 append
        with self.assertRaises(EngineError):
            engR.create_checkpoint()
        # writer 不受只读并存影响，可继续 append（strict +1）
        ev, _ = _append_memory(engA, claim="ro-3")
        self.assertEqual(ev["sequence_number"], 3)
        # 新的只读视图能看到第 3 个事件
        engR2 = self.new_engine()
        engR2.open(read_only=True)
        self.assertEqual(engR2.head["last_event_sequence"], 3)

    def test_W_read_only_no_write_side_effects(self):
        engA = self.new_engine()
        engA.open()
        _append_memory(engA)
        head_path = Path(self.root) / "journal_head.json"
        size_before = head_path.stat().st_size
        engA.close()
        # 制造 partial tail（模拟崩溃残留半行）
        with open(Path(self.root) / "events.jsonl", "ab") as f:
            f.write(b'{"event_id": "EVT-partial')
        # 只读打开：不得截断、不得重写 head
        engR = self.new_engine()
        engR.open(read_only=True)
        self.assertEqual(len(engR.journal.events), 1)
        tail = (Path(self.root) / "events.jsonl").read_bytes()
        self.assertTrue(tail.endswith(b'{"event_id": "EVT-partial'))  # 未截断
        self.assertEqual(head_path.stat().st_size, size_before)  # head 未重写
        # writer 随后打开：自动截断恢复（write 模式的正常语义）
        engW = self.new_engine()
        engW.open()
        self.assertEqual(len(engW.journal.events), 1)
        self.assertFalse((Path(self.root) / "events.jsonl").read_bytes().endswith(b"partial"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
