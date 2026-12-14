"""Journal 存储：JSONL 单文件或分段、append + fsync、scan/load、head 重建。

物理布局（数据目录 data_dir）：
  events.jsonl             旧单文件或分段目录（JSONL，每行 = canonical_json(event)）
  journal-layout.json      仅分段格式存在，缺失或不匹配时禁止自动恢复
  journal_head.json        journal head 指针（NOT CANONICAL AUTHORITY，可重建）
  checkpoints/            checkpoint 文件 + temp 残留
  checkpoint_head.json    checkpoint head 指针（可重建）

canonical identity 不依赖文件名/offset/segment id：事件 digest 不含物理信息。
"""
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
from bisect import bisect_right
from collections import ChainMap, namedtuple
from contextlib import ExitStack
from types import MappingProxyType

_JOURNAL_PREFIX_CACHE = {}
_JOURNAL_PREFIX_CACHE_LOCK = threading.RLock()
_JOURNAL_PREFIX_CACHE_MAX = 8
_JOURNAL_PREFIX_CACHE_MIN_BYTES = 64 * 1024
_JOURNAL_PREFIX_CACHE_MAX_BYTES = 16 * 1024 * 1024
_SCAN_KEY_LIMIT = 256
_SCAN_KEY_CHARS = 64

from .atomic_files import replace_synced_file, sync_directory
from .segments import SegmentError, SegmentedJournal, _HashedReader, _file_stamp

from .envelope import (
    EVENT_TYPES, EVENT_SCHEMA_VERSION, PRODUCERS, REQUIRED_ENVELOPE_FIELDS,
    OPTIONAL_ENVELOPE_FIELDS, RUNTIME_COUNTER_MAX, SEQUENCE_MIN,
)
from .ids import EVT_ID_RE, SHA256_RE
from .jcs import canonical_json, jcs_sha256_hex
from .envelope import event_version
from .state_commitment import (COMMITMENT_EVENT, _UseReference, _decoded_hash,
                               _digest_decoder, _safe_int, _other_number, verify_prefix)

SEGMENT_FILENAME = "events.jsonl"
HEAD_FILENAME = "journal_head.json"


def _publish_verified_prefix(cache_key, observed, entry):
    with _JOURNAL_PREFIX_CACHE_LOCK:
        if _JOURNAL_PREFIX_CACHE.get(cache_key) is not observed:
            return
        # A delayed first reader may have observed an empty slot before a
        # larger scan evicted this path. Never use stat as evidence of content.
        try:
            if os.stat(cache_key).st_size != entry["prefix_len"]:
                return
        except OSError:
            return
        if observed is None and len(_JOURNAL_PREFIX_CACHE) >= _JOURNAL_PREFIX_CACHE_MAX:
            _JOURNAL_PREFIX_CACHE.pop(next(iter(_JOURNAL_PREFIX_CACHE)))
        _JOURNAL_PREFIX_CACHE[cache_key] = entry


def _scan_decoder():
    """Share short, immutable field names only within this stream scan."""
    keys = {}

    def object_from_pairs(pairs):
        # A wide object can reuse known names without growing the pool.
        # Like json.loads, keep the last value for a duplicate key.
        reuse = keys.setdefault if len(keys) + len(pairs) <= _SCAN_KEY_LIMIT else keys.get
        return {reuse(k, k) if len(k) <= _SCAN_KEY_CHARS else k: v for k, v in pairs}

    return json.JSONDecoder(object_pairs_hook=object_from_pairs).decode


def _copy_decoded_json(value):
    """Detach mutable containers in a tree from json.loads; its leaves are immutable."""
    if type(value) is dict:
        return {key: _copy_decoded_json(item) for key, item in value.items()}
    if type(value) is list:
        return [_copy_decoded_json(item) for item in value]
    return value


class JournalError(Exception):
    """Journal 层错误基类。"""


class RejectedError(JournalError):
    """写入/扫描拒绝（REJECT / REJECT_AS_DUPLICATE_HISTORY）。"""


class CorruptionError(JournalError):
    """CORRUPTION：链断裂 / 内容篡改 / committed 区域损坏。"""


class IntegrityAnomalyError(JournalError):
    """INTEGRITY_ANOMALY_HASH_COLLISION：不同 event_id 相同 event_digest。"""


def _load_json_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_write(path, data):
    """temp 写入 + flush + fsync + os.replace（原子替换；平台限制见 durability 报告）。"""
    tmp = path + ".tmp-" + str(os.getpid())
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    replace_synced_file(tmp, path)


def _empty_head():
    return {
        "last_event_id": None,
        "last_event_digest": None,
        "last_event_sequence": 0,
        "active_segment": SEGMENT_FILENAME,
        "byte_offset": 0,
    }


# At most one ordered, fully checked prefix. No payloads, file handles or
# decoded events survive an engine close. A hash of the actor is only a
# candidate filter; proof always checks the original actor in this open.
_segment_index = ()
_segment_index_lock = threading.Lock()
_INDEX_MAX_EVENTS = 262144
_INDEX_MAX_SEGMENTS = 8192
_INDEX_MAX_BATCH = 32 * 1024 * 1024
_SegmentIndex = namedtuple("_SegmentIndex", "token ids actors offsets proofs", defaults=((),))


