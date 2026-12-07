"""Pointer-only Handoff Snapshot operation layer.

Snapshots contain references, never engineering facts, and are not consumed by
Recall or Current Projection.
"""
import json
import os
import tempfile
from pathlib import Path

from runtime.jcs import canonical_json
from runtime.writer_lock import WriterLock


HANDOFF_SNAPSHOT_VERSION = "EMH_HANDOFF_SNAPSHOT_V1"


class HandoffSnapshotStore:
    def __init__(self, run_dir=None, *, store_root=None, lock_root=None):
        self.root = (Path(store_root) if store_root is not None else
                     Path(run_dir) / "handoff-snapshots")
        self._lock = WriterLock(str(
            Path(lock_root) if lock_root is not None else self.root))

    def save(self, *, receipt, receipt_digest, candidate_id,
             canonical_revision, canonical_effect):
        receipt_id = receipt["receipt_id"]
        snapshot = {
            "handoff_snapshot_version": HANDOFF_SNAPSHOT_VERSION,
            "snapshot_id": "HOF-" + receipt_digest[:32].upper(),
            "project_id": receipt["project_id"],
            "receipt_ref": "receipt:%s" % receipt_id,
            "current_goal_ref": (None if receipt.get("goal_id") is None else
                                 "receipt:%s#/goal_id" % receipt_id),
            "current_state_ref": "candidate:%s" % candidate_id,
            "current_revision_ref": canonical_revision,
            "immediate_next_action_ref": (
                "receipt:%s#/next_actions/0" % receipt_id
                if receipt.get("next_actions") else None),
            "current_fact_refs": [
                "receipt:%s#/%s/%d" % (receipt_id, section, index)
                for section in ("facts", "decisions", "friction", "verification",
                                "unresolved", "constraints")
                for index, _item in enumerate(receipt.get(section) or [])
            ],
            "candidate_ref": "candidate:%s" % candidate_id,
            "canonical_effect": canonical_effect,
            "authority": "NAVIGATION_ONLY",
            "canonical_source": False,
            "current_projection_source": False,
        }
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / (snapshot["snapshot_id"] + ".json")
        self._lock.acquire(writer_id="handoff-snapshot-%d" % os.getpid())
        try:
            if path.exists():
                existing = json.loads(path.read_text(encoding="utf-8"))
                identity_keys = (
                    "handoff_snapshot_version", "snapshot_id", "project_id",
                    "receipt_ref", "candidate_ref",
                )
                if any(existing.get(key) != snapshot.get(key)
                       for key in identity_keys):
                    raise ValueError("HANDOFF_SNAPSHOT_ID_CONFLICT")
                return existing
            fd, temp_path = tempfile.mkstemp(dir=str(self.root), prefix=".handoff-",
                                             suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                    handle.write(canonical_json(snapshot) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_path, path)
            except BaseException:
                if os.path.exists(temp_path):
                    os.unlink(temp_path)
                raise
        finally:
            self._lock.release()
        return snapshot

    def get(self, snapshot_id):
        path = self.root / (str(snapshot_id) + ".json")
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def all(self):
        if not self.root.is_dir():
            return []
        rows = []
        for path in sorted(self.root.glob("HOF-*.json")):
            try:
                rows.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        return rows

    def recent_for_project(self, project_id, limit=50):
        """Return up to the last ``limit`` snapshots for ``project_id`` in sorted order."""
        limit = max(1, int(limit))
        if not self.root.is_dir():
            return []
        try:
            names = sorted(
                entry.name for entry in os.scandir(self.root)
                if entry.name.startswith("HOF-") and entry.name.endswith(".json")
                and entry.is_file()
            )
        except OSError:
            return []
        matched = []
        for name in reversed(names):
            try:
                row = json.loads((self.root / name).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(row, dict) and row.get("project_id") == project_id:
                matched.append(row)
                if len(matched) >= limit:
                    break
        matched.reverse()
        return matched
