"""Content-Addressed Incremental Sharded Read Model Builder v0.2 (EMH_READMODEL_V2).

Design contract (Git-grade content-addressed tree):
  1. Deterministic hash-bucket sharding (`sha256(entity_id)[0] % 64`):
     adding or updating 1 entity modifies AT MOST 1 shard per entity type,
     leaving unchanged shards bit-for-bit identical across commits.
  2. O(1) incremental build + validation + zero-copy NTFS hardlink (`os.link`)
     for unchanged shards. Reused shards are verified on disk by SHA-256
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

from .jcs import canonical_json, jcs_sha256_hex
from .readmodel_builder import (
    BUILD_STATUS_BUILDING,
    BUILD_STATUS_READY,
    BuildInvalidError,
    DEFAULT_SCOPE_STATUSES,
    ENTITY_TYPE_ORDER,
    FRONTDOOR_MARKER,
    ReadModelBuilder,
    ReadModelBuilderError,
    UNRESOLVED_ROOM_BUCKET,
    _build_digest_position_index,
    _canonical_dump_present,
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

ENTITY_TYPE_DIRNAME = {
    "MEMORY": "memories",
    "DECISION": "decisions",
    "INCIDENT": "incidents",
    "RELATION": "relations",
    "PROMOTION": "promotions",
    "PROVENANCE": "provenance",
}


def shard_bucket_for_entity(entity_id: str, shard_count: int = SHARD_COUNT) -> int:
    """Deterministic content-addressed bucket independent of insert order."""
    return hashlib.sha256(entity_id.encode("utf-8")).digest()[0] % shard_count


def _sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(64 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class ReadModelBuilderV2(ReadModelBuilder):
    """Content-addressed sharded incremental ReadModel builder (schema v0.2)."""

    def __init__(self, projection, output_dir=None, *, shard_count: int = SHARD_COUNT):
        super().__init__(projection, output_dir=output_dir)
        self.shard_count = shard_count
        self.stats = {}
        self.publish_ms = 0
        self.files_written = 0
        self.bytes_written = 0

    def _load_previous_manifest(self):
        if not self.output_dir:
            return None
        mpath = os.path.join(os.path.abspath(self.output_dir), "manifest.json")
        if not os.path.isfile(mpath):
            return None
        try:
            with open(mpath, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return None
        if (not isinstance(data, dict)
                or data.get("readmodel_schema_version") != READMODEL_V2_SCHEMA_VERSION
                or data.get("builder_version") != BUILDER_V2_VERSION
                or data.get("shard_count") != self.shard_count
                or not isinstance(data.get("files"), dict)
                or not isinstance(data.get("shard_fingerprints"), dict)):
            return None
        return data

    def _shard_fingerprint(self, snapshot, room_id, room_status, default_scope,
                           etype, shard_eids, as_of_date_str, rel_index, prov_index):
        """Deterministic cryptographic input fingerprint for one shard."""
        h = hashlib.sha256()
        h.update(
            f"{READMODEL_V2_SCHEMA_VERSION}|{BUILDER_V2_VERSION}|{room_id}|{room_status}|"
            f"{int(bool(default_scope))}|{etype}|{as_of_date_str}\n".encode("utf-8")
        )
        entities = snapshot["entities"]
        for eid in shard_eids:
            rec = entities[eid]
            ent = rec["entity"]
            edig = ent.get("entity_digest") or ""
            sup_out = ",".join(sorted(r["to_entity_id"] for r in rel_index["supersedes_out"].get(eid, ())))
            sup_in = ",".join(sorted(r["from_entity_id"] for r in rel_index["supersedes_in"].get(eid, ())))
            contra = ",".join(sorted(
                r["to_entity_id"] if r["from_entity_id"] == eid else r["from_entity_id"]
                for r in rel_index["contradicts"].get(eid, ())
            ))
            refs = sorted(set(list(ent.get("provenance_refs") or ()) + list(ent.get("evidence_refs") or ())))
            prov_sig = ",".join(
                f"{r}:{(entities[r]['entity'].get('entity_digest') if r in entities else 'MISSING')}"
                for r in refs
            )
            ref_by = ",".join(prov_index.get(eid, ())) if etype == "PROVENANCE" and prov_index else ""
            h.update(f"{eid}|{edig}|{sup_out}|{sup_in}|{contra}|{prov_sig}|{ref_by}\n".encode("utf-8"))
        return h.hexdigest()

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
        for path, content in dirty_files.items():
            high, _ = _scan_output_content(path, content)
            if high:
                raise BuildInvalidError(
                    "READ MODEL V2 INVALID: 输出文件 %s 命中高风险 pattern %s"
                    % (path, sorted(high)))
            idx = _build_digest_position_index(content)
            file_indices.append((path, content, {"_digest_index": idx}, idx))
        for eid, rec in sorted(snapshot["entities"].items()):
            entity = rec["entity"]
            digest = entity.get("entity_digest")
            has_digest = isinstance(digest, str) and len(digest) == 64
            dump = None
            for path, content, starts, idx in file_indices:
                if has_digest and digest not in idx:
                    continue
                if dump is None:
                    dump = canonical_json(entity)
                if _canonical_dump_present(content, dump, starts, entity_digest=digest):
                    raise BuildInvalidError(
                        "READ MODEL V2 INVALID: %s 包含完整 canonical_json dump（%s）" % (path, eid))

    def _commit_incremental(self, dirty_files, reused_files, prev_root):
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

    @_reuse_build_scans
    def build(self, commit=True):
        t_start = time.perf_counter()
        self._assert_publishable()
        snapshot = self._load_snapshot()
        self._snapshot_cache = snapshot["entities"]
        as_of = self._resolve_as_of(snapshot)
        as_of_date = _parse_date(as_of) if as_of is not None else None
        # Eligibility temporal evaluation depends strictly on calendar date (YYYY-MM-DD),
        # never sub-day checkpoint timestamps, keeping unchanged shards reusable across commits.
        as_of_date_str = as_of_date.isoformat() if as_of_date is not None else ""
        rel_index = self._build_relation_index(snapshot)
        prov_index = self._build_provenance_used_by_index(snapshot)
        snapshot["_provenance_used_by"] = prov_index

        prev_manifest = self._load_previous_manifest() if commit else None
        prev_root = os.path.abspath(self.output_dir) if prev_manifest is not None else None

        dirty_files = {}
        reused_files = {}
        shard_fingerprints = {}
        blocked = []
        keyword_flagged = []
        shards_total = 0
        shards_reused = 0
        shards_rebuilt = 0

        rooms_by_id = {}
        for eid, room in sorted(snapshot["rooms"].items()):
            entry, kw = self._entry(snapshot, "ROOM", room, as_of_date, rel_index)
            rooms_by_id[eid] = entry
            keyword_flagged.extend(kw)
            if entry["publish_status"] != "EMITTED":
                blocked.append({"entity_id": eid, "reason": entry["publish_reason"]})

        grouped = {}
        for eid in sorted(snapshot["entities"]):
            rec = snapshot["entities"][eid]
            etype = rec["entity_type"]
            if etype == "ROOM":
                continue
            entity = rec["entity"]
            if etype == "RELATION":
                room_ids = self._rooms_of_relation(snapshot, entity)
                if room_ids is None:
                    room_ids = [UNRESOLVED_ROOM_BUCKET]
            else:
                room_id = self._room_of(snapshot, etype, entity)
                room_ids = [room_id] if room_id is not None else [UNRESOLVED_ROOM_BUCKET]
            for room_id in room_ids:
                grouped.setdefault(room_id, {}).setdefault(etype, []).append(eid)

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
                buckets = {}
                for eid in ids:
                    b = shard_bucket_for_entity(eid, self.shard_count)
                    buckets.setdefault(b, []).append(eid)

                shard_index_entries = []
                for bucket_id in sorted(buckets):
                    shard_eids = sorted(buckets[bucket_id])
                    rel_path = f"rooms/{slug}/{tdir}/shard-{bucket_id:02d}.json"
                    shards_total += 1
                    fp = self._shard_fingerprint(
                        snapshot, room_id, status, default_scope,
                        etype, shard_eids, as_of_date_str, rel_index, prov_index)
                    shard_fingerprints[rel_path] = fp
                    reused_hash = self._can_reuse_prev_shard(prev_manifest, prev_root, rel_path, fp)
                    if reused_hash is not None:
                        reused_files[rel_path] = reused_hash
                        shards_reused += 1
                        shard_hash = reused_hash
                    else:
                        shards_rebuilt += 1
                        entries = []
                        for eid in shard_eids:
                            rec = snapshot["entities"][eid]
                            ent_entry, kw = self._entry(snapshot, etype, rec["entity"], as_of_date, rel_index)
                            keyword_flagged.extend(kw)
                            if ent_entry["publish_status"] != "EMITTED":
                                blocked.append({"entity_id": eid, "reason": ent_entry["publish_reason"]})
                            entries.append(ent_entry)
                        entries.sort(key=lambda e: e["entity_id"])
                        doc = {
                            "readmodel_schema_version": READMODEL_V2_SCHEMA_VERSION,
                            "room_id": room_id,
                            "entity_type": etype,
                            "shard_id": f"{bucket_id:02d}",
                            "shard_count": self.shard_count,
                            "default_scope": default_scope,
                            "explicit_scope_required": not default_scope,
                            "sections": self._sections(etype, entries),
                            "entries": entries,
                        }
                        text = canonical_json(doc) + "\n"
                        dirty_files[rel_path] = text
                        shard_hash = _sha256_text(text)
                    shard_index_entries.append({
                        "shard_id": f"{bucket_id:02d}",
                        "path": rel_path,
                        "sha256": shard_hash,
                        "entity_count": len(shard_eids),
                    })

                index_rel = f"rooms/{slug}/{tdir}/index.json"
                index_doc = {
                    "readmodel_schema_version": READMODEL_V2_SCHEMA_VERSION,
                    "room_id": room_id,
                    "entity_type": etype,
                    "shard_count": self.shard_count,
                    "entity_count": len(ids),
                    "shards": shard_index_entries,
                }
                if etype == "DECISION":
                    index_doc["lineage"] = self._decision_lineage(snapshot, rel_index, room_id)
                index_text = canonical_json(index_doc) + "\n"
                index_fp = _sha256_text(index_text)
                shard_fingerprints[index_rel] = index_fp
                reused_idx = self._can_reuse_prev_shard(prev_manifest, prev_root, index_rel, index_fp)
                if reused_idx is not None:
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
            if reused_rm is not None:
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
        if reused_km is not None:
            reused_files["catalog/knowledge-map.jsonl"] = reused_km
        else:
            dirty_files["catalog/knowledge-map.jsonl"] = km_text

        lin_text = self._lineage_index(snapshot, rel_index, grouped)
        lin_fp = _sha256_text(lin_text)
        shard_fingerprints["catalog/lineage-index.md"] = lin_fp
        reused_lin = self._can_reuse_prev_shard(prev_manifest, prev_root, "catalog/lineage-index.md", lin_fp)
        if reused_lin is not None:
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

        if not commit:
            return {"files": dirty_files, "manifest": manifest, "output_dir": None,
                    "build_status": BUILD_STATUS_BUILDING}
        if self.output_dir is None:
            raise ReadModelBuilderError("commit=True 需要 output_dir")
        pub_stats = self._commit_incremental(dirty_files, reused_files, prev_root)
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
