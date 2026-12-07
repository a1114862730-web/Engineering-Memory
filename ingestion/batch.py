"""Formal batch material acquisition without queue/daemon/state machine."""
import json
import os
import stat
from pathlib import Path

from runtime.jcs import jcs_sha256_hex

from .adapters.contract import AdapterError
from .adapters.git_file import GitFileAdapter
from .adapters.local_file import LocalFileAdapter

MAX_BATCH_ITEMS = 256
MATERIAL_SUFFIXES = frozenset({".md", ".txt", ".json"})


class MaterialBatchError(ValueError):
    """Manifest/directory contract failure before per-item acquisition."""


def _absolute_from(base_dir, value):
    path = Path(value)
    return str((base_dir / path).resolve() if not path.is_absolute()
               else path.resolve())


def load_manifest(path):
    """Load explicit JSON manifest; resolve local operation paths from its dir."""
    manifest_path = Path(path).resolve()
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MaterialBatchError("INVALID_MATERIAL_MANIFEST") from exc
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise MaterialBatchError("MATERIAL_MANIFEST_ITEMS_REQUIRED")
    if len(items) > MAX_BATCH_ITEMS:
        raise MaterialBatchError("MATERIAL_BATCH_LIMIT_EXCEEDED")
    resolved = []
    for item in items:
        if not isinstance(item, dict):
            raise MaterialBatchError("MATERIAL_ITEM_MUST_BE_OBJECT")
        copy = dict(item)
        for key in ("path", "repo_root"):
            if key in copy:
                copy[key] = _absolute_from(manifest_path.parent, copy[key])
        resolved.append(copy)
    return resolved


def bounded_directory(path, *, recursive=False, source_type="DOCUMENT",
                      max_items=MAX_BATCH_ITEMS):
    """Discover files without following symlinks, junctions, or reparse points."""
    requested_root = Path(path)
    if _is_reparse_entry(requested_root):
        raise MaterialBatchError("MATERIAL_DIRECTORY_REPARSE_FORBIDDEN")
    root = requested_root.resolve()
    if not root.is_dir():
        raise MaterialBatchError("MATERIAL_DIRECTORY_NOT_FOUND")
    files = _walk_bounded_files(root, recursive=recursive)
    if len(files) > max_items:
        raise MaterialBatchError("MATERIAL_BATCH_LIMIT_EXCEEDED")
    return [{"kind": "file", "path": str(item),
             "source_type": source_type} for item in files]


