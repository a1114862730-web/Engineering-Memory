"""Content-Addressed Incremental Sharded Read Model Builder v0.2 (EMH_READMODEL_V2).

Design contract (Git-grade content-addressed tree):
  1. Deterministic hash-bucket sharding (`sha256(entity_id)[0] % 64`):
     adding or updating 1 entity modifies AT MOST 1 shard per entity type,
     leaving unchanged shards bit-for-bit identical across commits.
  2. Linear dependency scan, incremental rendering and hardlink (`os.link`)
     reuse for unchanged shards. Reused shards are verified on disk by SHA-256
     against the previous manifest before reuse; any on-disk tamper triggers
     automatic full rebuild of the affected shard.
  3. Compact O(rooms) `catalog/catalog.json` pointing to per-room shard
     indexes (`rooms/<slug>/<type>/index.json`), eliminating O(N) monolithic
     catalog rewrites.
  4. Preserves all frozen v0.1 boundaries:
     - READMODEL_FIELD_POLICY whitelist (ALLOW / OMIT / REDACT)
     - HIGH_RISK_SECRET_PATTERNS blocking + secondary output scan
     - Prohibition against raw canonical_json dumps in output files
     - Frontdoor `README.md` with `EMH_FRONTDOOR_V1` marker
     - Staged directory swap via `ReadModelBuilder._rename_directory`
     - Strict read-only consumption of checkpoint-bound SQLite Projection
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import sys
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Mapping
from contextlib import contextmanager
from itertools import chain, islice
from threading import BoundedSemaphore, Lock

from . import journal, readmodel_builder as rb

from .envelope import ID_FIELD_BY_TYPE
from .jcs import canonical_json, jcs_sha256_hex
from .readmodel_builder import (
    BUILD_STATUS_BUILDING,
    BUILD_STATUS_READY,
    BuildInvalidError,
    BuildNotPublishableError,
    DEFAULT_SCOPE_STATUSES,
    ENTITY_TYPE_ORDER,
    FRONTDOOR_MARKER,
    ReadModelBuilder,
    ReadModelBuilderError,
    UNRESOLVED_ROOM_BUCKET,
    _build_digest_position_index,
    _canonical_dump_present,
    _document_scan_cache,
    _now_iso,
    _parse_date,
    _reuse_build_scans,
    _room_slug,
    _scan_output_content,
    _sha256_text,
)

READMODEL_V2_SCHEMA_VERSION = "0.2"
BUILDER_V2_VERSION = "0.2.0"
SHARD_COUNT = 64
_RENDER_BATCH = 32

ENTITY_TYPE_DIRNAME = {
    "MEMORY": "memories",
    "DECISION": "decisions",
    "INCIDENT": "incidents",
    "RELATION": "relations",
    "PROMOTION": "promotions",
    "PROVENANCE": "provenance",
}


def __getattr__(name):
    # Preserve the module's constructor import for existing callers without
    # loading SQL and schema dependencies in the isolated renderer.
    if name == "SQLiteProjection":
        from .sqlite_projection import SQLiteProjection
        return SQLiteProjection
    raise AttributeError(name)


def shard_bucket_for_entity(entity_id: str, shard_count: int = SHARD_COUNT) -> int:
    """Deterministic content-addressed bucket independent of insert order."""
    return hashlib.sha256(entity_id.encode("utf-8")).digest()[0] % shard_count


def _sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(64 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


_BASE_RENDER_POLICY = "953868a87374624e87dedaf298f3974c5330094b6b3e950b28ef59db72d3c517"
_PARALLEL_MIN = 8192
_PUBLICATION_LIMIT = 16
_PUBLICATIONS = OrderedDict()
_PUBLICATION_LOCK = Lock()
_RENDER_CODE = ("import sys; sys.path.append(sys.argv[1]); "
                "from runtime.readmodel_v2_sharded import _serve_render; _serve_render()")


def _reset_publications_after_fork():
    # A different parent thread may have held the old lock during fork.
    global _PUBLICATION_LOCK, _PUBLICATIONS
    _PUBLICATION_LOCK = Lock()
    _PUBLICATIONS = OrderedDict()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_publications_after_fork)


def _publication_key(db_path, output_dir, count):
    # Never persist this witness beside the files it authenticates. Keep no
    # paths, entity data or mutable result dictionaries in the registry.
    paths = [os.fsencode(os.path.realpath(path)) for path in (db_path, output_dir)]
    return os.getpid(), count, hashlib.sha256(b"\0".join(paths)).digest()


def _remember_publication(key, witness):
    with _PUBLICATION_LOCK:
        _PUBLICATIONS[key] = witness
        _PUBLICATIONS.move_to_end(key)
        if len(_PUBLICATIONS) > _PUBLICATION_LIMIT:
            _PUBLICATIONS.popitem(last=False)


def _scan_policy():
    # Preserve v0.2 fingerprints for the original policy. Different rules
    # must neither consume these outputs nor seed a later default build.
    return jcs_sha256_hex([[(p.pattern, int(p.flags)) for p in rules]
                           for rules in (rb.HIGH_RISK_SECRET_PATTERNS, rb.KEYWORD_ONLY_PATTERNS)])


def _render_policy():
    return jcs_sha256_hex([_scan_policy(), rb.READMODEL_FIELD_POLICY, rb.SENSITIVITY_BLOCKED,
                           rb.DEFAULT_SCOPE_STATUSES, rb.HIGH_AUTHORITY_LEVELS, rb.EVALUATOR_VERSION,
                           READMODEL_V2_SCHEMA_VERSION, BUILDER_V2_VERSION])


def _render_packet(snapshot, rel_index, room_id, etype, bucket, count, scope, date, ids, path, limit):
    # The parent alone can access the verified writer. Send full JSON strings,
    # including omitted fields, and explicit direct dependencies. Complex
    # relation buckets stay on the ordinary in-process path.
    rows = snapshot["entities"]._rows
    refs = snapshot["_references"]
    owners = snapshot["_provenance_used_by"]
    related = set()
    reverse = {}
    for eid in ids:
        if (eid in rel_index["supersedes_in"] or eid in rel_index["supersedes_out"]
                or eid in rel_index["contradicts"]):
            return None
        ref = refs.get(eid)
        if type(ref) is str:
            related.add(ref)
        elif ref:
            related.update(ref)
        if etype == "PROVENANCE" and eid in owners:
            reverse[eid] = owners[eid]
    if any(key not in rows or rows[key][1] != "PROVENANCE" for key in related):
        return None
    selected = {}
    objects = []
    size = 0
    for eid in chain(ids, sorted(related)):
        row = rows[eid]
        size += len(row[5])
        if size > 12 << 20:
            return None
        if eid not in selected:
            selected[eid] = row[1]
            objects.append(row[5])
    room = snapshot["rooms"][room_id]
    options = {k: room.get(k) for k in ("status", "default_detail_search")}
    # The writer already verified each complete JSON object. Preserve the
    # exact text inside one array instead of quoting and decoding it twice.
    header = json.dumps([_render_policy(), path, room_id, etype, bucket, count, scope, date,
                         ids, list(selected.items()), reverse, options, limit], ensure_ascii=False,
                        separators=(",", ":"))
    packet = (header + "\n[" + ",".join(objects) + "]").encode("utf-8")
    return packet if len(packet) <= limit and len(packet) < journal._FRAME_LIMIT else None


def _render_one(packet):
    header, objects = packet.split(b"\n", 1)
    policy, path, rid, kind, bucket, count, scope, date, ids, selected, reverse, room, limit = json.loads(header)
    if policy != _render_policy():
        return b"-"
    entities = {key: {"entity_type": t, "entity": value}
                for (key, t), value in zip(selected, json.loads(objects), strict=True)}
    if not all("extensions" in entities[key]["entity"] for key in ids):
        return b"-"
    snapshot = {"entities": entities, "rooms": {rid: room}, "_digests": {},
                "_provenance_used_by": reverse, "_scanned_outputs": {}}
    # Pure rendering methods only. There is no projection or output directory.
    renderer = object.__new__(ReadModelBuilderV2)
    renderer.shard_count = count
    index = renderer._build_relation_index({"entities": {}})
    blocked, keywords = [], []
    entries = renderer._shard_entries(snapshot, kind, ids, _parse_date(date), index, blocked, keywords)
    text = renderer._checked_shard(snapshot, path, rid, kind, bucket, scope, entries)
    if blocked or keywords or snapshot["_scanned_outputs"][path][2]:
        return b"-"
    body = text.encode("utf-8")
    if len(body) + 64 > min(limit, journal._FRAME_LIMIT):
        return b"-"
    binding = hashlib.sha256(packet).digest()
    proof = hashlib.sha256(binding)
    proof.update(body)
    return binding + proof.digest() + body


def _serve_render():
    # Private interpreter with bounded frames. Never transfer credentials,
    # file handles, workspace paths, or Python objects to/from the parent.
    rb._ENTITY_ENTRY_CACHE_MAX = 0
    while sys.stdin.buffer.peek(1):
        packet = journal._read_frame(sys.stdin.buffer)
        journal._send_frame(sys.stdout.buffer, _render_one(packet))
        rb._PERSISTENT_SCAN_CACHE.clear()
        del packet


def _render_request(workers, packet):
    return journal._request(workers, _RENDER_CODE, packet)


def _render_remote(workers, packet):
    reply = _render_request(workers, packet)
    if reply == b"-":
        return ""  # Valid decline. Preserve the audit via serial rendering.
    if not reply or len(reply) <= 64 or reply[:32] != hashlib.sha256(packet).digest():
        return None
    body = memoryview(reply)[64:]
    proof = hashlib.sha256(reply[:32])
    proof.update(body)
    if reply[32:64] != proof.digest():
        return None
    try:
        return str(body, "utf-8")
    except UnicodeDecodeError:
        return None


def _available_cpus():
    try:
        if hasattr(os, "sched_getaffinity"):
            return len(os.sched_getaffinity(0))
        return getattr(os, "process_cpu_count", os.cpu_count)() or 1
    except (OSError, NotImplementedError):
        return 1


def _render_width(records, buckets):
    # Startup costs dominate small batches. Leave room for the writer and
    # other applications on hosts with many logical processors.
    if records < 32768 or buckets < 8:
        return 3
    return max(3, min(8, _available_cpus() // 2))


@contextmanager
def _render_workers(width):
    # Only one large render can expand, and only when no scanner has taken
    # any of the three shared permits. Never wait for a busy reader.
    shared = journal._cold_slots
    held = 0
    try:
        try:
            if width > 3:
                while held < 3 and shared.acquire(blocking=False):
                    held += 1
            if held != 3:
                while held:
                    shared.release()
                    held -= 1
                width = 3
            group = journal._ScanWorkers(slots=BoundedSemaphore(width) if held else shared)
        except (OSError, RuntimeError):
            yield 0, None
            return
        with group as workers:
            yield width, workers
    finally:
        for _ in range(held):
            shared.release()


def _render_buckets(snapshot, rel_index, room_id, etype, count, scope, date, plan):
    if (etype not in ("MEMORY", "PROVENANCE") or type(snapshot["entities"]) is not _BuildEntities
            or snapshot["_render_policy"] != _BASE_RENDER_POLICY or snapshot.get("_serial_render")):
        return {}
    pending = [item for item in plan if item[3] is None]
    records = sum(len(item[1]) for item in pending)
    if records < _PARALLEL_MIN:
        return {}
    with _render_workers(_render_width(records, len(pending))) as (width, workers):
        if not width:
            snapshot["_serial_render"] = True
            return {}
        return _dispatch_render(snapshot, rel_index, room_id, etype, count, scope, date,
                                iter(pending), width, workers)


def _dispatch_render(snapshot, rel_index, room_id, etype, count, scope, date, pending, width, workers):
    results = {}
    try:
        pool = ThreadPoolExecutor(max_workers=width)
    except (OSError, RuntimeError):
        snapshot["_serial_render"] = True
        return results
    # Preserve the aggregate request and reply frame budgets on wide batches.
    # Oversize buckets take the ordinary serial path.
    packet_limit = (3 * journal._FRAME_LIMIT) // width
    with pool:
        tasks = deque()
        while True:
            for bucket, ids, path, _ in pending:
                packet = _render_packet(snapshot, rel_index, room_id, etype, bucket, count,
                                        scope, date, ids, path, packet_limit)
                if packet is not None:
                    try:
                        tasks.append((path, pool.submit(_render_remote, workers, packet)))
                        if len(tasks) == width:
                            break
                    except (OSError, RuntimeError):
                        snapshot["_serial_render"] = True
                        return results
            if not tasks:
                break
            path, task = tasks.popleft()
            try:
                text = task.result()
            except (OSError, EOFError):
                # An I/O failure escaping the channel has the same meaning
                # as a missing reply. Still join the workers before cleanup.
                text = None
            if text is None:
                # Stop refilling on channel failure. Unsent and outstanding
                # buckets take the ordinary serial path.
                snapshot["_serial_render"] = True
                return results
            if text:
                results[path] = text
    return results


class _BuildEntities(Mapping):
    """Build-local view. Only materialize detached values for rendering and checks."""

    def __init__(self, rows):
        from .sqlite_projection import _copy_decoded_json
        self._copy = _copy_decoded_json
        self._rows = rows
        self._detached = {}

    def __len__(self):
        return len(self._rows)

    def __iter__(self):
        return iter(self._rows)

    def __contains__(self, key):
        return key in self._rows

    def __getitem__(self, key):
        record = self._detached.get(key)
        if record is None:
            _, kind, entity, digest, _, _ = self._rows[key]
            record = {"entity_type": kind, "entity": self._copy(entity),
                      "entity_digest": digest}
            self._detached[key] = record
        return record


class ReadModelBuilderV2(ReadModelBuilder):
    """Content-addressed sharded incremental ReadModel builder (schema v0.2)."""

    def __init__(self, projection, output_dir=None, *, shard_count: int = SHARD_COUNT):
        super().__init__(projection, output_dir=output_dir)
        self.shard_count = shard_count
        self.stats = {}
        self.publish_ms = 0
        self.files_written = 0
        self.bytes_written = 0

    def _verified_rows(self):
        """Borrow only the current committed writer generation after verify()."""
        from .sqlite_projection import SQLiteProjection
        db = self._projection
        if type(db) is not SQLiteProjection or db._read_only or type(self) is not ReadModelBuilderV2:
            return None, None
        conn = db._conn
        if conn.in_transaction:
            return None, None
        token = db._rw_verified_dv
        if token is None or db._rw_verified_result != (True, ()):
            return None, None
        meta = db.metadata()
        snap = db._rw_cached_snap
        borrow = (snap is not None and snap["token"] == token and snap["meta"] == meta
                  and snap["embedded_digests_ok"] and snap["state_digest"] == meta["state_digest"])

        def check():
            if (db._conn is not conn or conn.in_transaction
                    or db._rw_verified_dv != token or db._rw_verified_result != (True, ())
                    or db._rw_mutation_token() != token
                    or (borrow and (db._rw_cached_snap is not snap
                                    or snap["token"] != token or snap["meta"] != meta))):
                raise BuildNotPublishableError("BUILD_NOT_PUBLISHABLE: projection changed during build")

        check()
        return (snap["parsed_by_id"] if borrow else None), check

    def _build_inputs(self):
        # The isolated renderer receives plain JSON, never a live SQL handle.
        from .sqlite_projection import _DeferredEntity, _WriterRows
        from .state import _SnapshotRow
        rows, check = self._verified_rows()
        if rows is None:
            snapshot = self._load_snapshot()
            entities = snapshot["entities"]
            ids = sorted(entities)
            inputs = ((eid, entities[eid]["entity_type"], entities[eid]["entity"]) for eid in ids)
        else:
            entities = _BuildEntities(rows)
            ids = sorted(rows)
            if isinstance(rows, _WriterRows):
                rooms = {eid: entities[eid]["entity"] for eid in ids if rows.rows[eid]["entity_type"] == "ROOM"}
            else:
                rooms = {eid: entities[eid]["entity"] for eid in ids if rows[eid][1] == "ROOM"}
            global_id = next((eid for eid in reversed(rooms) if rooms[eid].get("room_type") == "GLOBAL"), None)
            snapshot = {"entities": entities, "rooms": rooms, "global_room_id": global_id,
                        "meta": self._projection.metadata()}
            if isinstance(rows, _WriterRows):
                inputs = ((eid, rows.rows[eid]["entity_type"], rows.summary_or_entity(eid)) for eid in ids)
            else:
                inputs = ((eid, rows[eid][1], rows[eid][2]) for eid in ids)

        # Keep only immutable IDs and digests from borrowed records. Renderers, the
        # entry cache and the relation index always get detached entities.
        digests = {}
        references = {}
        used_by = {}
        grouped = {}
        relations = {}
        for eid, kind, entity in inputs:
            deferred = type(entity) in (_DeferredEntity, _SnapshotRow)
            if deferred:
                # Both forms describe the same verified text and immutable edges.
                if type(entity) is _SnapshotRow:
                    digests[eid] = rows.rows[eid]["entity_digest"]
                    summary = entity.summary
                else:
                    digests[eid] = entity.digest
                    summary = entity.source.summary
                refs = summary[4] or ()
                evidence = summary[5] or ()
            else:
                digests[eid] = entity.get("entity_digest")
                if kind == "ROOM":
                    continue
                refs = entity.get("provenance_refs") or ()
                evidence = entity.get("evidence_refs") or ()
            if refs or evidence:
                if evidence or len(refs) != 1:
                    refs = sorted(set(refs).union(evidence))
                # The common one-to-one edge needs no separate tuple and list
                # per entity. Never retain a borrowed mutable collection.
                references[eid] = refs[0] if len(refs) == 1 and type(refs[0]) is str else tuple(refs)
                if kind != "PROVENANCE" and kind in ID_FIELD_BY_TYPE:
                    owner = eid if deferred else entity.get(ID_FIELD_BY_TYPE[kind])
                    if owner is not None:
                        for ref in refs:
                            current = used_by.get(ref)
                            if current is None:
                                used_by[ref] = owner if type(owner) is str else [owner]
                            elif type(current) is str:
                                used_by[ref] = [current, owner]
                            else:
                                current.append(owner)
            if kind == "RELATION":
                relations[eid] = entities[eid]
                room_ids = self._rooms_of_relation(snapshot, relations[eid]["entity"])
                for rid in room_ids or [UNRESOLVED_ROOM_BUCKET]:
                    grouped.setdefault(rid, {}).setdefault(kind, []).append(eid)
            else:
                if deferred:
                    rid = summary[0]
                    if kind == "PROVENANCE" and rid == "GLOBAL":
                        rid = snapshot["global_room_id"]
                else:
                    rid = self._room_of(snapshot, kind, entity)
                if rid is None:
                    rid = UNRESOLVED_ROOM_BUCKET
                grouped.setdefault(rid, {}).setdefault(kind, []).append(eid)
        for owners in used_by.values():
            if type(owners) is list and len(owners) > 1:
                owners.sort()
        snapshot["_digests"] = digests
        snapshot["_references"] = references
        snapshot["_provenance_used_by"] = used_by
        rel_index = self._build_relation_index({"entities": relations})
        if check:
            check()
        return snapshot, grouped, rel_index, check

    def _load_previous_manifest(self, key):
        with _PUBLICATION_LOCK:
            witness = _PUBLICATIONS.get(key)
        if witness is None:
            return None
        size, digest = witness
        mpath = os.path.join(os.path.abspath(self.output_dir), "manifest.json")
        if not os.path.isfile(mpath):
            return None
        try:
            with open(mpath, "rb") as fh:
                raw = fh.read(size + 1)
            if len(raw) != size or hashlib.sha256(raw).digest() != digest:
                return None
            data = json.loads(raw)
        except (OSError, ValueError):
            return None
        if (not isinstance(data, dict)
                or data.get("readmodel_schema_version") != READMODEL_V2_SCHEMA_VERSION
                or data.get("builder_version") != BUILDER_V2_VERSION
                or data.get("shard_count") != self.shard_count
                or not isinstance(data.get("files"), dict)
                or not isinstance(data.get("shard_fingerprints"), dict)
                or data.get("build_status") != BUILD_STATUS_READY
                or data.get("file_count") != len(data["files"])
                or not all(isinstance(v, str) for v in data["files"].values())):
            return None
        # V2 records sanitization findings globally without per-shard provenance.
        # Recompute if findings cannot be safely attributed to the current shards.
        audit = data.get("sanitization")
        if (not isinstance(audit, dict) or audit.get("blocked_entities") != []
                or audit.get("flagged_keyword_only") != []):
            return None
        try:
            if jcs_sha256_hex({"files": data["files"]}) != data.get("output_digest"):
                return None
        except ValueError:
            return None
        return data

    def _shard_fingerprint(self, snapshot, room_id, room_status, default_scope,
                           etype, shard_eids, as_of_date_str, rel_index, prov_index):
        """Deterministic cryptographic input fingerprint for one shard."""
        return self._bucket_fingerprints(
            snapshot, room_id, room_status, default_scope, etype, shard_eids,
            as_of_date_str, rel_index, prov_index, single=True)[0][1]

    def _bucket_fingerprints(self, snapshot, room_id, room_status, default_scope,
                             etype, ids, as_of_date_str, rel_index, prov_index, *, single=False):
        """Hash in ID order while partitioning, keeping each bucket's byte stream intact."""
        prefix = hashlib.sha256(
            f"{READMODEL_V2_SCHEMA_VERSION}|{BUILDER_V2_VERSION}|{room_id}|{room_status}|"
            f"{int(bool(default_scope))}|{etype}|{as_of_date_str}\n".encode("utf-8")
        )
        policy = snapshot.get("_render_policy", _BASE_RENDER_POLICY)
        if policy != _BASE_RENDER_POLICY:
            prefix.update(("policy:" + policy + "\n").encode("ascii"))
        buckets = {0: ([], prefix)} if single else {}
        digests = snapshot["_digests"]
        references = snapshot["_references"]
        outgoing = rel_index["supersedes_out"]
        incoming = rel_index["supersedes_in"]
        conflicting = rel_index["contradicts"]
        reverse = etype == "PROVENANCE" and bool(prov_index)
        for eid in ids:
            bucket = 0 if single else shard_bucket_for_entity(eid, self.shard_count)
            group = buckets.get(bucket)
            if group is None:
                group = buckets[bucket] = ([], prefix.copy())
            members, h = group
            members.append(eid)
            edig = digests[eid] or ""
            sup_out = sup_in = contra = prov_sig = ""
            if eid in outgoing:
                sup_out = ",".join(sorted(r["to_entity_id"] for r in outgoing[eid]))
            if eid in incoming:
                sup_in = ",".join(sorted(r["from_entity_id"] for r in incoming[eid]))
            if eid in conflicting:
                contra = ",".join(sorted(
                    r["to_entity_id"] if r["from_entity_id"] == eid else r["from_entity_id"]
                    for r in conflicting[eid]
                ))
            refs = references.get(eid)
            if type(refs) is str:
                prov_sig = f"{refs}:{digests.get(refs, 'MISSING')}"
            elif refs:
                prov_sig = ",".join(f"{r}:{digests.get(r, 'MISSING')}" for r in refs)
            ref_by = prov_index.get(eid, "") if reverse else ""
            if type(ref_by) is not str:
                ref_by = ",".join(ref_by)
            h.update(f"{eid}|{edig}|{sup_out}|{sup_in}|{contra}|{prov_sig}|{ref_by}\n".encode("utf-8"))
        return {key: (members, h.hexdigest()) for key, (members, h) in buckets.items()}

    @staticmethod
    def _indexed_hashes(manifest, root, index_path):
        # A shard and its inventory cannot override an inconsistent index.
        # These are consistency checks, not authentication of a whole tree.
        if manifest is None:
            return {}
        expected = manifest["files"].get(index_path)
        if not expected or expected != manifest["shard_fingerprints"].get(index_path):
            return {}
        try:
            with open(os.path.join(root, index_path), "rb") as fh:
                data = fh.read()
            if hashlib.sha256(data).hexdigest() != expected:
                return {}
            items = json.loads(data)["shards"]
            hashes = {item["path"]: item["sha256"] for item in items}
            return hashes if len(items) == len(hashes) else {}
        except (OSError, TypeError, ValueError, KeyError):
            return {}

    def _can_reuse_prev_shard(self, prev_manifest, prev_root, rel_path, fingerprint):
        if prev_manifest is None or prev_root is None:
            return None
        if prev_manifest["shard_fingerprints"].get(rel_path) != fingerprint:
            return None
        expected_hash = prev_manifest["files"].get(rel_path)
        if not expected_hash:
            return None
        prev_file = os.path.join(prev_root, rel_path)
        if not os.path.isfile(prev_file):
            return None
        if _sha256_file(prev_file) != expected_hash:
            return None
        return expected_hash

    def _validate_dirty_files(self, dirty_files, all_declared_paths, snapshot):
        if "README.md" in dirty_files:
            if FRONTDOOR_MARKER not in dirty_files["README.md"]:
                raise BuildInvalidError("READ MODEL V2 INVALID: README 缺少 EMH_FRONTDOOR_V1")
            if "FTS" in dirty_files["README.md"]:
                raise BuildInvalidError("READ MODEL V2 INVALID: README 不得包含 FTS-first 引导")
        for req in ("README.md", "catalog/room-registry.json", "catalog/catalog.json",
                    "catalog/knowledge-map.jsonl", "catalog/lineage-index.md"):
            if req not in all_declared_paths:
                raise BuildInvalidError("READ MODEL V2 INVALID: 缺少 %s" % req)
        reg = json.loads(dirty_files["catalog/room-registry.json"])
        cat = json.loads(dirty_files["catalog/catalog.json"])
        for room in reg["rooms"]:
            if room["publish_status"] != "EMITTED":
                continue
            target = room["detail_pointer"]
            if not any(p.startswith(target) for p in all_declared_paths):
                raise BuildInvalidError("READ MODEL V2 INVALID: 指针不可解析 %s" % target)
            if room["summary_pointer"] and room["summary_pointer"] not in all_declared_paths:
                raise BuildInvalidError("READ MODEL V2 INVALID: 指针不可解析 %s" % room["summary_pointer"])
        for room in cat["rooms"]:
            if room.get("publish_status") == "READMODEL_PUBLISH_BLOCKED":
                continue
            if room["detail_pointer"] and not any(p.startswith(room["detail_pointer"]) for p in all_declared_paths):
                raise BuildInvalidError("READ MODEL V2 INVALID: catalog 指针不可解析 %s" % room["detail_pointer"])
            if room.get("summary_pointer") and room["summary_pointer"] not in all_declared_paths:
                raise BuildInvalidError("READ MODEL V2 INVALID: catalog 指针不可解析 %s" % room["summary_pointer"])
            for idx_ptr in (room.get("shard_indexes") or {}).values():
                if idx_ptr not in all_declared_paths:
                    raise BuildInvalidError("READ MODEL V2 INVALID: shard index 指针不可解析 %s" % idx_ptr)

        file_indices = []
        # Entries in this table never survive the build. Only the same
        # immutable output under the same rules can carry a completed scan.
        scanned = snapshot.pop("_scanned_outputs", {})
        with_extensions = snapshot.pop("_has_extensions", set())
        files_by_digest = {}
        for path, content in dirty_files.items():
            earlier = scanned.pop(path, None)
            cache = _document_scan_cache()
            if (earlier is not None and earlier[0] is content and cache is not None
                    and cache["rules"] == earlier[1]):
                high = earlier[2]
            else:
                high, _ = _scan_output_content(path, content)
            if high:
                raise BuildInvalidError(
                    "READ MODEL V2 INVALID: 输出文件 %s 命中高风险 pattern %s"
                    % (path, sorted(high)))
            idx = _build_digest_position_index(content)
            candidate = (path, content, {"_digest_index": idx,
                                         "has_extensions": '"extensions":' in content})
            file_indices.append(candidate)
            for digest in idx:
                prior = files_by_digest.get(digest)
                if prior is None:
                    files_by_digest[digest] = candidate
                elif type(prior) is tuple:
                    files_by_digest[digest] = [prior, candidate]
                else:
                    prior.append(candidate)
        for eid, digest in snapshot["_digests"].items():
            candidates = (files_by_digest.get(digest) if isinstance(digest, str) and len(digest) == 64
                          else file_indices)
            if not candidates:
                continue
            if type(candidates) is tuple:
                candidates = (candidates,)
            # A complete JCS dump of an object containing this key always
            # contains its literal spelling. Check *all* candidate files.
            if eid in with_extensions and not any(c[2]["has_extensions"] for c in candidates):
                continue
            entities = snapshot["entities"]
            dump = canonical_json(entities[eid]["entity"])
            if type(entities) is _BuildEntities:
                # Validation visits each ID once. Do not rebuild a detached
                # copy of every changed entity after the renderer released it.
                entities._detached.pop(eid, None)
            for path, content, starts in candidates:
                if _canonical_dump_present(content, dump, starts, entity_digest=digest):
                    raise BuildInvalidError(
                        "READ MODEL V2 INVALID: %s 包含完整 canonical_json dump（%s）" % (path, eid))

    def _commit_incremental(self, dirty_files, reused_files, prev_root, *, check=None):
        final = os.path.abspath(self.output_dir)
        parent = os.path.dirname(final)
        os.makedirs(parent, exist_ok=True)
        tmp = os.path.join(parent, os.path.basename(final) + ".tmp-" + str(os.getpid()))
        if os.path.exists(tmp):
            shutil.rmtree(tmp)
        os.makedirs(tmp)
        bytes_written = 0
        bytes_hardlinked = 0
        files_written = 0
        files_hardlinked = 0
        try:
            for rel_path in sorted(reused_files):
                src = os.path.join(prev_root, rel_path)
                dst = os.path.join(tmp, rel_path)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    os.link(src, dst)
                except OSError:
                    shutil.copy2(src, dst)
                # Verify the actual staged file before publishing the new manifest.
                if _sha256_file(dst) != reused_files[rel_path]:
                    raise BuildInvalidError(f"READ MODEL V2 INVALID: reused file changed: {rel_path}")
                bytes_hardlinked += os.path.getsize(dst)
                files_hardlinked += 1
            for rel_path in sorted(dirty_files):
                if rel_path == "manifest.json":
                    continue
                dst = os.path.join(tmp, rel_path)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                data = dirty_files[rel_path].encode("utf-8")
                with open(dst, "wb") as f:
                    f.write(data)
                bytes_written += len(data)
                files_written += 1
            mdata = dirty_files["manifest.json"].encode("utf-8")
            with open(os.path.join(tmp, "manifest.json"), "wb") as f:
                f.write(mdata)
            bytes_written += len(mdata)
            files_written += 1

            prev = os.path.join(parent, os.path.basename(final) + ".prev-" + str(os.getpid()))
            if os.path.exists(prev):
                shutil.rmtree(prev)
            if check:
                check()
            had_prev = os.path.exists(final)
            if had_prev:
                self._rename_directory(final, prev)
            try:
                self._rename_directory(tmp, final)
            except BaseException:
                if had_prev:
                    self._rename_directory(prev, final)
                raise
            if had_prev:
                shutil.rmtree(prev, ignore_errors=True)
        except BaseException:
            if os.path.exists(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
            raise
        for name in os.listdir(parent):
            if name.startswith(os.path.basename(final) + ".tmp-"):
                shutil.rmtree(os.path.join(parent, name), ignore_errors=True)
        return {
            "files_written": files_written,
            "files_hardlinked": files_hardlinked,
            "bytes_written": bytes_written,
            "bytes_hardlinked": bytes_hardlinked,
        }

    def _shard_text(self, room_id, etype, bucket_id, default_scope, records):
        """The bucket already has unique, sorted IDs. Each section filters that order."""
        sections = self._sections(etype, [])
        encoded = []
        previous = None
        records = iter(records)
        while batch := list(islice(records, _RENDER_BATCH)):
            for entry in batch:
                key = entry["entity_id"]
                if previous is not None and key <= previous:
                    raise BuildInvalidError("READ MODEL V2 INVALID: non-increasing entity ID")
                previous = key
            for name, ids in self._sections(etype, batch).items():
                sections.setdefault(name, []).extend(ids)
            encoded.append(canonical_json(batch)[1:-1])
            del batch

        fields = {
            "readmodel_schema_version": READMODEL_V2_SCHEMA_VERSION,
            "room_id": room_id,
            "entity_type": etype,
            "shard_id": f"{bucket_id:02d}",
            "shard_count": self.shard_count,
            "default_scope": default_scope,
            "explicit_scope_required": not default_scope,
            "sections": sections,
        }
        # Only the fixed ASCII field names are sorted here. Every caller
        # value and list fragment still passes through the same JCS encoder.
        parts = {key: canonical_json(value) for key, value in fields.items()}
        parts["entries"] = "[" + ",".join(encoded) + "]"
        return "{" + ",".join(canonical_json(k) + ":" + parts[k] for k in sorted(parts)) + "}\n"

    def _shard_entries(self, snapshot, etype, ids, as_of_date, rel_index, blocked, keyword_flagged):
        entities = snapshot["entities"]
        with_extensions = snapshot.get("_has_extensions")
        for i, eid in enumerate(ids, 1):
            entity = entities[eid]["entity"]
            if with_extensions is not None and "extensions" in entity:
                with_extensions.add(eid)
            entry, kw = self._entry(snapshot, etype, entity, as_of_date, rel_index)
            keyword_flagged.extend(kw)
            if entry["publish_status"] != "EMITTED":
                blocked.append({"entity_id": eid, "reason": entry["publish_reason"]})
            yield entry
            if type(entities) is _BuildEntities and i % _RENDER_BATCH == 0:
                entities._detached.clear()
        if type(entities) is _BuildEntities:
            entities._detached.clear()

    @_reuse_build_scans
    def _checked_shard(self, snapshot, path, room_id, etype, bucket_id, default_scope, entries):
        # Finish the independent scan of the serialized JSON while this
        # bucket's original strings are still in the bounded scan cache.
        text = self._shard_text(room_id, etype, bucket_id, default_scope, entries)
        rules = _document_scan_cache()["rules"]
        high, _ = _scan_output_content(path, text)
        if type(text) is str and rules == _document_scan_cache()["rules"]:
            snapshot["_scanned_outputs"][path] = (text, rules, frozenset(high))
        return text

    @_reuse_build_scans
    def build(self, commit=True):
        t_start = time.perf_counter()
        self._assert_publishable()
        snapshot, grouped, rel_index, check = self._build_inputs()
        if type(snapshot["entities"]) is _BuildEntities:
            snapshot["_has_extensions"] = set()
            snapshot["_scanned_outputs"] = {}
        as_of = self._resolve_as_of(snapshot)
        as_of_date = _parse_date(as_of) if as_of is not None else None
        # Eligibility temporal evaluation depends strictly on calendar date (YYYY-MM-DD),
        # never sub-day checkpoint timestamps, keeping unchanged shards reusable across commits.
        as_of_date_str = as_of_date.isoformat() if as_of_date is not None else ""
        prov_index = snapshot["_provenance_used_by"]

        initial_policy = snapshot["_render_policy"] = _render_policy()
        key = None
        if (commit and check is not None and self.output_dir and initial_policy == _BASE_RENDER_POLICY
                and type(self.shard_count) is int and self.shard_count > 0
                and all(type(r.get("default_detail_search")) is bool for r in snapshot["rooms"].values())):
            key = _publication_key(self._projection.db_path, self.output_dir, self.shard_count)
        prev_manifest = self._load_previous_manifest(key) if key is not None else None
        prev_root = os.path.abspath(self.output_dir) if prev_manifest is not None else None
        prev_date = _parse_date(prev_manifest.get("as_of")) if prev_manifest else None

        dirty_files = {}
        reused_files = {}
        shard_fingerprints = {}
        blocked = []
        keyword_flagged = []
        shards_total = 0
        shards_reused = 0
        shards_rebuilt = 0
        shards_parallel = 0

        rooms_by_id = {}
        for eid, room in sorted(snapshot["rooms"].items()):
            entry, kw = self._entry(snapshot, "ROOM", room, as_of_date, rel_index)
            rooms_by_id[eid] = entry
            keyword_flagged.extend(kw)
            if entry["publish_status"] != "EMITTED":
                blocked.append({"entity_id": eid, "reason": entry["publish_reason"]})

        catalog_rooms = []
        for room_id in sorted(snapshot["rooms"]):
            room = snapshot["entities"][room_id]["entity"]
            room_entry = rooms_by_id[room_id]
            slug = _room_slug(room_id)
            status = room.get("status")
            default_scope = status in DEFAULT_SCOPE_STATUSES and room.get("default_detail_search")
            room_grouped = grouped.get(room_id, {})
            counts = {}
            shard_indexes = {}

            for etype in ENTITY_TYPE_ORDER:
                ids = room_grouped.get(etype) or []
                if not ids:
                    continue
                counts[etype] = len(ids)
                tdir = ENTITY_TYPE_DIRNAME[etype]
                buckets = self._bucket_fingerprints(
                    snapshot, room_id, status, default_scope,
                    etype, ids, as_of_date_str, rel_index, prov_index)

                index_rel = f"rooms/{slug}/{tdir}/index.json"
                indexed = self._indexed_hashes(prev_manifest, prev_root, index_rel)
                plan = []
                for bucket_id in sorted(buckets):
                    shard_eids, fp = buckets[bucket_id]
                    rel_path = f"rooms/{slug}/{tdir}/shard-{bucket_id:02d}.json"
                    shards_total += 1
                    shard_fingerprints[rel_path] = fp
                    # PROVENANCE has no date-dependent eligibility. Reconstruct
                    # the prior date's input from CURRENT owners and edges.
                    # The published v0.2 fingerprint always uses today's date.
                    compare_fp = fp
                    if (etype == "PROVENANCE" and prev_date is not None
                            and as_of_date is not None and prev_date != as_of_date):
                        compare_fp = self._shard_fingerprint(
                            snapshot, room_id, status, default_scope, etype, shard_eids,
                            prev_date.isoformat(), rel_index, prov_index)
                    reused_hash = self._can_reuse_prev_shard(prev_manifest, prev_root, rel_path, compare_fp)
                    if reused_hash != indexed.get(rel_path):
                        reused_hash = None
                    plan.append((bucket_id, shard_eids, rel_path, reused_hash))
                rendered = (_render_buckets(snapshot, rel_index, room_id, etype, self.shard_count,
                                            default_scope, as_of_date_str, plan) if commit else {})
                shard_index_entries = []
                for bucket_id, shard_eids, rel_path, reused_hash in plan:
                    if reused_hash is not None:
                        reused_files[rel_path] = reused_hash
                        shards_reused += 1
                        shard_hash = reused_hash
                    else:
                        shards_rebuilt += 1
                        text = rendered.pop(rel_path, None)
                        if text is not None:
                            shards_parallel += 1
                            snapshot["_has_extensions"].update(shard_eids)
                            snapshot["_scanned_outputs"][rel_path] = (text, rb._DEFAULT_SCAN_RULES, frozenset())
                        else:
                            entries = self._shard_entries(snapshot, etype, shard_eids, as_of_date,
                                                          rel_index, blocked, keyword_flagged)
                            if "_scanned_outputs" in snapshot:
                                text = self._checked_shard(snapshot, rel_path, room_id, etype,
                                                           bucket_id, default_scope, entries)
                            else:
                                text = self._shard_text(room_id, etype, bucket_id, default_scope, entries)
                        dirty_files[rel_path] = text
                        shard_hash = _sha256_text(text)
                    shard_index_entries.append({
                        "shard_id": f"{bucket_id:02d}",
                        "path": rel_path,
                        "sha256": shard_hash,
                        "entity_count": len(shard_eids),
                    })

                index_doc = {
                    "readmodel_schema_version": READMODEL_V2_SCHEMA_VERSION,
                    "room_id": room_id,
                    "entity_type": etype,
                    "shard_count": self.shard_count,
                    "entity_count": len(ids),
                    "shards": shard_index_entries,
                }
                if etype == "DECISION":
                    index_doc["lineage"] = self._decision_lineage(
                        snapshot, rel_index, room_id, room_decisions=ids)
                index_text = canonical_json(index_doc) + "\n"
                index_fp = _sha256_text(index_text)
                shard_fingerprints[index_rel] = index_fp
                reused_idx = self._can_reuse_prev_shard(prev_manifest, prev_root, index_rel, index_fp)
                if reused_idx == index_fp:
                    reused_files[index_rel] = reused_idx
                else:
                    dirty_files[index_rel] = index_text
                shard_indexes[etype] = index_rel

            readme_rel = f"rooms/{slug}/README.md"
            pointer_lines = "\n".join(
                f"- [{etype}]({ENTITY_TYPE_DIRNAME[etype]}/index.json)"
                for etype in ENTITY_TYPE_ORDER if etype in counts
            )
            scope_lbl = "DEFAULT" if default_scope else "EXPLICIT_ONLY"
            notice = ("CLOSED Room：Detail 冻结、不进入默认 scope；读取本 Detail 属于显式 scope "
                      "请求，结论不得作为其他 Room 的当前事实。\n" if status == "CLOSED"
                      else "ARCHIVED Room：只可追溯，不参与任何当前检索。\n" if status == "ARCHIVED"
                      else "GLOBAL/ACTIVE Room：Detail 在默认 scope 内。\n")
            readme_text = (
                f"# EMH_ROOM_DETAIL_V2\n\n```text\nroom_id: {room_id}\nstatus: {status}\nscope: {scope_lbl}\n```\n\n"
                f"## Sharded Entity Indexes\n\n{pointer_lines}\n\n"
                f"## Room 边界\n\n"
                f"- default_detail_search={str(bool(room.get('default_detail_search'))).lower()}\n"
                f"- catalog_discoverable={str(bool(room.get('catalog_discoverable'))).lower()}\n"
                f"- summary_readable={str(bool(room.get('summary_readable'))).lower()}\n"
                f"- {notice}"
            )
            readme_fp = _sha256_text(readme_text)
            shard_fingerprints[readme_rel] = readme_fp
            reused_rm = self._can_reuse_prev_shard(prev_manifest, prev_root, readme_rel, readme_fp)
            if reused_rm == readme_fp:
                reused_files[readme_rel] = reused_rm
            else:
                dirty_files[readme_rel] = readme_text

            if room.get("status") == "CLOSED" and room.get("summary_readable"):
                sum_rel = f"catalog/closed-room-summaries/{slug}.md"
                sum_text = self._closed_room_summary(
                    snapshot, room_id, room, room_grouped, as_of_date, rel_index, blocked, keyword_flagged)
                dirty_files[sum_rel] = sum_text

            if room_entry["publish_status"] != "EMITTED":
                catalog_rooms.append({
                    "room_id": room_id,
                    "status": status,
                    "publish_status": "READMODEL_PUBLISH_BLOCKED",
                })
            else:
                search_scope = ("always" if status == "ALWAYS"
                                else "default" if default_scope else "catalog_only")
                catalog_rooms.append({
                    "room_id": room_id,
                    "title": room.get("title"),
                    "status": status,
                    "room_type": room.get("room_type"),
                    "search_scope": search_scope,
                    "detail_pointer": f"rooms/{slug}/",
                    "summary_pointer": (f"catalog/closed-room-summaries/{slug}.md"
                                        if status == "CLOSED" and room.get("summary_readable") else None),
                    "entity_counts": counts,
                    "shard_indexes": shard_indexes,
                })

        unresolved = grouped.get(UNRESOLVED_ROOM_BUCKET, {})
        if unresolved:
            dirty_files["catalog/unresolved-rooms.json"] = canonical_json({
                "readmodel_schema_version": READMODEL_V2_SCHEMA_VERSION,
                "room_id": UNRESOLVED_ROOM_BUCKET,
                "note": "derived bucket: room 归属不可解析的实体（fail-closed 不猜 scope）",
                "entities": unresolved,
            }) + "\n"

        reg_doc = self._registry(snapshot, rooms_by_id, {})
        reg_doc["readmodel_schema_version"] = READMODEL_V2_SCHEMA_VERSION
        dirty_files["catalog/room-registry.json"] = canonical_json(reg_doc) + "\n"
        dirty_files["catalog/catalog.json"] = canonical_json({
            "readmodel_schema_version": READMODEL_V2_SCHEMA_VERSION,
            "canonical_revision": snapshot["meta"]["source_canonical_revision"],
            "sharding": {"strategy": "SHA256_MOD_N", "shard_count": self.shard_count},
            "derived_fields": ["search_scope", "detail_pointer", "summary_pointer",
                               "entity_counts", "shard_indexes"],
            "rooms": catalog_rooms,
        }) + "\n"

        km_text = self._knowledge_map(snapshot, rel_index, grouped)
        km_fp = _sha256_text(km_text)
        shard_fingerprints["catalog/knowledge-map.jsonl"] = km_fp
        reused_km = self._can_reuse_prev_shard(prev_manifest, prev_root, "catalog/knowledge-map.jsonl", km_fp)
        if reused_km == km_fp:
            reused_files["catalog/knowledge-map.jsonl"] = reused_km
        else:
            dirty_files["catalog/knowledge-map.jsonl"] = km_text

        lin_text = self._lineage_index(snapshot, rel_index, grouped)
        lin_fp = _sha256_text(lin_text)
        shard_fingerprints["catalog/lineage-index.md"] = lin_fp
        reused_lin = self._can_reuse_prev_shard(prev_manifest, prev_root, "catalog/lineage-index.md", lin_fp)
        if reused_lin == lin_fp:
            reused_files["catalog/lineage-index.md"] = reused_lin
        else:
            dirty_files["catalog/lineage-index.md"] = lin_text

        dirty_files["README.md"] = self._frontdoor_readme(snapshot)

        all_declared_paths = set(dirty_files) | set(reused_files)
        self._validate_dirty_files(dirty_files, all_declared_paths, snapshot)

        file_hashes = dict(reused_files)
        for path, text in dirty_files.items():
            file_hashes[path] = _sha256_text(text)
        output_digest = jcs_sha256_hex({"files": file_hashes})
        generated_at = _now_iso()
        meta = snapshot["meta"]
        checkpoint = self._bound_checkpoint(snapshot)

        manifest = {
            "readmodel_schema_version": READMODEL_V2_SCHEMA_VERSION,
            "builder_version": BUILDER_V2_VERSION,
            "shard_count": self.shard_count,
            "canonical_revision": meta["source_canonical_revision"],
            "source_checkpoint_digest": meta["source_checkpoint_digest"],
            "source_state_digest": meta["state_digest"],
            "checkpoint_id": checkpoint["checkpoint_id"] if checkpoint else None,
            "checkpoint_created_at": checkpoint["created_at"] if checkpoint else None,
            "as_of": as_of,
            "generated_at": generated_at,
            "file_count": len(file_hashes),
            "files": file_hashes,
            "shard_fingerprints": shard_fingerprints,
            "output_digest": output_digest,
            "build_status": BUILD_STATUS_READY,
            "artifact_role": "GENERATED_READMODEL_CANDIDATE",
            "fts_dependency": "NONE",
            "atomicity": "STAGED_SWAP_NOT_POWER_LOSS_ATOMIC_ON_WINDOWS",
            "default_detail_scope": "GLOBAL/ALWAYS + ACTIVE(default_detail_search=true)",
            "closed_room_policy": "catalog/summary discoverable; detail requires explicit scope",
            "sanitization": {
                "policy": "READMODEL_FIELD_POLICY v1 + HIGH_RISK_SECRET_PATTERNS + sensitivity REDACT",
                "blocked_entities": blocked,
                "flagged_keyword_only": sorted(set(keyword_flagged)),
                "note": "关键词过滤不是绝对安全；高风险 pattern 与敏感等级才是 BLOCK 依据",
            },
        }
        dirty_files["manifest.json"] = canonical_json(manifest) + "\n"
        t_build_done = time.perf_counter()

        def check_generation():
            if initial_policy != _render_policy():
                raise BuildNotPublishableError("BUILD_NOT_PUBLISHABLE: rendering policy changed")
            if check:
                check()

        check_generation()
        if not commit:
            return {"files": dirty_files, "manifest": manifest, "output_dir": None,
                    "build_status": BUILD_STATUS_BUILDING}
        if self.output_dir is None:
            raise ReadModelBuilderError("commit=True 需要 output_dir")
        witness = None
        if key is not None and not blocked and not keyword_flagged:
            raw = dirty_files["manifest.json"].encode("utf-8")
            witness = len(raw), hashlib.sha256(raw).digest()
        pub_stats = self._commit_incremental(dirty_files, reused_files, prev_root, check=check_generation)
        if witness is not None:
            _remember_publication(key, witness)
        t_pub_done = time.perf_counter()

        self.publish_ms = int(round((t_pub_done - t_build_done) * 1000.0))
        self.files_written = pub_stats["files_written"]
        self.bytes_written = pub_stats["bytes_written"]
        self.stats = {
            "build_ms": int(round((t_build_done - t_start) * 1000.0)),
            "publish_ms": self.publish_ms,
            "total_ms": int(round((t_pub_done - t_start) * 1000.0)),
            "shards_total": shards_total,
            "shards_reused": shards_reused,
            "shards_rebuilt": shards_rebuilt,
            "shards_parallel": shards_parallel,
            **pub_stats,
        }
        return {
            "output_dir": os.path.abspath(self.output_dir),
            "build_status": BUILD_STATUS_READY,
            "canonical_revision": manifest["canonical_revision"],
            "source_checkpoint_digest": manifest["source_checkpoint_digest"],
            "source_state_digest": manifest["source_state_digest"],
            "readmodel_schema_version": READMODEL_V2_SCHEMA_VERSION,
            "builder_version": BUILDER_V2_VERSION,
            "file_count": manifest["file_count"],
            "output_digest": manifest["output_digest"],
            "files": manifest["files"],
            "as_of": as_of,
            "generated_at": generated_at,
            "fts_dependency": "NONE",
            "artifact_role": "GENERATED_READMODEL_CANDIDATE",
            "atomicity": manifest["atomicity"],
            "blocked_entities": blocked,
            "stats": dict(self.stats),
        }
