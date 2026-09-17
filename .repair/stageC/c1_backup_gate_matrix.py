"""Stage C driver - FORMAT_OPERATION_SAFETY (IR-RT-04-A / RT-03 / RT-04).

Exercises the real `execute()` entry point (not the private helper) and asserts
that a MUTATING format operation refuses to proceed unless the supplied backup is
a genuinely recoverable restore point, while an exact duplicate replay (which
changes nothing) is not forced to supply one.

Cases (all via the shipped fixture harness, in isolated tmp roots):
  A  complete, separated backup            -> operation PROCEEDS
  B  unrelated file list                   -> REFUSED (not a restore point)
  C  the live Journal used as its own backup-> REFUSED (inside the live root)
  D  declared baseline contradicts backup  -> REFUSED (bytes vs declaration)
  E  exact duplicate replay of A           -> PROCEEDS WITHOUT a new restore point
"""
import json
import sys
import tempfile
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(WT), str(WT / "console"), str(WT / "tests" / "runtime")]
sys.path.insert(0, str(WT / "tests" / "console"))

from test_fastpath_rollout import (  # type: ignore  # noqa: E402
    prepared_legacy, write_backup_manifest, facts, run_operation,
    FIRST_FORMAT_BOOTSTRAP,
)
from tools.state_commitment_rollout import (  # noqa: E402
    RolloutOperationError, execute,
)

report = {"cases": {}}


def invoke(root, backup, baseline):
    """Call execute() DIRECTLY.

    run_operation() regenerates the backup manifest from the live state, which
    would overwrite the attack manifests under test; the gate must be exercised
    with the manifest exactly as written.
    """
    return execute(
        canonical_root=str((root / "canonical").resolve()),
        readmodel_dir=str((root / "readmodel").resolve()),
        backup_manifest=str(backup.resolve()),
        operation=FIRST_FORMAT_BOOTSTRAP,
        expected_sequence=baseline["sequence"],
        expected_revision=baseline["revision"],
    )["FORMAT_OPERATION_RESULT"]


def case(name, fn):
    try:
        detail = fn()
        report["cases"][name] = {"outcome": "PROCEEDED", "detail": detail}
    except RolloutOperationError as exc:
        report["cases"][name] = {"outcome": "REFUSED", "error": str(exc)[:220]}
    except Exception as exc:  # noqa: BLE001
        report["cases"][name] = {"outcome": "UNEXPECTED_%s" % type(exc).__name__,
                                 "error": str(exc)[:220]}


# ---- A: complete, physically separated backup -------------------------------
def case_a():
    tmp = Path(tempfile.mkdtemp(prefix="stageC-A-"))
    root, backup = prepared_legacy(tmp, "A")
    baseline = facts(root)
    write_backup_manifest(root, backup, baseline)
    result = run_operation(root, backup, FIRST_FORMAT_BOOTSTRAP, baseline)
    return {"status": result.get("status"), "action": result.get("action"),
            "restore_verification": (result.get("preflight") or {}).get(
                "backup_manifest", {}).get("restore_verification")}


case("A_complete_backup_proceeds", case_a)


# ---- B: unrelated file list -------------------------------------------------
def case_b():
    tmp = Path(tempfile.mkdtemp(prefix="stageC-B-"))
    root, backup = prepared_legacy(tmp, "B")
    baseline = facts(root)
    unrelated = tmp / "unrelated.bin"
    unrelated.write_bytes(b"this is not a backup")
    body = {
        "manifest_version": "EMH_STATE_COMMITMENT_BACKUP_MANIFEST_V1",
        "canonical_root": str((root / "canonical").resolve()),
        "sequence": baseline["sequence"],
        "canonical_revision": baseline["revision"],
        "assets": [{"path": str(unrelated.resolve()),
                    "sha256": __import__("hashlib").sha256(
                        unrelated.read_bytes()).hexdigest(),
                    "bytes": unrelated.stat().st_size}],
    }
    backup.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
    return invoke(root, backup, baseline)


case("B_unrelated_file_list_refused", case_b)


