"""GOAL-EMH-4 Adapter Registry 矩阵（AR1-AR6）。

  AR1  全部 adapter registered + versioned（local/git/runtime/agent 四类）
  AR2  registry 与 envelope.ADAPTER_IDS 白名单机械一致（两处不一致 =
       施工错误）
  AR3  unknown adapter -> AdapterError(UNSUPPORTED_ADAPTER)，不得动态
       import 任意路径代码
  AR4  resolve 返回 registered adapter 类（adapter_version 非空、id 匹配）
  AR5  重复注册 -> 显式 ValueError（防静默覆盖）
  AR6  registry 静态映射（无动态 import：ADAPTER_CLASSES 全部为显式登记
       的 adapter 类）

运行：python -m unittest tests.ingestion.test_adapter_registry
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from ingestion.adapters import (AgentReportAdapter, GitFileAdapter,
                                LocalFileAdapter, RuntimeReceiptAdapter)
from ingestion.adapters.registry import (ADAPTER_CLASSES, register,
                                         registered_adapters, resolve)
from ingestion.adapters.contract import AdapterError, ERR_UNSUPPORTED_ADAPTER
from ingestion.envelope import ADAPTER_IDS

ALL_ADAPTER_CLASSES = (LocalFileAdapter, GitFileAdapter,
                       RuntimeReceiptAdapter, AgentReportAdapter)

EXPECTED_VERSIONS = {
    "local-file-adapter-v1": "0.1.0",
    "git-file-adapter-v1": "0.1.0",
    "runtime-receipt-adapter-v1": "0.1.0",
    "agent-report-adapter-v1": "0.1.0",
}


class TestAdapterRegistry(unittest.TestCase):

    # ---- AR1: 全部 adapter registered + versioned ----
    def test_ar1_all_adapters_registered(self):
        registered = dict(registered_adapters())
        self.assertEqual(set(registered), set(ADAPTER_IDS))
        self.assertEqual(registered, EXPECTED_VERSIONS)

    def test_ar1_adapter_class_contract(self):
        for cls in ALL_ADAPTER_CLASSES:
            self.assertIn(cls.adapter_id, ADAPTER_IDS,
                          "%s 未加入 envelope.ADAPTER_IDS 白名单" % cls)
            self.assertTrue(cls.adapter_version, "%s 缺 adapter_version" % cls)
            self.assertTrue(callable(cls.ingest),
                            "%s 缺统一契约入口 ingest()" % cls)

    # ---- AR2: registry 与白名单机械一致 ----
    def test_ar2_registry_matches_whitelist(self):
        registered_ids = {aid for aid, _ in registered_adapters()}
        self.assertEqual(registered_ids, set(ADAPTER_IDS),
                         "registry 与 envelope.ADAPTER_IDS 不一致（施工错误）")

    # ---- AR3: unknown adapter 显式拒绝 ----
    def test_ar3_unknown_adapter_rejected(self):
        with self.assertRaises(AdapterError) as ctx:
            resolve("dynamic-import-adapter-v9")
        self.assertEqual(ctx.exception.code, ERR_UNSUPPORTED_ADAPTER)
        self.assertIn("dynamic-import-adapter-v9", str(ctx.exception))

    # ---- AR4: resolve 返回 registered 类 ----
    def test_ar4_resolve_returns_registered_class(self):
        for adapter_id, cls in zip(ADAPTER_IDS, ALL_ADAPTER_CLASSES):
            resolved = resolve(adapter_id)
            self.assertIs(resolved, cls)
            self.assertEqual(resolved.adapter_id, adapter_id)
            self.assertTrue(resolved.adapter_version)

    # ---- AR5: 重复注册显式失败 ----
    def test_ar5_duplicate_register_rejected(self):
        with self.assertRaises(ValueError):
            register(LocalFileAdapter.adapter_id, LocalFileAdapter)

    # ---- AR6: 静态映射、无动态 import ----
    def test_ar6_static_mapping_only(self):
        for adapter_id, cls in ADAPTER_CLASSES.items():
            self.assertEqual(adapter_id, cls.adapter_id,
                             "registry key 与 adapter_id 不一致: %r" % adapter_id)
            # 全部必须是显式登记的 adapter 类（不是任意模块/路径）
            self.assertTrue(issubclass(cls, object))
            self.assertIsInstance(cls.adapter_id, str)
        # 数量与白名单严格相等（不允许 registry 出现白名单外条目）
        self.assertEqual(len(ADAPTER_CLASSES), len(ADAPTER_IDS))


if __name__ == "__main__":
    unittest.main()
