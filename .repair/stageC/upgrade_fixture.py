"""One-shot: upgrade the rollout test backup fixture into a REAL backup.

Replaces tests/console/test_fastpath_rollout.py::write_backup_manifest so the
fixture produces a genuinely complete, physically separated backup (journal
segment + both head pointers + checkpoint records) copied OUT of the live
canonical root. Without this, enabling the restore-verifying backup gate turns
four pre-existing cases red, because the old fixture was never a backup in the
restore sense.

Deterministic: reads the file, replaces the exact function body by line span,
writes it back, and prints a diff summary.
"""
import re
from pathlib import Path

path = Path("tests/console/test_fastpath_rollout.py")
src = path.read_text(encoding="utf-8")

start = src.index("def write_backup_manifest(root, backup, baseline):")
end = src.index("def run_operation(root, backup, operation, baseline):")
old = src[start:end]

new = '''def write_backup_manifest(root, backup, baseline):
    """Write a REAL, complete, physically separated backup manifest.

    IR-RT-04-A: the previous version listed a single asset holding only the
    journal bytes, with no head pointers and no backup directory. That can never
    be restored, so it cannot satisfy a restore-verifying gate. A genuinely
    recoverable backup must carry the minimal state: the journal segment, both
    head pointers, and the checkpoint records - copied OUT of the live canonical
    root.

    The manifest describes the **real** backup state by default, which is what a
    real producer would do. A caller that wants to exercise the operation's
    BASELINE_DRIFT gate marks its expectation explicitly with
    `_drifted_expectation=True`; without that marker a deliberate drift would be
    caught by the backup gate first, which is a different gate than such a test
    intends to exercise.
    """
    canonical = (root / "canonical").resolve()
    backup_dir = backup.with_name(backup.stem + "-assets")
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    backup_dir.mkdir(parents=True)

    def copy_in(rel):
        source = canonical / rel
        if not source.is_file():
            return None
        target = backup_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = source.read_bytes()
        target.write_bytes(raw)
        return {"path": str(target.resolve()),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw)}

    assets = []
    for rel in ("events.jsonl", "journal_head.json", "checkpoint_head.json"):
        asset = copy_in(rel)
        if asset is not None:
            assets.append(asset)
    for ckpt in sorted((canonical / "checkpoints").glob("*.json")):
        asset = copy_in("checkpoints/" + ckpt.name)
        if asset is not None:
            assets.append(asset)

    real_sequence = None
    real_revision = None
    head_path = backup_dir / "journal_head.json"
    ckpt_head_path = backup_dir / "checkpoint_head.json"
    if head_path.is_file():
        real_sequence = json.loads(head_path.read_text(encoding="utf-8")).get(
            "last_event_sequence")
    if ckpt_head_path.is_file():
        ckpt_head = json.loads(ckpt_head_path.read_text(encoding="utf-8"))
        record = backup_dir / "checkpoints" / (str(ckpt_head.get("checkpoint_id")) + ".json")
        if record.is_file():
            real_revision = "journal:" + json.loads(
                record.read_text(encoding="utf-8"))["checkpoint_digest"]

    if baseline.get("_drifted_expectation"):
        declared_sequence = baseline["sequence"]
        declared_revision = baseline["revision"]
    else:
        declared_sequence = real_sequence if real_sequence is not None else baseline["sequence"]
        declared_revision = real_revision if real_revision is not None else baseline["revision"]

    body = {
        "manifest_version": "EMH_STATE_COMMITMENT_BACKUP_MANIFEST_V1",
        "canonical_root": str(canonical),
        "sequence": declared_sequence,
        "canonical_revision": declared_revision,
        "assets": assets,
    }
    backup.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")


'''

src = src[:start] + new + src[end:]

# mark the drift test's expectation explicitly
src = src.replace(
    "    drifted_expectation = dict(baseline)\n"
    "    drifted_expectation[\"sequence\"] = baseline[\"sequence\"] + 1\n",
    "    drifted_expectation = dict(baseline)\n"
    "    drifted_expectation[\"sequence\"] = baseline[\"sequence\"] + 1\n"
    "    # declare a baseline the backup is NOT, so the operation's own\n"
    "    # BASELINE_DRIFT gate fires rather than the backup gate\n"
    "    drifted_expectation[\"_drifted_expectation\"] = True\n",
    1)

path.write_text(src, encoding="utf-8")

print("replaced function body bytes:", len(old), "->", len(new))
print("drift marker applied:", "_drifted_expectation" in src)
print("shutil imported:", bool(re.search(r"^import shutil$", src, re.M)))