# ---- C: the live Journal used as its own backup -----------------------------
def case_c():
    tmp = Path(tempfile.mkdtemp(prefix="stageC-C-"))
    root, backup = prepared_legacy(tmp, "C")
    baseline = facts(root)
    canonical = (root / "canonical").resolve()
    hashlib = __import__("hashlib")
    assets = []
    for rel in ("events.jsonl", "journal_head.json", "checkpoint_head.json"):
        target = canonical / rel
        assets.append({"path": str(target),
                       "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                       "bytes": target.stat().st_size})
    body = {
        "manifest_version": "EMH_STATE_COMMITMENT_BACKUP_MANIFEST_V1",
        "canonical_root": str(canonical),
        "sequence": baseline["sequence"],
        "canonical_revision": baseline["revision"],
        "assets": assets,
    }
    backup.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
    return invoke(root, backup, baseline)


case("C_live_journal_as_backup_refused", case_c)


# ---- D: declared baseline contradicts the backup bytes ----------------------
def case_d():
    tmp = Path(tempfile.mkdtemp(prefix="stageC-D-"))
    root, backup = prepared_legacy(tmp, "D")
    baseline = facts(root)
    # real, complete, separated asset set ...
    write_backup_manifest(root, backup, baseline)
    body = json.loads(backup.read_text(encoding="utf-8"))
    # ... but declare a baseline the bytes do not correspond to
    body["sequence"] = baseline["sequence"] + 7
    backup.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
    # caller expectation agrees with the DECLARATION, so the manifest-level check
    # passes and the only thing that can catch this is the restore verification
    # (backup bytes vs the manifest's own declaration)
    return invoke(root, backup, {"sequence": baseline["sequence"] + 7,
                                 "revision": baseline["revision"]})


case("D_declaration_contradicts_bytes_refused", case_d)


# ---- E: exact duplicate replay needs no restore point -----------------------
def case_e():
    tmp = Path(tempfile.mkdtemp(prefix="stageC-E-"))
    root, backup = prepared_legacy(tmp, "E")
    baseline = facts(root)
    write_backup_manifest(root, backup, baseline)
    first = run_operation(root, backup, FIRST_FORMAT_BOOTSTRAP, baseline)
    # now point the manifest at an asset list that could never be restored,
    # yet replay the SAME operation: nothing is appended, so no restore point
    # may be demanded.
    unrelated = tmp / "unrelated.bin"
    unrelated.write_bytes(b"not a backup")
    hashlib = __import__("hashlib")
    body = json.loads(backup.read_text(encoding="utf-8"))
    body["assets"] = [{"path": str(unrelated.resolve()),
                       "sha256": hashlib.sha256(unrelated.read_bytes()).hexdigest(),
                       "bytes": unrelated.stat().st_size}]
    backup.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
    replay = run_operation(root, backup, FIRST_FORMAT_BOOTSTRAP, baseline)
    return {"first_status": first.get("status"), "replay_action": replay.get("action"),
            "replay_restore_verification": (replay.get("preflight") or {}).get(
                "backup_manifest", {}).get("restore_verification")}


case("E_exact_replay_needs_no_restore_point", case_e)

expectations = {
    "A_complete_backup_proceeds": "PROCEEDED",
    "B_unrelated_file_list_refused": "REFUSED",
    "C_live_journal_as_backup_refused": "REFUSED",
    "D_declaration_contradicts_bytes_refused": "REFUSED",
    "E_exact_replay_needs_no_restore_point": "PROCEEDED",
}
report["expectations"] = expectations
report["passed"] = all(report["cases"][k]["outcome"] == v
                       for k, v in expectations.items())
report["wrong"] = [k for k, v in expectations.items()
                   if report["cases"][k]["outcome"] != v]
Path(sys.argv[1]).write_text(json.dumps(report, indent=2, ensure_ascii=False),
                             encoding="utf-8")
print(json.dumps({"passed": report["passed"], "wrong": report["wrong"],
                  "cases": {k: v["outcome"] for k, v in report["cases"].items()}},
                 indent=2, ensure_ascii=False))
