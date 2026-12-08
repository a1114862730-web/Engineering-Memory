"""Publish an already-fsynced metadata file under the caller's writer lock.

This helper never writes payloads, appends events, allocates identities or changes
permissions. A caller still owns its writer lock and its original commit order.
"""
import errno
import hashlib
import logging
import os
import time


def sync_directory(directory):
    """Sync directory entries on POSIX. Return False only for unsupported sync."""
    if os.name != "posix":
        return False
    fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            return False
        raise
    finally:
        os.close(fd)
    return True


def _identity(path):
    try:
        stat = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    with open(path, "rb") as stream:
        digest = hashlib.sha256(stream.read()).digest()
    return (stat.st_dev, stat.st_ino, stat.st_mode, stat.st_size, stat.st_mtime_ns, digest)


def replace_synced_file(source, destination):
    """Repeat only the same failed replace, with both file identities unchanged.

    Persistent denial and ambiguous effects propagate the first native error.
    Neither a whole append nor a whole checkpoint creation may be retried here.
    """
    if os.name != "nt":
        os.replace(source, destination)
        sync_directory(os.path.dirname(destination) or ".")
        return
    before_source = _identity(source)
    before_destination = _identity(destination)
    deadline = time.monotonic() + 1.0
    delays = (0.01, 0.02, 0.04, 0.08, 0.16, 0.20, 0.20, 0.20)
    first_error = None
    for attempt in range(len(delays) + 1):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            if first_error is None:
                first_error = exc
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == len(delays):
                raise first_error
            delay = delays[attempt]
            if time.monotonic() + delay >= deadline:
                raise first_error
            logging.getLogger(__name__).warning(
                "Atomic file replace denied; bounded retry: winerror=%s attempt=%s",
                exc.winerror, attempt + 1)
            time.sleep(delay)
            try:
                unchanged = (before_source is not None and _identity(source) == before_source
                             and _identity(destination) == before_destination)
            except OSError:
                raise first_error
            if not unchanged or time.monotonic() >= deadline:
                raise first_error
