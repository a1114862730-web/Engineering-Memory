"""Process-local fingerprints. Never used as a persisted asset digest."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import hashlib


def block_digest(stream, size, domain, hash_block):
    """Hash exactly size bytes, including each ordered 1 MiB block.

    Only the owner reads the handle. Recycle each buffer after its worker
    completes. A short read, growth or failed worker cannot yield a key.
    """
    root = hashlib.sha256(domain + size.to_bytes(8, "big"))
    pending = deque()
    remaining = size
    with ThreadPoolExecutor(max_workers=3) as pool:
        while remaining:
            if len(pending) == 4:
                buf, task = pending.popleft()
                root.update(task.result())
            else:
                buf = bytearray(1 << 20)
            length = min(len(buf), remaining)
            view = memoryview(buf)[:length]
            if stream.readinto(view) != length:
                raise OSError("Short file read during fingerprinting")
            pending.append((buf, pool.submit(hash_block, view.toreadonly())))
            remaining -= length
        if stream.read(1):
            raise OSError("File grew during fingerprinting")
        for _, task in pending:
            root.update(task.result())
    return root.digest()