# Only for newly decoded, acyclic JSON trees whose strings are proven to
# contain U+0000..U+007E. In particular U+007F differs under ensure_ascii.
_ascii_encode = json.JSONEncoder(ensure_ascii=True, check_circular=False,
                                 allow_nan=False, sort_keys=True, separators=(",", ":")).encode


def _ascii_hash(preimage):
    return hashlib.sha256(_ascii_encode(preimage).encode("ascii")).digest()


_cold_slots = threading.BoundedSemaphore(3)
_COLD_TIMEOUT = 10
_worker_code = ("import sys; sys.path.append(sys.argv[1]); "
                "from runtime.journal import _serve_checks; _serve_checks()")
_FRAME_LIMIT = 32 << 20


def _read_frame(stream, limit=_FRAME_LIMIT):
    header = stream.read(4)
    length = int.from_bytes(header, "big")
    if len(header) != 4 or not 0 < length <= limit:
        raise ValueError("Invalid journal verification frame")
    body = stream.read(length)
    if len(body) != length:
        raise ValueError("Truncated journal verification frame")
    return body


def _send_frame(stream, data):
    stream.write(len(data).to_bytes(4, "big"))
    stream.write(data)
    stream.flush()


def _serve_checks():
    # Only this isolated, short-lived process sees the stream. Each decoded
    # JSON tree is acyclic and dropped before the next segment is read.
    import gc
    gc.disable()
    while sys.stdin.buffer.peek(1):
        _verify_sealed()


def _sealed_rows(raw, target=512 << 10):
    """Keep one decoded slice, but one chain and identity set for the whole file."""
    rows, ids, digests = [], {}, {}
    begin = 0
    while begin < len(raw):
        # Extend to a complete physical line, including an oversized event.
        stop = raw.find(b"\n", begin + target - 1)
        stop = len(raw) if stop < 0 else stop + 1
        decoded = _ReplayEvents._decode_batch(raw[begin:stop])
        if decoded is None or not decoded[0]:
            return None
        batch, offsets, flags = decoded
        if not rows:
            start = batch[0]["sequence_number"] - 1
            prior = batch[0]["previous_event_digest"]
        base = start + len(rows)
        local = dict(enumerate(batch, base))
        local[base - 1] = {"event_digest": rows[-1][1] if rows else prior}
        JournalStore._validate_events(local, enumerate(batch, base), ids, digests,
                                      ascii_rows=flags, local_segment=True)
        rows.extend((e["event_id"], e["event_digest"], e.get("actor"), begin + offsets[i])
                    for i, e in enumerate(batch))
        del local, batch, decoded
        begin = stop
    return (start, prior, rows) if rows else None


def _reply_digest(witness, body):
    # Detect a request header spliced onto another segment's intact reply.
    # This is a consistency check between local processes, not authentication.
    check = hashlib.sha256(witness)
    check.update(body)
    return check.digest()


def _verify_sealed():
    """Check every local link. Only the parent can verify the global genesis."""
    raw = _read_frame(sys.stdin.buffer)
    checked = _sealed_rows(raw)
    if checked is None:
        _send_frame(sys.stdout.buffer, b"-")
        return
    start, prior, rows = checked
    body = json.dumps((start, prior, rows), separators=(",", ":")).encode("ascii")
    witness = hashlib.sha256(raw).digest()
    _send_frame(sys.stdout.buffer, witness + _reply_digest(witness, body) + body)


class _ScanWorkers:
    """At most one interpreter per reader thread, never across opens."""
    def __init__(self, slots=None):
        self._slots = slots if slots is not None else _cold_slots
        self.local = threading.local()
        self._lock = threading.Lock()
        self._cleanup = ExitStack()

    def __enter__(self):
        return self

    def check(self, raw, digest):
        return _cold_check(raw, digest, workers=self)

    def reserve(self):
        if not hasattr(self.local, "reserved"):
            with self._lock:
                if self._cleanup is None:
                    return False
                self.local.reserved = self._slots.acquire(blocking=False)
                if self.local.reserved:
                    self._cleanup.callback(self._slots.release)
        return self.local.reserved

    def acquire(self, command, kwargs):
        if not hasattr(self.local, "proc"):
            self.local.proc = None
            proc = subprocess.Popen(command, stdin=subprocess.PIPE, **kwargs)
            with self._lock:
                if self._cleanup is None:
                    self._retire(proc)
                    return None
                self._cleanup.callback(self._retire, proc)
                self.local.proc = proc
        return self.local.proc

    @staticmethod
    def _retire(proc):
        with proc:
            try:
                proc.stdin.close()
                proc.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                if proc.poll() is None:
                    proc.kill()
                proc.wait()

    def __exit__(self, *exc):
        # All reader threads have joined. ExitStack reaps every process
        # even if one cleanup fails and releases its slot after retirement.
        with self._lock:
            cleanup, self._cleanup = self._cleanup, None
        cleanup.close()