def _is_reparse_entry(path):
    """True for POSIX symlinks and Windows reparse points, including junctions."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, OSError):
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def _walk_bounded_files(root, *, recursive):
    """Walk only ordinary directory entries; never resolve a discovered entry."""
    files = []

    def visit(directory):
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError as exc:
            raise MaterialBatchError("MATERIAL_DIRECTORY_READ_FAILED") from exc
        for entry in entries:
            entry_path = Path(entry.path)
            if _is_reparse_entry(entry_path):
                continue
            try:
                if (entry.is_file(follow_symlinks=False)
                        and entry_path.suffix.lower() in MATERIAL_SUFFIXES):
                    files.append(entry_path)
                elif recursive and entry.is_dir(follow_symlinks=False):
                    visit(entry_path)
            except OSError as exc:
                raise MaterialBatchError("MATERIAL_DIRECTORY_READ_FAILED") from exc

    visit(root)
    return sorted(files, key=lambda item: item.relative_to(root).as_posix())


class MaterialBatchDriver:
    """Acquire independent materials and return per-item safe results."""

    def acquire(self, items, *, requested_room_id):
        if not isinstance(items, list):
            raise MaterialBatchError("MATERIAL_ITEMS_MUST_BE_LIST")
        if not items:
            raise MaterialBatchError("MATERIAL_ITEMS_EMPTY")
        if len(items) > MAX_BATCH_ITEMS:
            raise MaterialBatchError("MATERIAL_BATCH_LIMIT_EXCEEDED")
        accepted = []
        results = []
        seen_hashes = {}
        for index, spec in enumerate(items):
            try:
                result = self._acquire_one(spec, requested_room_id)
                prior = seen_hashes.get(result.source_content_hash)
                if prior is None:
                    seen_hashes[result.source_content_hash] = index
                accepted.append(result)
                item_report = {
                    "index": index, "status": "ACQUIRED",
                    "adapter_id": result.adapter_id,
                    "source_type": result.source_type,
                    "source_ref": result.source_ref,
                    "source_revision": result.source_revision,
                    "source_content_hash": result.source_content_hash,
                    "source_size": len(result.exact_source_bytes),
                }
                if prior is not None:
                    item_report["content_duplicate_of"] = prior
                results.append(item_report)
            except AdapterError as exc:
                results.append({"index": index, "status": "FAILED",
                                "reason_code": exc.code})
            except (KeyError, TypeError, ValueError):
                results.append({"index": index, "status": "FAILED",
                                "reason_code": "INVALID_MATERIAL_ITEM"})
        return {
            "batch_contract_version": "EMH_MATERIAL_BATCH_V1",
            "batch_digest": jcs_sha256_hex(self._digest_input(results)),
            "items": results,
            "accepted_count": len(accepted),
            "failed_count": sum(item["status"] == "FAILED"
                                for item in results),
            "duplicate_count": sum("content_duplicate_of" in item
                                   for item in results),
            "_accepted": accepted,
        }

    @staticmethod
    def public_report(report):
        return {key: value for key, value in report.items()
                if key != "_accepted"}

    @staticmethod
    def _digest_input(items):
        return [{
            "index": item["index"], "status": item["status"],
            "source_type": item.get("source_type"),
            "source_ref": item.get("source_ref"),
            "source_revision": item.get("source_revision"),
            "source_content_hash": item.get("source_content_hash"),
            "reason_code": item.get("reason_code"),
            "content_duplicate_of": item.get("content_duplicate_of"),
        } for item in items]

    @classmethod
    def refresh_digest(cls, report):
        """Rebind digest after safety status changes and secret-field scrubbing."""
        report["batch_digest"] = jcs_sha256_hex(
            cls._digest_input(report["items"]))

    @staticmethod
    def _acquire_one(spec, requested_room_id):
        if not isinstance(spec, dict):
            raise ValueError("material spec must be object")
        kind = spec.get("kind") or "file"
        sensitivity_hint = spec.get("sensitivity_hint")
        if kind == "file":
            return LocalFileAdapter().read_source(
                spec["path"],
                source_type=spec.get("source_type") or "DOCUMENT",
                requested_room_id=requested_room_id,
                source_ref=spec.get("source_ref"),
                source_revision=spec.get("source_revision"),
                source_filename=spec.get("source_filename"),
                sensitivity_hint=sensitivity_hint)
        if kind == "handoff":
            adapter = LocalFileAdapter()
            if "text" in spec:
                return adapter.read_inline(
                    spec["text"], source_ref=spec["source_ref"],
                    source_type="CHAT_RECORD",
                    requested_room_id=requested_room_id,
                    source_revision=spec.get("source_revision"),
                    source_filename=spec.get("source_filename", "handoff.txt"),
                    sensitivity_hint=sensitivity_hint)
            return adapter.read_source(
                spec["path"], source_type="CHAT_RECORD",
                requested_room_id=requested_room_id,
                source_ref=spec.get("source_ref"),
                source_revision=spec.get("source_revision"),
                source_filename=spec.get("source_filename"),
                sensitivity_hint=sensitivity_hint)
        if kind == "git_file":
            return GitFileAdapter().read_source(
                spec["repo_root"], spec["commit"], spec["path"],
                requested_room_id=requested_room_id,
                sensitivity_hint=sensitivity_hint,
                source_filename=spec.get("source_filename"))
        if kind == "git_commit":
            return GitFileAdapter().read_commit(
                spec["repo_root"], spec["commit"],
                requested_room_id=requested_room_id,
                include_patch=spec.get("include_patch", True),
                expected_repository_identity=spec.get(
                    "expected_repository_identity"),
                sensitivity_hint=sensitivity_hint)
        if kind == "git_history":
            return GitFileAdapter().read_history(
                spec["repo_root"], end_revision=spec["end"],
                start_revision=spec.get("start"),
                max_commits=spec.get("max_commits", 50),
                include_patches=spec.get("include_patches", False),
                requested_room_id=requested_room_id,
                expected_repository_identity=spec.get(
                    "expected_repository_identity"),
                sensitivity_hint=sensitivity_hint)
        raise ValueError("unsupported material kind")
