"""GOAL-EMH-10 P1 fix targeted test：项目根路径误报 SECRET_BLOCKED 修复。

背景：真实工程文档（如 quant-research-workbench 的 CURRENT_ROUTE_STATUS.md）
自引用自身绝对路径（D:\\quant-research-workbench），被 HIGH_RISK_SECRET_PATTERNS
的本地绝对路径形态误判为 secret，导致权威事实板无法摄入（P1 blocking defect）。

修复：sensitivity 扫描前掩蔽已知项目根路径（应用层注入 project_roots）；其余
绝对路径（用户目录 / UNC / 任意盘符）与真实 secret 形态继续 fail-closed。

覆盖：
  PM1  mask_known_project_paths 纯函数（反斜杠/正斜杠两种形式）
  PM2  pipeline dry_run：仅含项目根路径的文档 -> NOT_COMMITTED（不再误报）
  PM3  pipeline dry_run：含用户目录路径（C:\\Users\\...）-> 仍 SECRET_BLOCKED
  PM4  pipeline dry_run：含真实 secret sentinel -> 仍 SECRET_BLOCKED
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.sensitivity import (  # noqa: E402
    PROJECT_ROOT_PLACEHOLDER,
    SECRET_BLOCKED,
    mask_known_project_paths,
)
from tests.ingestion.test_helpers import build_ingestion_world, make_envelope  # noqa: E402

PROJECT_ROOT = r"D:\quant-research-workbench"
USER_DIR_PATH = r"C:\Users\Administrator\AppData\Local\SomeApp"
# 与 test_secret_footprint 同形态的真实 secret sentinel（值长度 >= 16）
SECRET_SRC = (b"POWERSHELL_FACT demo db password = hunter2\n"
              b"api_key = 0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5\n")


class TestProjectPathMasking(unittest.TestCase):

    # ---- PM1: 纯函数 ----
    def test_pm1_mask_backslash_and_forward_slash(self):
        text = ("本文件是 `%s` 的动态事实板；子路径 %s\\docs\\a.md 也需掩蔽；"
                "反斜杠形式 %s" % (PROJECT_ROOT, PROJECT_ROOT, PROJECT_ROOT))
        masked = mask_known_project_paths(text, [PROJECT_ROOT])
        self.assertNotIn(PROJECT_ROOT, masked)
        self.assertIn(PROJECT_ROOT_PLACEHOLDER, masked)
        self.assertNotIn(PROJECT_ROOT.replace("\\", "/"), masked)

    def test_pm1_mask_unknown_path_untouched(self):
        text = "其他路径 %s 与用户目录 %s 不应被掩蔽" % (r"D:\other\repo", USER_DIR_PATH)
        masked = mask_known_project_paths(text, [PROJECT_ROOT])
        self.assertIn(r"D:\other\repo", masked)
        self.assertIn(USER_DIR_PATH, masked)

    # ---- PM2: 项目根路径不再误报 ----
    def test_pm2_project_root_doc_not_secret_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            world = build_ingestion_world(tmp)
            try:
                pipeline = IngestionPipeline(
                    data_dir=tmp, root=tmp,
                    readmodel_dir=str(Path(tmp) / "readmodel"),
                    project_roots=[PROJECT_ROOT])
                source = ("当前状态板：本文件是 `%s` 的动态当前事实板，基线 "
                          "HEAD=f03b0d2。\n" % PROJECT_ROOT).encode("utf-8")
                env = make_envelope(world, source, source_type="DOCUMENT",
                                    source_ref="file:///test/route-status.md")
                rep = pipeline.dry_run(env, claim_text="当前路线状态事实",
                                       memory_type="FACT",
                                       claim_domain="INTERPRETATION")
                self.assertEqual(rep["status"], "NOT_COMMITTED",
                                 "项目根路径文档不应 SECRET_BLOCKED: %s" % rep["status"])
                self.assertNotEqual(rep["sensitivity"]["class"], SECRET_BLOCKED)
            finally:
                world["proj"].close()

    # ---- PM3: 用户目录路径仍阻断 ----
    def test_pm3_user_dir_path_still_secret_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            world = build_ingestion_world(tmp)
            try:
                pipeline = IngestionPipeline(
                    data_dir=tmp, root=tmp,
                    readmodel_dir=str(Path(tmp) / "readmodel"),
                    project_roots=[PROJECT_ROOT])
                source = ("Chrome user data: `%s\\User Data`\n" % USER_DIR_PATH).encode("utf-8")
                env = make_envelope(world, source, source_type="DOCUMENT",
                                    source_ref="file:///test/chrome.md")
                rep = pipeline.dry_run(env, claim_text="Chrome 路径事实",
                                       memory_type="FACT",
                                       claim_domain="INTERPRETATION")
                self.assertEqual(rep["status"], SECRET_BLOCKED,
                                 "用户目录绝对路径必须继续 fail-closed")
            finally:
                world["proj"].close()

    # ---- PM4: 真实 secret 形态仍阻断 ----
    def test_pm4_real_secret_still_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            world = build_ingestion_world(tmp)
            try:
                pipeline = IngestionPipeline(
                    data_dir=tmp, root=tmp,
                    readmodel_dir=str(Path(tmp) / "readmodel"),
                    project_roots=[PROJECT_ROOT])
                source = SECRET_SRC + (b"\nproject root: " + PROJECT_ROOT.encode("utf-8"))
                env = make_envelope(world, source, source_type="POWERSHELL_FACT",
                                    source_ref="file:///test/secret.md")
                rep = pipeline.dry_run(env, claim_text="secret footprint claim",
                                       memory_type="FACT",
                                       claim_domain="INTERPRETATION")
                self.assertEqual(rep["status"], SECRET_BLOCKED,
                                 "真实 secret 形态必须继续 SECRET_BLOCKED")
            finally:
                world["proj"].close()

    # ---- PM5: 不注入 project_roots 时行为不变（冻结兼容） ----
    def test_pm5_no_project_roots_keeps_frozen_behavior(self):
        text = "本文件是 `%s` 的动态事实板" % PROJECT_ROOT
        self.assertEqual(mask_known_project_paths(text), text)


if __name__ == "__main__":
    unittest.main()