def _run_cold_worker(command, *, input, timeout, workers, **kwargs):
    proc = workers.acquire(command, kwargs)
    if proc is None:
        return None
    # Cover blocking writes on Windows as well as stalled replies. Discard
    # the channel on any error so a late reply cannot feed the next request.
    expired = threading.Event()

    def stop():
        if proc.poll() is None:
            expired.set()
            proc.kill()

    try:
        watchdog = threading.Timer(timeout, stop)
        watchdog.start()
        try:
            _send_frame(proc.stdin, input)
            output = _read_frame(proc.stdout)
        finally:
            watchdog.cancel()
            watchdog.join()
        if expired.is_set():
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, proc.poll() or 0, stdout=output)
    except BaseException:
        workers.local.proc = None
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        raise


def _request(workers, code, raw):
    if not workers.reserve():
        return None
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # Own the real interpreter, not a Windows venv launcher.
        exe = getattr(sys, "_base_executable", sys.executable)
        if not exe or not os.path.isabs(exe):
            return None
        command = [exe, "-ISB", "-c", code, root]
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        result = _run_cold_worker(command, input=raw, stdout=subprocess.PIPE, env=env,
                                  stderr=subprocess.DEVNULL, timeout=_COLD_TIMEOUT,
                                  workers=workers, close_fds=True,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result is None:
            return None
        if not result.returncode:
            return result.stdout
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        pass
    return None


def _cold_check(raw, digest, *, workers=None):
    """No database paths, environment credentials, pickle or scratch files."""
    if workers is None:
        with _ScanWorkers() as once:
            return once.check(raw, digest)
    reply = _request(workers, _worker_code, raw)
    if reply == b"-":
        return None
    try:
        if reply and reply[:32] == digest:
            entry = _unpack_checked(raw, digest, reply)
            if entry is not None:
                return entry
    except (TypeError, ValueError, LookupError, RuntimeError):
        pass
    workers.local.proc = None  # Quarantine until the owning scan closes.
    return None


def _unpack_checked(raw, digest, reply):
    body = reply[64:]
    if _reply_digest(digest, body) != reply[32:64]:
        return None
    start, prior, rows = json.loads(body)
    if (type(start) is not int or start < 0 or not rows
            or len(rows) != raw.count(b"\n") or rows[0][3] != 0):
        return None
    ids, actors, offsets = {}, [], []
    for key, h, actor, pos in rows:
        if (type(pos) is not int or not 0 <= pos < len(raw)
                or offsets and (pos <= offsets[-1] or raw[pos - 1] != 10)
                or not EVT_ID_RE.match(key) or not SHA256_RE.fullmatch(h)):
            return None
        ids[key] = h
        actors.append(hash(actor) if isinstance(actor, str) else hash(None))
        offsets.append(pos)
    if len(ids) != len(rows) or len(set(ids.values())) != len(rows):
        return None
    offsets.append(len(raw))
    proofs = []
    for pos in _possible_commitments(raw, offsets):
        event = json.loads(raw[offsets[pos]:offsets[pos + 1]])
        if event["event_type"] == COMMITMENT_EVENT:
            if rows[pos][:3] != [event["event_id"], event["event_digest"], event.get("actor")]:
                return None
            proofs.append(pos)
    return start, prior, _SegmentIndex((len(raw), digest), MappingProxyType(ids),
                                       tuple(actors), tuple(offsets), tuple(proofs))


def _possible_commitments(raw, offsets):
    """Locate all possible proof rows in the parent's own UTF-8 bytes.

    A JSON spelling of this ASCII event type either contains its literal
    name or a Unicode escape. Offsets already cover every LF-delimited row.
    Include false positives here, then check the decoded type in chain order.
    """
    positions = set()
    needles = (COMMITMENT_EVENT.encode("ascii"),)
    if b"\\" in raw:
        needles += (b"\\u",)
    for needle in needles:
        pos = raw.find(needle)
        while pos != -1:
            index = bisect_right(offsets, pos) - 1
            positions.add(index)
            pos = raw.find(needle, offsets[index + 1])
    return sorted(positions)


class _ReplayEvents:
    """Engine-private, indexed sequence. Each open owns its actual bytes."""

    def __init__(self):
        with _segment_index_lock:
            self._previous = _segment_index
        self._prefix = []
        self._rows = []
        self._actors = []
        self._starts = []
        self._blocks = {}
        self.ids = {}
        self._digests = {}

    def __len__(self):
        return len(self._rows)

    def sealed_sizes(self):
        """Bound speculative I/O to previously indexed segments, 3 buffers at most."""
        sizes = []
        count = 0
        for entry in self._previous[:_INDEX_MAX_SEGMENTS]:
            length = entry.token[0]
            count += len(entry.ids)
            if length > _INDEX_MAX_BATCH or count > _INDEX_MAX_EVENTS:
                break
            sizes.append(length)
        return sizes

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(len(self)))]
        row = self._rows[i]
        if row is None:
            if i < 0:
                i += len(self)
            start = self._starts[bisect_right(self._starts, i) - 1]
            block = self._blocks[start]
            raw, offsets, remaining = block
            pos = i - start
            row = json.loads(raw[offsets[pos]:offsets[pos + 1]].strip())
            self._rows[i] = row
            if remaining == 1:
                del self._blocks[start]
            else:
                block[2] -= 1
        return row

    def append(self, event):
        self._rows.append(event)

    def for_actor(self, actor, stop):
        candidate = hash(actor)
        for i in range(*slice(stop).indices(len(self))):
            if self._rows[i] is None and self._actors[i] != candidate:
                continue
            event = self[i]
            if event.get("actor") == actor:
                yield event

    def _attach(self, start, raw, entry):
        # The process retains only immutable offsets, identities and actor
        # filters. The bytes and any expanded JSON belong to this open.
        self._prefix.append(entry)
        count = len(entry.ids)
        if count:
            self._starts.append(start)
            self._blocks[start] = [raw, entry.offsets, count]
            self._rows[start:] = [None] * count
            self._actors.extend(entry.actors)

    @staticmethod
    def _decode_batch(raw):
        # Iterate physical lines without allocating a second segment of
        # split bytes. Other layouts retain the ordinary scanner's BOM,
        # partial-line and last-key-wins rules.
        # Three bulk scans can prove this whole segment belongs to the
        # ASCII subset. No backslash means no escape can decode to DEL or
        # non-ASCII. Mixed segments still classify each line independently.
        plain_segment = raw.isascii() and b"\\" not in raw and b"\x7f" not in raw
        decode = None if plain_segment else _digest_decoder().decode
        plain = json.JSONDecoder(parse_int=_safe_int, parse_float=_other_number,
                                 parse_constant=_other_number).raw_decode
        batch = []
        ascii_rows = bytearray()
        offsets = []
        pos = 0
        try:
            for line in io.BytesIO(raw):
                start = pos
                pos += len(line)
                if line == b"\n":
                    continue
                if not line.startswith(b'{"'):
                    return None
                # The only JSON escape that could introduce another code
                # point is \uXXXX. Prove the subset per line, including keys,
                # then re-encode sorted objects for the digest in both paths.
                if plain_segment or (line.isascii() and b"\\u" not in line and b"\x7f" not in line):
                    obj, end = plain(line.decode("ascii"))
                    if end != len(line) and line[end:] not in (b"\n", b"\r\n"):
                        return None
                    batch.append(obj)
                    ascii_rows.append(1)
                else:
                    batch.append(decode(line.decode("utf-8", "surrogatepass")))
                    ascii_rows.append(0)
                offsets.append(start)
        except (_UseReference, json.JSONDecodeError):
            return None
        offsets.append(pos)
        return batch, tuple(offsets), iter(ascii_rows)

    def speculative_check(self, workers):
        # This process can serve several unrelated journals. A prior index
        # suppresses work only for matching bytes; consume() alone decides
        # whether they belong to an unchanged prefix in the correct order.
        tokens = frozenset(entry.token for entry in self._previous)

        def check(raw, digest):
            if ((len(raw), digest) in tokens or len(self) >= _INDEX_MAX_EVENTS
                    or len(self._prefix) >= _INDEX_MAX_SEGMENTS):
                return None
            return workers.check(raw, digest)

        return check

    def _end_prefix(self):
        if self._previous:
            # From the first miss, every candidate must prove its link and
            # uniqueness against the entire already accepted prefix.
            for block in self._prefix:
                self.ids.update(block.ids)
            self._digests.update((digest, key) for key, digest in self.ids.items())
            self._previous = ()

    def consume(self, reader, size, offset):
        start = len(self)
        slot = len(self._prefix)
        # Fall back to the original streaming decoder for unusually large
        # segments. Once a segment differs, all later links must be checked.
        raw = None
        offsets = None
        ascii_rows = None
        if (size <= _INDEX_MAX_BATCH and start == len(self._actors)
                and start < _INDEX_MAX_EVENTS and slot < _INDEX_MAX_SEGMENTS):
            raw = reader.read(size)
            if len(raw) != size:
                raise CorruptionError("Short segmented journal read")
            token = (size, reader.digest.digest())
            if slot < len(self._previous):
                entry = self._previous[slot]
                if entry.token == token and start + len(entry.ids) <= _INDEX_MAX_EVENTS:
                    self._attach(start, raw, entry)
                    return len(entry.ids), offset + size, None
            self._end_prefix()
            candidate = getattr(reader, "candidate", None)
            if candidate is not None:
                first, prior, entry = candidate
                if (entry.token == token and first == start
                        and prior == (self[-1]["event_digest"] if start else None)
                        and start + len(entry.ids) <= _INDEX_MAX_EVENTS
                        and self.ids.keys().isdisjoint(entry.ids)
                        and self._digests.keys().isdisjoint(entry.ids.values())):
                    self.ids.update(entry.ids)
                    self._digests.update((h, key) for key, h in entry.ids.items())
                    self._attach(start, raw, entry)
                    # Still private until publish(). Select proof candidates
                    # independently of the worker and recheck their complete
                    # envelopes against the actual predecessor and genesis.
                    for pos in entry.proofs:
                        i = start + pos
                        JournalStore._validate_events(self, ((i, self[i]),), {}, {})
                    return len(entry.ids), offset + size, None
            decoded = self._decode_batch(raw)
            if decoded is None:
                batch, end, partial = JournalStore._scan_bytes(raw, offset)
            else:
                batch, offsets, ascii_rows = decoded
                end, partial = offset + size, None
        else:
            self._end_prefix()
            batch, end, partial = JournalStore._scan_stream(reader, size, offset)
        if partial is not None:
            raise CorruptionError("Incomplete record in segmented journal")
        self._rows.extend(batch)
        JournalStore._validate_events(self, enumerate(batch, start), self.ids, self._digests,
                                      ascii_rows=ascii_rows)
        if (raw is not None and len(self) <= _INDEX_MAX_EVENTS
                and raw.count(b"\n") <= len(batch) + 1):
            ids = MappingProxyType({ev["event_id"]: ev["event_digest"] for ev in batch})
            actors = tuple(hash(ev.get("actor")) if isinstance(ev.get("actor"), str)
                           else hash(None) for ev in batch)
            if offsets is None:
                # Match _scan_stream's blank-line handling for noncanonical JSON.
                stream = io.BytesIO(raw)
                starts = [stream.tell() - len(line) for line in stream if line.strip()]
                offsets = (*starts, size)
            if len(offsets) == len(batch) + 1:
                self._attach(start, raw, _SegmentIndex(token, ids, actors, offsets))
        return len(batch), end, None

    def publish(self):
        # Called only after layout, chain and committed count checks. A
        # concurrent eviction can affect speed but never select a generation.
        global _segment_index
        self._digests.clear()
        if self._previous:
            # An identical prefix may be shorter than the prior generation.
            # Use only the rechecked blocks, with a private map for appends.
            self.ids = ChainMap({}, *(block.ids for block in self._prefix))
        self._previous = ()
        with _segment_index_lock:
            _segment_index = tuple(self._prefix)
        self._prefix.clear()


