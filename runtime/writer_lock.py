"""Single-writer 机械强制：Journal Root 写所有权排他锁。

WRITER_MODEL（冻结架构）：
  mode: SINGLE_WRITER
  enforcement: MECHANICAL

实现：平台原生文件锁（进程级，由 OS 管理）。
  - Windows: msvcrt.locking 字节范围锁（LockFile 语义，进程终止自动释放）
  - POSIX:   fcntl.flock 排他锁（open file description 级别，进程终止自动释放）

语义保证：
  - 第二个 writer 对同一 root 获取所有权 -> WriterAlreadyActiveError（append 前阻止）
  - normal close -> release() 释放所有权
  - process crash -> OS 自动释放锁，无永久 false lock（锁文件常驻但无锁）
  - 不存在 stale lock 竞态：锁生命周期完全由 OS 管理，恢复即 OS 释放，不存在
    "删除 stale 锁文件" 的 TOCTOU 窗口，不会静默允许两个 live writer
  - read-only scan/replay 不获取锁，可与 writer 并存（见 JournalEngine.open(read_only=True)）

锁文件 writer.lock 常驻（不删除），持有者元数据仅作诊断信息，不是 authority。
分布式锁 / 多机器 writer / leader election 明确不在本包范围。
"""
import errno
import json
import os
import sys
from datetime import datetime, timezone

from .jcs import canonical_json

LOCK_FILENAME = "writer.lock"


class WriterAlreadyActiveError(Exception):
    """journal root 已被另一 writer 持有（WRITER_ALREADY_ACTIVE）。"""


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _lock_io_path(path):
    """Use extended syntax only for unambiguous long local Windows names."""
    if sys.platform != "win32" or len(path.encode("utf-16-le", "surrogatepass")) < 520:
        return path
    # Extended paths bypass Win32 normalization. Do not reinterpret namespaces,
    # relative paths, device names, streams, dot components or trailing aliases.
    normal = path.replace("/", "\\")
    drive, tail = os.path.splitdrive(normal)
    if not (len(drive) == 2 and drive[0].isascii() and drive[0].isalpha()
            and drive[1] == ":" and tail.startswith("\\")):
        return path
    for part in tail[1:].split("\\"):
        if not part or part.endswith((" ", ".")) or any(
                ord(c) < 32 or c in '<>:"|?*' for c in part):
            return path
        stem = part.partition(".")[0].rstrip(" ").upper()
        if (stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
                or (len(stem) == 4 and stem[:3] in ("COM", "LPT")
                    and stem[3] in "0123456789¹²³")):
            return path
    return "\\\\?\\" + normal


class WriterLock:
    """Journal Root 写所有权排他锁（平台原生文件锁 + 诊断元数据）。"""

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, LOCK_FILENAME)
        self._fd = None
        self._writer_id = None

    # ---- 状态 ----
    @property
    def held(self):
        return self._fd is not None

    @property
    def writer_id(self):
        return self._writer_id

    # ---- acquire / release ----
    def acquire(self, writer_id=None):
        """获取排他写所有权；已被持有 -> WriterAlreadyActiveError。"""
        if self._fd is not None:
            raise WriterAlreadyActiveError(
                "当前实例已持有该 journal root 的写所有权: %s" % self._writer_id)
        io_path = _lock_io_path(self.path)
        directory = self.data_dir if io_path == self.path else os.path.dirname(io_path)
        os.makedirs(directory, exist_ok=True)
        fd = os.open(io_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            self._ensure_nonempty(fd)
            try:
                self._platform_lock(fd)
            except OSError:
                holder = self._read_holder()
                raise WriterAlreadyActiveError(
                    "WRITER_ALREADY_ACTIVE: journal root %s 已被其他 writer 持有: %r"
                    % (self.data_dir, holder)) from None
            self._fd = fd
            self._writer_id = writer_id or ("pid-%d" % os.getpid())
            self._write_meta({
                "writer_id": self._writer_id,
                "pid": os.getpid(),
                "acquired_at": _now_iso(),
                "platform": sys.platform,
            })
            return self._writer_id
        except BaseException as error:
            # The caller has not received ownership yet. Clean up even if
            # acquisition was interrupted after the OS granted the lock.
            try:
                if self._fd != fd:
                    os.close(fd)
                else:
                    self.release()
            except BaseException as cleanup_error:
                raise error from cleanup_error
            raise

    def release(self):
        """释放写所有权（幂等）。不删除锁文件（常驻，避免 TOCTOU 竞态）。"""
        if self._fd is None:
            return
        try:
            self._platform_unlock(self._fd)
        finally:
            try:
                os.close(self._fd)
            finally:
                # A failed close may already have freed the descriptor.
                self._fd = None
                self._writer_id = None

    # ---- 平台锁 ----
    @staticmethod
    def _platform_lock(fd):
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            # LK_NBLCK：非阻塞尝试；锁定从当前位置起的 1 字节
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _platform_unlock(fd):
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)

    # ---- 内部 ----
    def _ensure_nonempty(self, fd):
        """锁定前确保文件至少 1 字节（msvcrt.locking 要求锁定范围不超出 EOF）。"""
        if os.fstat(fd).st_size:
            return
        try:
            written = os.write(fd, b"\n")
        except PermissionError as exc:
            # Another Windows writer may have initialized and locked byte 0
            # since fstat. Recheck this descriptor, then compete for the OS
            # lock as usual. An empty file still means initialization failed.
            if sys.platform != "win32" or exc.errno != errno.EACCES or not os.fstat(fd).st_size:
                raise
            return
        if written != 1:
            raise OSError("Incomplete writer lock initialization")

    def _write_meta(self, meta):
        """从偏移 1 覆盖写持有者元数据。

        锁定区域为 [0,1)（第 1 字节）；元数据写在 [1,n)，使其他进程在持锁
        期间也能读取诊断信息（Windows LockFile 语义：锁定区域禁止其他句柄
        读写，但 [1,n) 不在锁定范围内）。
        """
        data = (canonical_json(meta) + "\n").encode("utf-8")
        os.lseek(self._fd, 1, os.SEEK_SET)
        n = os.write(self._fd, data)
        if n != len(data):
            raise OSError("Incomplete writer lock metadata")
        os.ftruncate(self._fd, 1 + n)
        try:
            os.fsync(self._fd)
        except OSError:
            pass  # 元数据非 authority；锁本身由 OS 管理

    def _read_holder(self):
        """读取持有者元数据（跳过被锁定的第 1 字节，从偏移 1 开始）。"""
        try:
            with open(_lock_io_path(self.path), "r", encoding="utf-8") as f:
                f.seek(1)
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except Exception:
            return None
