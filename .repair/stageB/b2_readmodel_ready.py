"""Stage B2 driver - DERIVED_READMODEL_READINESS (RC-26 / RC-25).

Builds a REAL read model from a fixture world with the product builder, then
measures `readmodel_health()` across a matrix of artifact states. Before the fix
every non-healthy-but-plausible state is reported OK; after the fix each must be
reported as the specific failure it is, and the healthy artifact must stay OK.
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(WT), str(WT / "console"), str(WT / "tests" / "runtime")]

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.readmodel_builder import ReadModelBuilder  # noqa: E402
from console_runtime.health import readmodel_health  # noqa: E402
from console_runtime.readmodel_artifact import verify_readmodel_artifact  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="emh-b2-"))
world = build_world(tmp / "canonical")
eng, proj = world["eng"], world["proj"]

baseline_out = tmp / "rm-baseline"
builder = ReadModelBuilder(proj, output_dir=str(baseline_out))
built = builder.build(commit=True)
manifest = json.loads((baseline_out / "manifest.json").read_text(encoding="utf-8"))
revision = manifest["canonical_revision"]
print("built files:", built.get("file_count"), "revision:", revision[:24])

report = {"baseline_file_count": built.get("file_count"),
          "declared_file_count": manifest.get("file_count"),
          "revision": revision, "cases": {}}


def case(name, mutate, expected_status):
    out = tmp / ("rm-" + name)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(baseline_out, out)
    detail = mutate(out)
    health = readmodel_health(out, expected_canonical_revision=revision)
    artifact = verify_readmodel_artifact(out)
    report["cases"][name] = {
        "mutation": detail,
        "health_status": health.get("status"),
        "artifact_status": artifact["status"],
        "expected": expected_status,
        "correct": health.get("status") == expected_status,
        "health_detail": {k: v for k, v in health.items()
                          if k in ("artifact_status", "missing_files",
                                   "empty_or_truncated", "content_mismatches",
                                   "declared_file_count", "observed_file_count")},
    }


# 1) healthy control - must stay OK
case("healthy", lambda d: "unmodified", "OK")

# 2) hollow shell: keep only manifest.json + catalog/catalog.json (the reviewer's case)
def hollow(d):
    keep = {Path("manifest.json"), Path("catalog") / "catalog.json"}
    removed = []
    for p in sorted(d.rglob("*")):
        if p.is_file() and p.relative_to(d) not in keep:
            p.unlink()
            removed.append(p.relative_to(d).as_posix())
    return {"removed_files": len(removed), "removed_sample": removed[:5]}


case("hollow_two_files_only", hollow, "INCOMPLETE_ARTIFACT")


# 3) one declared file deleted
def one_missing(d):
    target = None
    for rel in sorted(manifest["files"]):
        if rel != "catalog/catalog.json":
            target = rel
            break
    (d / target).unlink()
    return {"deleted": target}


case("one_declared_file_missing", one_missing, "INCOMPLETE_ARTIFACT")


# 4) one file truncated to empty
def emptied(d):
    target = None
    for rel in sorted(manifest["files"]):
        if rel not in ("catalog/catalog.json", "README.md"):
            target = rel
            break
    (d / target).write_bytes(b"")
    return {"emptied": target}


case("declared_file_emptied", emptied, "INCOMPLETE_ARTIFACT")


# 5) content changed but hash left as declared
def tampered(d):
    target = "catalog/catalog.json"
    body = json.loads((d / target).read_text(encoding="utf-8"))
    body.setdefault("rooms", [])
    body["rooms"] = list(body["rooms"]) + [{"room_id": "ROOM-INJECTED"}]
    (d / target).write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return {"modified": target}


case("content_tampered_hash_stale", tampered, "INCOMPLETE_ARTIFACT")


# 6) manifest output_digest no longer binds the file inventory.
#    Isolated so the failure is attributed to the digest check, not to a
#    coincidental missing file: only an EXISTING entry's hash is altered.
def unbound(d):
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    victim = sorted(k for k in m["files"] if k.endswith(".json"))[0]
    m["files"] = dict(m["files"])
    m["files"][victim] = "0" * 64          # same inventory, changed value
    (d / "manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    return {"changed": "existing entry hash rewritten; output_digest left stale",
            "victim": victim}


case("manifest_output_digest_stale", unbound, "INCOMPLETE_ARTIFACT")


# 6b) prove the digest check itself fires: recompute output_digest after the
#     inventory edit, so binding holds while one declared hash is now wrong.
def unbound_but_rebound(d):
    from runtime.jcs import jcs_sha256_hex
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    victim = sorted(k for k in m["files"] if k.endswith(".json"))[0]
    m["files"] = dict(m["files"])
    m["files"][victim] = "0" * 64
    m["output_digest"] = jcs_sha256_hex({"files": m["files"]})
    (d / "manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    return {"changed": "entry hash rewritten and output_digest rebound",
            "victim": victim}


case("manifest_rebound_hash_mismatch", unbound_but_rebound, "INCOMPLETE_ARTIFACT")


# 7) revision drift must be STALE, not OK
out = tmp / "rm-stale"
shutil.copytree(baseline_out, out)
health = readmodel_health(out, expected_canonical_revision="journal:" + "0" * 64)
report["cases"]["wrong_revision"] = {
    "mutation": "expected_canonical_revision forced to a different digest",
    "health_status": health.get("status"),
    "expected": "STALE",
    "correct": health.get("status") == "STALE",
}

eng.close()
proj.close()

ok = all(v["correct"] for v in report["cases"].values())
report["verdict"] = "MATRIX_CORRECT" if ok else "MATRIX_WRONG"
Path(sys.argv[1]).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
print(json.dumps({k: {"health": v["health_status"], "artifact": v.get("artifact_status"),
                      "expected": v["expected"], "ok": v["correct"]}
                  for k, v in report["cases"].items()}, indent=2, ensure_ascii=False))