class JournalStore:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.events_path = os.path.join(data_dir, SEGMENT_FILENAME)
        self.head_path = os.path.join(data_dir, HEAD_FILENAME)
        self._events = []       # 已加载事件（内存镜像）
        self._by_id = {}        # event_id -> event
        self._head = _empty_head()
        self._segments = None
        self._verified_sealed = ()

    # ---- 属性 ----
    @property
    def events(self):
        return list(self._events)

    @property
    def head(self):
        return dict(self._head)

    @property
    def last_event(self):
        return None if not self._events else dict(self._events[-1])


    # ---- 链校验 ----
    @staticmethod
    def validate_chain(events):
        """校验事件流：字段 / digest 自洽 / sequence 严格 +1 / 链连续性 / 重复检测。

        duplicate sequence -> REJECT；duplicate event_id -> REJECT_AS_DUPLICATE_HISTORY；
        same id diff digest -> CORRUPTION；diff id same digest -> INTEGRITY_ANOMALY。
        纯函数（不访问实例状态）；SQLite Projection full rebuild 复用同一校验。
        """
        JournalStore._validate_events(events, enumerate(events), {}, {})

    # ---- head ----
    def _load_head_file(self):
        data = _load_json_file(self.head_path)
        if not isinstance(data, dict):
            return None
        required = ("last_event_id", "last_event_digest", "last_event_sequence", "active_segment", "byte_offset")
        for field in required:
            if field not in data:
                return None
        return data

    def _head_matches_chain(self, head, events):
        if not events:
            return head.get("last_event_sequence") == 0 and head.get("last_event_id") is None
        last = events[-1]
        return (head.get("last_event_sequence") == last["sequence_number"]
                and head.get("last_event_id") == last["event_id"]
                and head.get("last_event_digest") == last["event_digest"])

    def _rebuild_head_from_chain(self, events, last_good_offset):
        if not events:
            return _empty_head()
        last = events[-1]
        return {
            "last_event_id": last["event_id"],
            "last_event_digest": last["event_digest"],
            "last_event_sequence": last["sequence_number"],
            "active_segment": SEGMENT_FILENAME,
            "byte_offset": last_good_offset,
        }

    def _save_head(self, head):
        _atomic_write(self.head_path, (canonical_json(head) + "\n").encode("utf-8"))

    @staticmethod
    def _incomplete_append(line):
        # The scanner also reports malformed *complete* lines. Only accept
        # an unterminated object whose decoder stopped at EOF or in a string.
        if not line.startswith(b"{") or line.endswith(b"\n"):
            return False
        try:
            json.loads(line)
        except json.JSONDecodeError as exc:
            return exc.pos == len(exc.doc) or exc.msg.startswith("Unterminated string")
        return False

    def _truncate_tail(self, last_good_offset, stamp, expected):
        """Under WriterLock, recheck the exact scanned file before any truncation."""
        with open(self.events_path, "r+b") as f:
            def unchanged():
                info = os.fstat(f.fileno())
                return (info.st_nlink == 1 and _file_stamp(info) == stamp
                        and _file_stamp(os.lstat(self.events_path)) == stamp)

            if (not unchanged() or hashlib.file_digest(f, "sha256").digest() != expected
                    or not unchanged()):
                raise CorruptionError("Journal changed before tail recovery or has aliases")
            f.truncate(last_good_offset)
            f.flush()
            os.fsync(f.fileno())

    @staticmethod
    def _validate_events(events, indexed_events, seen_ids, seen_digests, *,
                         ascii_rows=None, local_segment=False):
        """Validate each indexed event against its full chain and the verified prefix indices."""
        for i, ev in indexed_events:
            if not isinstance(ev, dict):
                raise CorruptionError("事件不是对象: %r" % (ev,))
            for field in REQUIRED_ENVELOPE_FIELDS:
                if field not in ev:
                    raise CorruptionError("事件 %s 缺字段 %s" % (i + 1, field))
            if not EVT_ID_RE.match(ev["event_id"]):
                raise CorruptionError("事件 event_id 格式非法: %r" % (ev["event_id"],))
            if ev["event_type"] not in EVENT_TYPES:
                raise CorruptionError("未知 event_type: %r" % (ev["event_type"],))
            if ev["producer"] not in PRODUCERS:
                raise CorruptionError("未知 producer: %r" % (ev["producer"],))
            if ev["event_schema_version"] != event_version(ev["event_type"]):
                raise CorruptionError("不支持的 event_schema_version: %r" % (ev["event_schema_version"],))
            if (not isinstance(ev["sequence_number"], int)
                    or isinstance(ev["sequence_number"], bool)
                    or not (SEQUENCE_MIN <= ev["sequence_number"] <= RUNTIME_COUNTER_MAX)):
                raise CorruptionError(
                    "sequence_number 非法（超出 runtime counter 域）: %r"
                    % (ev.get("sequence_number"),))
            if not SHA256_RE.match(ev["event_digest"]):
                raise CorruptionError("event_digest 格式非法: %r" % (ev.get("event_digest"),))
            if type(ev) is dict:
                preimage = ev.copy()
                del preimage["event_digest"]
            else:
                preimage = {k: v for k, v in ev.items() if k != "event_digest"}
            if ascii_rows is None:
                digest = jcs_sha256_hex(preimage)
            elif next(ascii_rows):
                digest = _ascii_hash(preimage).hex()
            else:
                digest = _decoded_hash(preimage).hex()
            if digest != ev["event_digest"]:
                raise CorruptionError("事件 %s event_digest 自校验失败（内容被篡改）" % (i + 1,))
            expected = i + 1
            # The verified prefix, including any cached part, has exactly
            # sequences 1..i. No separate set of those integers is needed.
            if ev["sequence_number"] < expected:
                raise RejectedError("duplicate sequence -> REJECT: %d" % ev["sequence_number"])
            if ev["sequence_number"] != expected:
                raise CorruptionError("sequence gap / 乱序: 期望 %d 实际 %d" % (expected, ev["sequence_number"]))
            if ev["event_id"] in seen_ids:
                if seen_ids[ev["event_id"]] != ev["event_digest"]:
                    raise CorruptionError("same event_id different digest -> CORRUPTION: %s" % ev["event_id"])
                raise RejectedError("same event_id same digest -> REJECT_AS_DUPLICATE_HISTORY: %s" % ev["event_id"])
            if ev["event_digest"] in seen_digests:
                raise IntegrityAnomalyError(
                    "different event_id same digest -> INTEGRITY_ANOMALY_HASH_COLLISION: %s vs %s"
                    % (seen_digests[ev["event_digest"]], ev["event_id"]))
            if i == 0:
                if ev["previous_event_digest"] is not None:
                    raise CorruptionError("genesis 事件 previous_event_digest 必须为 null")
            else:
                if ev["previous_event_digest"] != events[i - 1]["event_digest"]:
                    raise CorruptionError("事件 %d previous_event_digest 链断裂" % (i + 1,))
            seen_ids[ev["event_id"]] = ev["event_digest"]
            seen_digests[ev["event_digest"]] = ev["event_id"]
            if ev["event_type"] == COMMITMENT_EVENT and not local_segment:
                try:
                    verify_prefix(ev, events)
                except ValueError as exc:
                    raise CorruptionError(str(exc)) from exc

    @staticmethod
    def _scan_bytes(raw, base_offset=0):
        return JournalStore._scan_stream(io.BytesIO(raw), len(raw), base_offset)

    @staticmethod
    def _scan_stream(stream, size, base_offset=0):
        """Decode at most the initial handle length, including a final unterminated line."""
        events = []
        last_good = base_offset
        partial = None
        pos = 0
        decode = _scan_decoder()
        while pos < size:
            line = stream.readline(size - pos)
            end = pos + len(line)
            if not line or (end < size and not line.endswith(b"\n")):
                raise CorruptionError("Journal ended before its observed length")
            if partial is not None:
                # Detect short reads even past the malformed line, before a
                # writer can decide to truncate the uncommitted tail.
                pos = end
                continue
            try:
                # Two leading ASCII bytes rule out UTF-16/32 and BOMs.
                # Match json.loads(bytes) for escaped and raw surrogates.
                if line.startswith(b'{"') and line.endswith((b"}\n", b"}")):
                    events.append(decode(line.decode("utf-8", "surrogatepass")))
                else:
                    stripped = line.strip()
                    if stripped:
                        events.append(json.loads(stripped))
            except json.JSONDecodeError:
                partial = (base_offset + pos, line)
            else:
                last_good = base_offset + end
            pos = end
        return events, last_good, partial

    # ---- load ----
    def load(self, committed_event_count=None, read_only=False, *, _indexed=False,
             _defer_repairs=None):
        """加载 segment + 校验链 + 重建 head + 恢复 partial tail。

        committed_event_count: 最新 checkpoint 的 event_count；用于判定 partial tail
        是否触及 committed 区域（触及 -> CORRUPTION，禁止自动恢复）。
        read_only=True：不写盘——不截断 partial tail、不落盘重建 head
        （仅内存重建；供 read-only scan/replay 与 writer 并存）。
        返回 (events, head, stats)。
        """
        return self._load(committed_event_count, read_only, (), _indexed, _defer_repairs)

    def rescan_for_commitment(self):
        """Fresh independent bytes under the same writer lock, including sealed files."""
        fresh = JournalStore(self.data_dir)
        events, head, stats = fresh._load(None, True, self._verified_sealed)
        return fresh, events, head, stats

    def _load(self, committed_event_count, read_only, verified_sealed, indexed=False,
              defer_repairs=None):
        self._verified_sealed = ()
        events = None
        last_good = 0
        partial = None
        segmented_events = []
        # A head published after a concurrent reader has measured the file
        # may describe a later append. Compare only the hint seen beforehand.
        head = self._load_head_file()
        try:
            window = _ReplayEvents() if indexed else None
            with _ScanWorkers() as workers:
                self._segments = SegmentedJournal.load(
                    self.data_dir, self._scan_stream, segmented_events,
                    consume=window.consume if indexed else None,
                    sealed_sizes=window.sealed_sizes() if indexed else (),
                    cold_check=(window.speculative_check(workers) if indexed
                                and sys.executable and not getattr(sys, "frozen", False) else None))
        except (SegmentError, UnicodeError, OSError) as exc:
            raise CorruptionError("Cannot verify segmented journal: %s" % exc) from exc
        if self._segments is not None and indexed:
            if committed_event_count is not None and len(window) < committed_event_count:
                raise CorruptionError("Segmented journal shorter than checkpoint")
            window.publish()
            events = window
            last_good = self._segments.size
        elif self._segments is not None:
            events = segmented_events
            # Only reuse a contiguous, byte-identical prefix from an earlier
            # successful chain check. The layout marker itself confers no trust.
            # Open always passes (), so there is no cross-open chain cache.
            prefix = 0
            for old, current in zip(verified_sealed, self._segments.scanned_sealed):
                if old != current:
                    break
                prefix += current[1]
            if prefix:
                ids = {events[i]["event_id"]: events[i]["event_digest"] for i in range(prefix)}
                digests = {value: key for key, value in ids.items()}
                self._validate_events(events, enumerate(events[prefix:], prefix), ids, digests)
                del ids, digests
            else:
                self.validate_chain(events)
            if committed_event_count is not None and len(events) < committed_event_count:
                raise CorruptionError("Segmented journal shorter than checkpoint")
            last_good = self._segments.size
        elif os.path.exists(self.events_path):
            cache_key = os.path.abspath(self.events_path)
            with open(self.events_path, "rb") as f:
                info = os.fstat(f.fileno())
                raw_len = info.st_size
                scanned = None
                if raw_len > _JOURNAL_PREFIX_CACHE_MAX_BYTES:
                    # Keep only the engine's event list for large segments.
                    # No whole-file bytes or second decoded copy in the cache.
                    with _JOURNAL_PREFIX_CACHE_LOCK:
                        _JOURNAL_PREFIX_CACHE.pop(cache_key, None)
                    scanned = f if read_only else _HashedReader(f)
                    events, last_good, partial = self._scan_stream(scanned, raw_len)
                    self.validate_chain(events)
                else:
                    raw = f.read(raw_len)
                    if len(raw) != raw_len:
                        raise CorruptionError("Journal ended before its observed length")
            if events is None and raw_len >= _JOURNAL_PREFIX_CACHE_MIN_BYTES:
                with _JOURNAL_PREFIX_CACHE_LOCK:
                    cached = _JOURNAL_PREFIX_CACHE.get(cache_key)
                prefix_hash = None
                if cached is not None and raw_len >= cached["prefix_len"]:
                    prefix_len = cached["prefix_len"]
                    # A complete final JSON value may have been written without a newline.
                    # If more bytes follow it, the parser must reconsider that last line.
                    if raw_len == prefix_len or raw[prefix_len - 1:prefix_len] == b"\n":
                        prefix_hash = hashlib.sha256(memoryview(raw)[:prefix_len])
                if prefix_hash is not None and prefix_hash.digest() == cached["prefix_sha256"]:
                    # Keep the verified event values private to the cache.
                    events = [_copy_decoded_json(ev) for ev in cached["events"]]
                    if raw_len == cached["prefix_len"]:
                        last_good = cached["prefix_len"]
                    else:
                        tail_events, last_good, partial = self._scan_bytes(
                            raw[cached["prefix_len"]:], base_offset=cached["prefix_len"])
                        events.extend(tail_events)
                        if tail_events:
                            seen_ids = dict(cached["seen_ids"])
                            seen_digests = dict(cached["seen_digests"])
                            self._validate_events(
                                events, enumerate(tail_events, start=len(cached["events"])),
                                seen_ids, seen_digests)
                            if partial is None:
                                prefix_hash.update(memoryview(raw)[cached["prefix_len"]:last_good])
                                new_entry = {
                                    "prefix_len": last_good,
                                    "prefix_sha256": prefix_hash.digest(),
                                    "events": cached["events"] + tuple(map(_copy_decoded_json, tail_events)),
                                    "seen_ids": seen_ids,
                                    "seen_digests": seen_digests,
                                }
                                _publish_verified_prefix(cache_key, cached, new_entry)
            if events is None:
                events, last_good, partial = self._scan_bytes(raw, base_offset=0)
                if events:
                    seen_ids = {}
                    seen_digests = {}
                    self._validate_events(events, enumerate(events), seen_ids, seen_digests)
                    if partial is None and last_good >= _JOURNAL_PREFIX_CACHE_MIN_BYTES:
                        new_entry = {
                            "prefix_len": last_good,
                            "prefix_sha256": hashlib.sha256(raw[:last_good]).digest(),
                            "events": tuple(map(_copy_decoded_json, events)),
                            "seen_ids": seen_ids,
                            "seen_digests": seen_digests,
                        }
                        _publish_verified_prefix(cache_key, cached, new_entry)
        else:
            events, last_good, partial = [], 0, None
        self._events = events
        self._by_id = events.ids if isinstance(events, _ReplayEvents) else {
            ev["event_id"]: ev for ev in events}

        stats = {"partial_recovered": False, "head_rebuilt": False}

        if (self._segments is None and head and type(head["last_event_sequence"]) is int
                and head["last_event_sequence"] > len(events)
                and isinstance(head["last_event_id"], str) and EVT_ID_RE.fullmatch(head["last_event_id"])
                and isinstance(head["last_event_digest"], str) and SHA256_RE.fullmatch(head["last_event_digest"])):
            raise CorruptionError("Published journal head is ahead of available records")
        if partial is not None:
            start, line = partial
            if (start != last_good or start + len(line) != raw_len
                    or not self._incomplete_append(line)):
                raise CorruptionError("Malformed journal record outside a recoverable final append")
            if committed_event_count is not None and len(events) < committed_event_count:
                raise CorruptionError(
                    "committed 区域出现 partial/缺失：checkpoint event_count=%d 但仅 %d 个完整事件"
                    % (committed_event_count, len(events)))
            # A hint is not authority to accept data, but evidence of a
            # previously published record rules out automatic tail removal.
            if head and type(head["byte_offset"]) is int and head["byte_offset"] > last_good:
                raise CorruptionError("Journal head extends into an incomplete record")
            if read_only:
                stats["partial_detected"] = True
            else:
                stamp = _file_stamp(info)
                expected = (scanned.digest.digest() if scanned is not None
                            else hashlib.sha256(raw).digest())

        rebuild = (head is None or not self._head_matches_chain(head, events)
                   or (self._segments is not None and
                       (head["active_segment"] != SEGMENT_FILENAME or head["byte_offset"] != last_good)))
        if rebuild:
            head = self._rebuild_head_from_chain(events, last_good)
            if read_only:
                stats["head_rebuilt_in_memory"] = True
        if not read_only and (partial is not None or rebuild):
            def repair():
                if partial is not None:
                    self._truncate_tail(last_good, stamp, expected)
                    stats["partial_recovered"] = True
                if rebuild:
                    self._save_head(head)
                    stats["head_rebuilt"] = True

            if defer_repairs is None:
                repair()
            else:
                defer_repairs.append(repair)
        self._head = head
        if self._segments is not None:
            self._verified_sealed = tuple(self._segments.scanned_sealed)
        return events, head, stats

    # ---- append ----
    def verify_sealed_segments(self):
        """Reject metadata drift before checkpointing an open segmented writer."""
        if self._segments is not None:
            try:
                self._segments.verify_sealed_segments()
            except SegmentError as exc:
                raise OSError("Cannot checkpoint changed journal segments") from exc

    def append(self, env_with_digest):
        """追加完整事件行：写 + flush + fsync -> DURABLE -> 原子更新 journal_head。"""
        line = (canonical_json(env_with_digest) + "\n").encode("utf-8")
        if self._segments is not None:
            try:
                self._segments.append(line)
            except SegmentError as exc:
                raise OSError("Cannot append to changed journal layout") from exc
            except OSError as exc:
                exc.uncertain_journal_event_id = env_with_digest["event_id"]
                raise
            size = self._segments.size
        else:
            self._append_single(line, env_with_digest["event_id"])
            size = os.path.getsize(self.events_path)
        self._events.append(env_with_digest)
        self._by_id[env_with_digest["event_id"]] = env_with_digest
        self._head = self._rebuild_head_from_chain(self._events, size)
        self._save_head(self._head)
        return env_with_digest

    def _append_single(self, line, event_id):
        write_started = False
        try:
            with open(self.events_path, "a+b") as f:
                if f.seek(0, os.SEEK_END) == 0:
                    # Publish the empty segment's directory entry before its first event.
                    sync_directory(self.data_dir)
                else:
                    # Replay accepts a complete final JSON value without LF.
                    # Include its separator in the same durable append.
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        line = b"\n" + line
                write_started = True
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            if write_started:
                exc.uncertain_journal_event_id = event_id
            raise

    def events_for_actor(self, actor, stop):
        if isinstance(self._events, _ReplayEvents) and isinstance(actor, str):
            return self._events.for_actor(actor, stop)
        return (e for e in self._events[:stop] if e.get("actor") == actor)

    def event_window(self, start, stop):
        """New list, same event objects as events[start:stop], without expanding the prefix."""
        return self._events[start:stop]

    def latest_sequence(self, kind):
        return next((e["sequence_number"] for e in reversed(self._events)
                     if e["event_type"] == kind), None)

    def has_event(self, event_id):
        return event_id in self._by_id
