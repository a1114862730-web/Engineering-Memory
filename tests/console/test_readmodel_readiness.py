"""B2（RC-26 / RC-25）就绪证明的产品回归。

**为什么需要这个文件**：本轮最终范围复核发现，A/C 都有产品守护，
但 B2 的 `verify_readmodel_artifact` 与 `readmodel_health` 在
`tests/console` / `tests/runtime` 下**零命中** —— 建立轮只留下独立驱动
`.repair/stageB/b2_readmodel_ready.py`，没有可回归的产品测试。
本文件把该驱动证明过的攻击面固化为产品回归。

被测契约（三维证明，缺一不可）：
  1. **存在性**：清单声明的文件必须都在；
  2. **内容**：字节哈希必须与清单自声明一致；
  3. **绑定**：清单必须绑定到预期的 canonical revision。

健康判定**不得采信**自报的 `build_status=READY`。

全部使用隔离临时世界 + 真实 `ReadModelBuilder`，不接触任何真实产物。
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "console"))
sys.path.insert(0, str(ROOT / "tests" / "runtime"))

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.readmodel_builder import ReadModelBuilder  # noqa: E402
from console_runtime.health import readmodel_health  # noqa: E402
from console_runtime.readmodel_artifact import verify_readmodel_artifact  # noqa: E402

_BASE = {}


def _baseline():
    """构建一次真实产物并复用（module 级缓存）。"""
    if _BASE:
        return _BASE
    tmp = Path(tempfile.mkdtemp(prefix="emh-b2-test-"))
    world = build_world(tmp / "canonical")
    try:
        out = tmp / "rm-baseline"
        built = ReadModelBuilder(world["proj"], output_dir=str(out)).build(commit=True)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        _BASE.update({"tmp": tmp, "out": out, "built": built, "manifest": manifest,
                      "revision": manifest["canonical_revision"]})
    finally:
        world["eng"].close()
        world["proj"].close()
    return _BASE


def _variant(name, mutate):
    base = _baseline()
    out = base["tmp"] / ("rm-" + name)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(base["out"], out)
    detail = mutate(out, base["manifest"])
    return out, detail


class TestReadModelReadiness(unittest.TestCase):

    def test_healthy_artifact_is_ok(self):
        base = _baseline()
        health = readmodel_health(base["out"],
                                 expected_canonical_revision=base["revision"])
        self.assertEqual(health.get("status"), "OK", health)
        art = verify_readmodel_artifact(base["out"])
        self.assertEqual(art["status"], "OK", art)

    def test_hollow_shell_is_incomplete(self):
        """复核者用例：只留 manifest.json + catalog/catalog.json。"""
        def hollow(d, _m):
            keep = {Path("manifest.json"), Path("catalog") / "catalog.json"}
            removed = 0
            for p in sorted(d.rglob("*")):
                if p.is_file() and p.relative_to(d) not in keep:
                    p.unlink()
                    removed += 1
            return {"removed": removed}
        out, detail = _variant("hollow", hollow)
        self.assertGreater(detail["removed"], 0, "该变异必须真的删掉文件")
        health = readmodel_health(out, expected_canonical_revision=_baseline()["revision"])
        self.assertEqual(health.get("status"), "INCOMPLETE_ARTIFACT", health)

    def test_one_declared_file_missing_is_incomplete(self):
        def one_missing(d, manifest):
            target = None
            for rel in sorted(manifest["files"]):
                if rel not in ("catalog/catalog.json", "README.md"):
                    target = rel
                    break
            self.assertIsNotNone(target, "清单里应有可删的非豁免文件")
            (d / target).unlink()
            return {"deleted": target}
        out, detail = _variant("missing", one_missing)
        health = readmodel_health(out, expected_canonical_revision=_baseline()["revision"])
        self.assertEqual(health.get("status"), "INCOMPLETE_ARTIFACT", health)
        self.assertIn(detail["deleted"], json.dumps(health, ensure_ascii=False),
                      "缺失文件名应出现在诊断里")

    def test_tampered_content_is_detected(self):
        """改内容但不动清单：绑定被打破，必须被发现。"""
        def tamper(d, manifest):
            target = None
            for rel in sorted(manifest["files"]):
                if rel not in ("manifest.json",):
                    target = rel
                    break
            p = d / target
            p.write_bytes(p.read_bytes() + b"\nTAMPERED\n")
            return {"tampered": target}
        out, detail = _variant("tamper", tamper)
        health = readmodel_health(out, expected_canonical_revision=_baseline()["revision"])
        self.assertNotEqual(health.get("status"), "OK",
                            "内容被改写后不得仍判 OK")
        art = verify_readmodel_artifact(out)
        self.assertNotEqual(art["status"], "OK")

    def test_wrong_expected_revision_is_not_ok(self):
        """绑定维度：revision 不符不得判 OK。"""
        base = _baseline()
        health = readmodel_health(base["out"],
                                  expected_canonical_revision="journal:" + "0" * 64)
        self.assertNotEqual(health.get("status"), "OK", health)

    def test_self_reported_ready_is_not_trusted(self):
        """把自报 build_status 改成 READY，不得因此被判健康。"""
        def claim_ready(d, _m):
            p = d / "manifest.json"
            doc = json.loads(p.read_text(encoding="utf-8"))
            doc["build_status"] = "READY"
            keep = {Path("manifest.json"), Path("catalog") / "catalog.json"}
            for f in sorted(d.rglob("*")):
                if f.is_file() and f.relative_to(d) not in keep:
                    f.unlink()
            p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            return {"build_status": "READY", "files_gutted": True}
        out, _detail = _variant("claimready", claim_ready)
        health = readmodel_health(out, expected_canonical_revision=_baseline()["revision"])
        self.assertNotEqual(health.get("status"), "OK",
                            "自报 READY 不得覆盖缺失文件的机器事实")


if __name__ == "__main__":
    unittest.main()
