"""Writer ownership must not outlive an unsuccessful handoff."""
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runtime.writer_lock import WriterAlreadyActiveError, WriterLock


class LongWriterLockTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows local drive paths")
    def test_long_directory_keeps_one_lock_and_reopens(self):
        # Use an extended path for cleanup, even if this Python has MAX_PATH.
        prefix = "\\\\?\\"
        temp = os.path.abspath(tempfile.gettempdir()).removeprefix(prefix)
        drive = os.path.splitdrive(temp)[0]
        if len(drive) != 2 or not drive.endswith(":"):
            self.skipTest("A local Windows drive is required")
        with tempfile.TemporaryDirectory(dir=prefix + temp) as extended:
            root = extended.removeprefix(prefix)
            deep = os.path.join(root, *["folder-" + "a" * 32] * 6, "测试", "b" * 64)
            self.assertGreater(len(deep), 260)
            first = WriterLock(Path(deep))
            other = WriterLock(prefix + deep)
            self.assertEqual(first.path, os.path.join(deep, "writer.lock"))
            try:
                first.acquire("first")
                before = os.stat(other.path)
                self.assertEqual(first._read_holder()["writer_id"], "first")
                with self.assertRaises(WriterAlreadyActiveError):
                    other.acquire("second")
                self.assertFalse(other.held)
                first.release()
                other.acquire("second")
                with self.assertRaises(WriterAlreadyActiveError):
                    first.acquire("third")
                self.assertTrue(other.held)
                self.assertTrue(os.path.samestat(before, os.stat(other.path)))
            finally:
                first.release()
                other.release()

    def test_lock_io_preserves_ambiguous_names(self):
        from runtime.writer_lock import _lock_io_path
        suffix = ("\\folder" * 40) + "\\writer.lock"
        for base in ("relative", "C:relative", r"\rooted", r"\\host\share", r"\\.\C:",
                     r"\\?\C:", r"C:\.", r"C:\..", "C:\\double\\", r"C:\A:stream",
                     "C:\\folder ", "C:\\folder.", r"C:\NUL.txt", r"C:\COM1",
                     "C:\\LPT²", "C:\\file*", "C:\\bad\x01"):
            with self.subTest(base=base):
                self.assertEqual(_lock_io_path(base + suffix), base + suffix)
        self.assertEqual(_lock_io_path(r"C:\short\writer.lock"), r"C:\short\writer.lock")
        for path in ("C:\\" + "a"*244 + "\\writer.lock",
                     "C:\\" + "a"*245 + "\\writer.lock",
                     "C:\\" + "\U0001f33f"*123 + "\\writer.lock"):
            long = len(path.encode("utf-16-le")) >= 520
            expected = "\\\\?\\" + path if os.name == "nt" and long else path
            self.assertEqual(_lock_io_path(path), expected)


class PublicLockLifecycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.lock = WriterLock(self.root)
        self.addCleanup(self.lock.release)

    def check_reusable(self):
        self.assertFalse(self.lock.held)
        self.assertIsNone(self.lock.writer_id)
        path = Path(self.lock.path)
        self.assertTrue(path.is_file())
        prior = path.stat()
        other = WriterLock(self.root)
        self.addCleanup(other.release)
        self.assertEqual(other.acquire("next"), "next")
        self.lock.release()
        with self.assertRaises(WriterAlreadyActiveError):
            self.lock.acquire()
        self.assertTrue(other.held)
        other.release()
        self.assertEqual(self.lock.acquire("reopened"), "reopened")
        with self.assertRaises(WriterAlreadyActiveError):
            self.lock.acquire("cannot replace")
        self.assertEqual(self.lock.writer_id, "reopened")
        self.lock.release()
        self.assertTrue(os.path.samestat(prior, path.stat()))

    def test_initial_write_error_is_not_contention(self):
        failure = OSError(errno.ENOSPC, "initial byte")
        with patch("runtime.writer_lock.os.write", side_effect=failure), \
                patch.object(self.lock, "_platform_lock") as take:
            with self.assertRaises(OSError) as caught:
                self.lock.acquire()
            self.assertIs(caught.exception, failure)
            take.assert_not_called()
        self.check_reusable()

    def test_initial_short_write_cannot_acquire(self):
        with patch("runtime.writer_lock.os.write", return_value=0), \
                patch.object(self.lock, "_platform_lock") as take:
            with self.assertRaises(OSError):
                self.lock.acquire()
            take.assert_not_called()
        self.check_reusable()

    @unittest.skipUnless(os.name == "nt", "Windows byte range lock")
    def test_other_writer_wins_between_size_check_and_initial_write(self):
        other = WriterLock(self.root)
        self.addCleanup(other.release)
        write = os.write

        def other_first(fd, data):
            with patch("runtime.writer_lock.os.write", write):
                other.acquire("winner")
            return write(fd, data)

        with patch("runtime.writer_lock.os.write", side_effect=other_first):
            with self.assertRaises(WriterAlreadyActiveError):
                self.lock.acquire("second")
        self.assertTrue(other.held)
        self.assertEqual(other.writer_id, "winner")
        self.assertFalse(self.lock.held)
        other.release()
        self.check_reusable()

    def test_empty_file_access_denied_is_not_contention(self):
        denied = PermissionError(errno.EACCES, "cannot initialize")
        with patch("runtime.writer_lock.os.write", side_effect=denied), \
                patch.object(self.lock, "_platform_lock") as take:
            with self.assertRaises(PermissionError) as caught:
                self.lock.acquire()
            self.assertIs(caught.exception, denied)
            take.assert_not_called()
        self.check_reusable()

    def test_metadata_failure_releases_os_lock(self):
        for error in (OSError(errno.EIO, "metadata"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                with patch.object(self.lock, "_write_meta", side_effect=error):
                    with self.assertRaises(type(error)) as caught:
                        self.lock.acquire()
                    self.assertIs(caught.exception, error)
                self.check_reusable()

    def test_short_metadata_write_releases_os_lock(self):
        write = os.write

        def short(fd, data):
            return write(fd, data if len(data) == 1 else data[:3])

        with patch("runtime.writer_lock.os.write", side_effect=short):
            with self.assertRaises(OSError):
                self.lock.acquire()
        self.check_reusable()

    def test_unlock_error_still_relinquishes_descriptor(self):
        self.lock.acquire()
        error = OSError(errno.EIO, "unlock")
        with patch.object(self.lock, "_platform_unlock", side_effect=error):
            with self.assertRaises(OSError) as caught:
                self.lock.release()
            self.assertIs(caught.exception, error)
        self.check_reusable()

    def test_losing_attempt_cannot_release_a_different_descriptor(self):
        # Deterministically interleave two acquire attempts on the same object.
        initial = self.lock._ensure_nonempty
        outer = []

        def interleave(fd):
            initial(fd)
            if not outer:
                outer.append(fd)
                self.lock.acquire("winner")

        with patch.object(self.lock, "_ensure_nonempty", side_effect=interleave), \
                patch("runtime.writer_lock.os.close", wraps=os.close) as close:
            with self.assertRaises(WriterAlreadyActiveError):
                self.lock.acquire("loser")
            if not any(call.args == (outer[0],) for call in close.call_args_list):
                os.close(outer[0])
                self.fail("losing descriptor leaked")
        self.assertTrue(self.lock.held)
        self.assertEqual(self.lock.writer_id, "winner")
        other = WriterLock(self.root)
        self.addCleanup(other.release)
        with self.assertRaises(WriterAlreadyActiveError):
            other.acquire()
        self.lock.release()
        self.check_reusable()

    def test_acquisition_error_preserved_when_unlock_also_fails(self):
        error = OSError(errno.ENOSPC, "metadata")
        cleanup = OSError(errno.EIO, "unlock")
        with patch.object(self.lock, "_write_meta", side_effect=error), \
                patch.object(self.lock, "_platform_unlock", side_effect=cleanup):
            with self.assertRaises(OSError) as caught:
                self.lock.acquire()
            self.assertIs(caught.exception, error)
            self.assertIs(caught.exception.__cause__, cleanup)
        self.check_reusable()

    def test_failed_close_cannot_be_retried_on_a_reused_descriptor(self):
        lock = WriterLock(self.root)
        lock.acquire()
        close = os.close
        error = OSError(errno.EIO, "after close")

        def failed_close(fd):
            close(fd)
            raise error

        with patch("runtime.writer_lock.os.close", side_effect=failed_close) as call:
            with self.assertRaises(OSError) as caught:
                lock.release()
            self.assertIs(caught.exception, error)
            self.assertFalse(lock.held)
            self.assertIsNone(lock.writer_id)
            lock.release()
            call.assert_called_once()
        self.check_reusable()
