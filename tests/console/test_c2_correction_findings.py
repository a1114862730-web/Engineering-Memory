"""Correction #2 六项补正的产品回归（IR-C1-F01..F06）。

每个用例都**攻击真实判断条件**，而不是测试自己的期望：

  R1  IR-C1-F01  读门验证的快照必须就是后续消费的快照（同代目击）；
  R2  IR-C1-F06  写侧上下文可以接受"合法落后"，但不得接受语义伪造的派生状态；
  R3  IR-C1-F02  恢复点必须与 live 底层文件**物理分离**（硬链接/别名）；
  R4  IR-C1-F03  readmodel 完整性不能等于"清单自报自洽"（缩清单+重绑）；
  R5  IR-C1-F04  普通安全说明不得被当成秘密，同时真实凭据形态继续被拦；
  R6  IR-C1-F05  `hidden_room_count` 只在调用方本项目范围内成立。

全部使用隔离临时世界，不接触真实 EMH 数据。
"""
import hashlib
import json
import os
import sqlite3
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for entry in (ROOT, ROOT / "console", ROOT / "tests" / "runtime",
              ROOT / "tests" / "console"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.jcs import jcs_sha256_hex  # noqa: E402
from runtime.readmodel_builder import ReadModelBuilder  # noqa: E402
from runtime.sqlite_projection import SQLiteProjection  # noqa: E402
from console_runtime.canonical import CanonicalSession  # noqa: E402
from console_runtime.health import readmodel_health  # noqa: E402
from console_runtime.readmodel_artifact import verify_readmodel_artifact  # noqa: E402
from console_runtime.recall import RecallEngine  # noqa: E402
from ingestion.sensitivity import classify_structured_source  # noqa: E402

POISON = "REVIEW_AFTER_GATE_POISON"


def _world(tmp_path, tag="w"):
    canonical = Path(tmp_path) / tag / "canonical"
    world = build_world(canonical)
    return canonical, world


def _close(world):
    world["eng"].close()
    world["proj"].close()


def _journal_hashes(canonical):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in Path(canonical).glob("*.json")}


class R1SameSnapshotVerificationAndConsumption(unittest.TestCase):
    """IR-C1-F01：验证与消费必须落在同一段有效读事务里。"""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(prefix="emh-c2-r1-")
        self.canonical, self.world = _world(self._tmp.name)
        self.db = Path(self.canonical) / "canonical_projection.sqlite3"
        self.memory_id = self.world["ids"]["mem_c"]

    def tearDown(self):
        _close(self.world)
        self._tmp.cleanup()

    def _foreign_commit(self, entity_id, mutate):
        conn = sqlite3.connect(str(self.db), isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            raw = conn.execute(
                "SELECT canonical_json FROM canonical_entities WHERE entity_id=?",
                (entity_id,)).fetchone()[0]
            entity = mutate(json.loads(raw))
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE canonical_entities SET canonical_json=?, entity_digest=?"
                " WHERE entity_id=?",
                (json.dumps(entity, ensure_ascii=False),
                 jcs_sha256_hex(entity), entity_id))
            conn.execute("COMMIT")
        finally:
            conn.close()

    def test_read_transaction_is_still_open_after_the_gate(self):
        with CanonicalSession(str(self.canonical)) as session:
            state, _detail = session.read_gate()
            self.assertEqual(state, "OK")
            self.assertTrue(session.projection._conn.in_transaction,
                            "读门通过后必须仍持有那段已验证的读事务")

    def test_consumption_after_the_gate_never_sees_a_newer_foreign_commit(self):
        with CanonicalSession(str(self.canonical)) as session:
            before = session.get_entity(self.memory_id)
            state, _detail = session.read_gate()
            self.assertEqual(state, "OK")

            def poison(entity):
                entity["claim"] = POISON
                return entity

            self._foreign_commit(self.memory_id, poison)
            consumed = session.get_entity(self.memory_id)
            # 正向要求：必须**返回**内容（不是靠全拦证明安全），且内容来自
            # 已验证快照，不得带上读门之后的新写入。
            self.assertIsNotNone(consumed)
            self.assertEqual(consumed["claim"], before["claim"])

    def test_journal_and_checkpoint_bytes_are_untouched(self):
        with CanonicalSession(str(self.canonical)) as session:
            before = _journal_hashes(self.canonical)
            session.read_gate()
            self._foreign_commit(self.memory_id,
                                 lambda entity: dict(entity, claim=POISON))
            self.assertEqual(_journal_hashes(self.canonical), before)

    def test_a_new_request_rejects_the_same_corruption(self):
        """负向对照：篡改发生在下一次请求**之前**时，新请求必须拒绝。"""
        from console_runtime.canonical import CanonicalProjectionStaleError
        self._foreign_commit(self.memory_id,
                             lambda entity: dict(entity, claim=POISON))
        with CanonicalSession(str(self.canonical)) as session:
            with self.assertRaises(CanonicalProjectionStaleError):
                session.require_current_projection()

    def test_close_releases_the_pinned_transaction(self):
        session = CanonicalSession(str(self.canonical))
        session.open()
        session.read_gate()
        connection = session.projection._conn
        self.assertTrue(connection.in_transaction)
        session.close()
        # 连接已关闭：句柄不得继续占着事务（Windows 下删除/替换文件需要它释放）。
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_recall_consumes_the_verified_snapshot(self):
        """真实 Recall：门后提交不得进入本次响应，但响应必须照常返回。"""
        request = {"query": "guard", "project_id": "project:sandbox-alpha",
                   "intent": "CURRENT_CONTEXT", "budget": 12000}
        real_gate = CanonicalSession.require_current_projection
        state = {}
        allow = threading.Event()
        committed = threading.Event()
        finished = threading.Event()

        with CanonicalSession(str(self.canonical)) as probe:
            rooms = probe.entities_by_type("ROOM")
        target = next(room for room in rooms
                      if room.get("project_id") == "project:sandbox-alpha")

        def writer():
            conn = sqlite3.connect(str(self.db), isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                assert allow.wait(15)
                room = dict(target, title="REVIEW_POST_GATE_PROJECT_TITLE")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE canonical_entities SET canonical_json=?, entity_digest=?"
                    " WHERE entity_id=?",
                    (json.dumps(room, ensure_ascii=False),
                     jcs_sha256_hex(room), room["room_id"]))
                conn.execute("COMMIT")
                state["committed"] = True
                committed.set()
                finished.wait(15)
            finally:
                conn.close()

        thread = threading.Thread(target=writer)
        thread.start()

        def gate_then_interleave(session):
            detail = real_gate(session)
            allow.set()
            assert committed.wait(15)
            return detail

        try:
            with patch.object(CanonicalSession, "require_current_projection",
                              gate_then_interleave):
                pack = RecallEngine(str(self.canonical)).recall(request)
        finally:
            finished.set()
            thread.join(20)
        self.assertTrue(state.get("committed"))
        self.assertEqual(pack["project"]["title"], "Sandbox Alpha")
        self.assertNotIn("REVIEW_POST_GATE_PROJECT_TITLE",
                         json.dumps(pack, ensure_ascii=False))


class R2ExemptionDoesNotUpgradeAuthority(unittest.TestCase):
    """IR-C1-F06：写侧上下文可以落后，但不得消费语义伪造的派生状态。"""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(prefix="emh-c2-r2-")
        self.canonical, self.world = _world(self._tmp.name, "world")
        self.db = Path(self.canonical) / "canonical_projection.sqlite3"

    def tearDown(self):
        _close(self.world)
        self._tmp.cleanup()

    def _forge_room_status(self, status="ACTIVE"):
        conn = sqlite3.connect(str(self.db))
        try:
            rows = conn.execute(
                "SELECT entity_id, canonical_json FROM canonical_entities"
                " WHERE entity_type='ROOM'").fetchall()
            room_id, raw = next(
                (rid, body) for rid, body in rows
                if json.loads(body).get("status") == "CLOSED")
            room = json.loads(raw)
            room["status"] = status
            room["closed_at"] = None
            room["default_detail_search"] = True
            conn.execute(
                "UPDATE canonical_entities SET canonical_json=?, entity_digest=?"
                " WHERE entity_id=?",
                (json.dumps(room, ensure_ascii=False),
                 jcs_sha256_hex(room), room_id))
            conn.commit()
        finally:
            conn.close()

    def test_healthy_world_is_consistent(self):
        with CanonicalSession(str(self.canonical)) as session:
            report = session.projection_binding_consistency()
        self.assertTrue(report["consistent"], report)
        # 证明范围必须如实标注：这是自洽证明，不是权威对照。
        self.assertFalse(report["authority_verified"])

    def test_semantically_forged_rows_are_detected(self):
        self._forge_room_status()
        with CanonicalSession(str(self.canonical)) as session:
            report = session.projection_binding_consistency()
        self.assertFalse(report["consistent"], report)
        self.assertEqual(report["reason"],
                         "PROJECTION_CONTENT_DIVERGES_FROM_ITS_BINDING")
        self.assertNotEqual(report["declared_state_digest"],
                            report["observed_state_digest"])

    def _forge_beta_room_active(self, root):
        """在**派生** SQLite 里把 sandbox-beta 的 CLOSED Room 改成 ACTIVE。

        这是独立复核 IR-C1-F06 的武器：可解析、行摘要自洽，但 Journal 里没有这个
        状态。Journal 不改——所以读门会拒绝，而"豁免读门"的路径正是缺口所在。
        """
        projection = Path(root) / "canonical" / "canonical_projection.sqlite3"
        conn = sqlite3.connect(str(projection))
        try:
            rows = conn.execute(
                "SELECT entity_id, canonical_json FROM canonical_entities"
                " WHERE entity_type='ROOM'").fetchall()
            room_id, raw = next(
                (rid, body) for rid, body in rows
                if json.loads(body).get("project_id") == "project:sandbox-beta")
            room = json.loads(raw)
            room["status"] = "ACTIVE"
            room["closed_at"] = None
            room["default_detail_search"] = True
            conn.execute(
                "UPDATE canonical_entities SET canonical_json=?, entity_digest=?"
                " WHERE entity_id=?",
                (json.dumps(room, ensure_ascii=False),
                 jcs_sha256_hex(room), room_id))
            conn.commit()
        finally:
            conn.close()

    def test_write_decision_context_rejects_the_forged_projection(self):
        """写侧（candidate/relation）不得把伪造 scope 当作权威上下文。"""
        from console_runtime.canonical import CanonicalProjectionStaleError
        from tools.sqlite_restore_lab import freeze_seed, gateway_for

        root = Path(self._tmp.name) / "gw"
        freeze_seed(root, commitment=False)
        gateway = gateway_for(root)
        project = "project:sandbox-beta"
        # 健康起点：sandbox-beta 只有 CLOSED Room，因此连诊断路径也解析不了它。
        with self.assertRaises(Exception):
            gateway._context(project, require_current=False)

        self._forge_beta_room_active(root)

        # 诊断/恢复路径仍可读（require_current=False 保持可用）——这正是
        # "不要以恢复安全为名全拦"的要求。
        relaxed = gateway._context(project, require_current=False)
        self.assertEqual(relaxed[0]["project_id"], project)
        self.assertTrue(relaxed[1]["room_ids"])
        # ……但写侧上下文不得消费这个伪造 scope。
        with self.assertRaises(CanonicalProjectionStaleError) as caught:
            gateway._context(project, require_current=False, authority_scope=True)
        self.assertIn("PROJECTION_CONTENT_DIVERGES_FROM_ITS_BINDING",
                      str(caught.exception))

    def test_health_still_reports_on_a_forged_projection(self):
        """health 的职责是**报告**，不得因为上下文有缺口而抛错。"""
        from tools.sqlite_restore_lab import freeze_seed, gateway_for

        root = Path(self._tmp.name) / "health"
        freeze_seed(root, commitment=False)
        gateway = gateway_for(root)
        self._forge_beta_room_active(root)
        body = gateway.health("project:sandbox-alpha")
        self.assertEqual(body.get("status"), "OK", body)

    def test_real_write_entry_refuses_the_forged_scope(self):
        """真实写入口（`memory_work`）必须拒绝由伪造 Room 撑起的 scope。

        这是 IR-C1-F06 的下游落地：不是在 `_context` 内部自证，而是从一个真实
        写 action 进入，验证**候选归属决策**没有信任错误派生状态，并且确实
        **没有产生任何候选写入**。
        """
        from tools.sqlite_restore_lab import freeze_seed, gateway_for

        root = Path(self._tmp.name) / "write"
        freeze_seed(root, commitment=False)
        gateway = gateway_for(root)
        self._forge_beta_room_active(root)
        before = len(gateway.write_loop.store.all())

        body = gateway.memory_work(
            action="create",
            request={"project_id": "project:sandbox-beta",
                     "candidate_type": "EXPLICIT_REMEMBER",
                     "claim": "forged scope must not own this candidate",
                     "claim_domain": "INTERPRETATION",
                     "evidence_text": "synthetic evidence for the forged-scope arm",
                     "actor": "WEB_CHATGPT"})
        self.assertNotEqual(body.get("status"), "OK", body)
        self.assertEqual((body.get("result") or {}).get("error_code"),
                         "CANONICAL_PROJECTION_NOT_CURRENT")
        self.assertEqual(len(gateway.write_loop.store.all()), before,
                         "被拒绝的写入口不得留下任何候选")

    def test_write_entry_still_works_on_a_healthy_projection(self):
        """正向对照：健康世界里同一个写入口必须照常工作（不是全拦）。"""
        from tools.sqlite_restore_lab import freeze_seed, gateway_for

        root = Path(self._tmp.name) / "write-ok"
        freeze_seed(root, commitment=False)
        gateway = gateway_for(root)
        body = gateway.memory_work(
            action="create",
            request={"project_id": "project:sandbox-alpha",
                     "candidate_type": "EXPLICIT_REMEMBER",
                     "claim": "healthy projection keeps the write entry usable",
                     "claim_domain": "INTERPRETATION",
                     "evidence_text": "synthetic evidence for the healthy control arm",
                     "actor": "WEB_CHATGPT"})
        result = body.get("result") or {}
        self.assertTrue(result.get("candidate_id"), body)
        self.assertEqual(result.get("status"), "DETECTED", body)
        self.assertEqual(result.get("room_id"),
                         body.get("scope", {}).get("active_project_room_id"), body)

    def test_legitimate_lag_is_still_accepted_for_recovery(self):
        """合法落后（行仍与自声明状态自洽）不得被误拦。"""
        from tools.sqlite_restore_lab import freeze_seed, gateway_for

        root = Path(self._tmp.name) / "lag"
        freeze_seed(root, commitment=False)
        gateway = gateway_for(root)
        project, scope, _snapshot, _result = gateway._context(
            "project:sandbox-alpha", require_current=False, authority_scope=True)
        self.assertEqual(project["project_id"], "project:sandbox-alpha")
        self.assertTrue(scope["room_ids"])


class R3RecoveryPointPhysicalSeparation(unittest.TestCase):
    """IR-C1-F02：不同路径 = 不同底层文件，硬链接不得被当成独立备份。"""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(prefix="emh-c2-r3-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _manifest_with_journal(self, name="fixture"):
        from test_fastpath_rollout import prepared_legacy
        root, manifest = prepared_legacy(self.root, name)
        document = json.loads(manifest.read_text())
        asset = next(item for item in document["assets"]
                     if Path(item["path"]).name == "events.jsonl")
        return root, manifest, Path(asset["path"])

    def test_hardlinked_backup_asset_is_refused_with_zero_side_effects(self):
        from test_fastpath_rollout import facts
        from tools.state_commitment_rollout import (
            FIRST_FORMAT_BOOTSTRAP, execute,
        )

        root, manifest, backup_journal = self._manifest_with_journal()
        canonical = (root / "canonical").resolve()
        baseline = facts(root)
        backup_journal.unlink()
        try:
            os.link(canonical / "events.jsonl", backup_journal)
        except OSError as exc:  # pragma: no cover - 平台不支持硬链接
            self.skipTest("hardlinks unsupported: %r" % (exc,))
        self.assertTrue(os.path.samefile(canonical / "events.jsonl", backup_journal))
        before_bytes = hashlib.sha256(backup_journal.read_bytes()).hexdigest()

        with self.assertRaises(Exception) as caught:
            execute(canonical_root=str(canonical),
                    readmodel_dir=str((root / "readmodel").resolve()),
                    backup_manifest=str(manifest.resolve()),
                    operation=FIRST_FORMAT_BOOTSTRAP,
                    expected_sequence=baseline["sequence"],
                    expected_revision=baseline["revision"])
        message = str(caught.exception)
        self.assertIn("BACKUP_SHARES_UNDERLYING_FILE_WITH_LIVE", message)
        # 检查失败必须零格式追加：序号不变，"备份"字节不变。
        after = facts(root)
        self.assertEqual(after["sequence"], baseline["sequence"])
        self.assertEqual(after["journal"], baseline["journal"])
        self.assertEqual(hashlib.sha256(backup_journal.read_bytes()).hexdigest(),
                         before_bytes)

    def test_genuinely_separate_backup_still_proceeds(self):
        from test_fastpath_rollout import facts
        from tools.state_commitment_rollout import (
            FIRST_FORMAT_BOOTSTRAP, execute,
        )

        root, manifest, _backup_journal = self._manifest_with_journal("separate")
        canonical = (root / "canonical").resolve()
        baseline = facts(root)
        result = execute(canonical_root=str(canonical),
                         readmodel_dir=str((root / "readmodel").resolve()),
                         backup_manifest=str(manifest.resolve()),
                         operation=FIRST_FORMAT_BOOTSTRAP,
                         expected_sequence=baseline["sequence"],
                         expected_revision=baseline["revision"])
        self.assertIsNotNone(result)
        after = facts(root)
        self.assertEqual(after["sequence"], baseline["sequence"] + 1)

    def test_plain_nested_copy_is_not_treated_as_a_live_alias(self):
        """分离证明不得退化成"只要路径不同就拒绝"。"""
        from tools.state_commitment_rollout import _file_identity

        live = self.root / "live.txt"
        copy = self.root / "backup" / "copy.txt"
        copy.parent.mkdir(parents=True)
        live.write_text("same bytes\n", encoding="utf-8")
        copy.write_text("same bytes\n", encoding="utf-8")
        self.assertEqual(live.read_bytes(), copy.read_bytes())
        self.assertNotEqual(_file_identity(live), _file_identity(copy))


class R4ArtifactCompletenessIsNotSelfDeclaration(unittest.TestCase):
    """IR-C1-F03：删文件 + 缩清单 + 重绑 output_digest 不得重新变绿。"""

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory(prefix="emh-c2-r4-")
        world = build_world(Path(cls._tmp.name) / "canonical")
        cls.output = Path(cls._tmp.name) / "readmodel"
        try:
            ReadModelBuilder(world["proj"],
                             output_dir=str(cls.output)).build(commit=True)
        finally:
            _close(world)
        cls.manifest = json.loads(
            (cls.output / "manifest.json").read_text(encoding="utf-8"))
        cls.revision = cls.manifest["canonical_revision"]

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _copy(self, name):
        import shutil
        target = Path(self._tmp.name) / ("rm-" + name)
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(self.output, target)
        return target

    def test_real_builder_output_is_ok(self):
        self.assertEqual(verify_readmodel_artifact(self.output)["status"], "OK")
        health = readmodel_health(self.output,
                                  expected_canonical_revision=self.revision)
        self.assertEqual(health["status"], "OK")

    def test_healthy_artifact_declares_every_observed_file(self):
        report = verify_readmodel_artifact(self.output)
        self.assertEqual(report["inventory"]["undeclared"], [])
        self.assertTrue(report["structure"]["ok"], report["structure"])

    def test_unknown_expected_revision_is_not_reported_as_ok(self):
        health = readmodel_health(self.output, expected_canonical_revision=None)
        self.assertEqual(health["status"], "UNVERIFIED_AUTHORITY", health)

    def test_hollow_shell_with_shrunk_rebound_manifest_is_rejected(self):
        hollow = self._copy("hollow")
        keep = {"manifest.json", "catalog/catalog.json"}
        for path in sorted(hollow.rglob("*")):
            if path.is_file() and path.relative_to(hollow).as_posix() not in keep:
                path.unlink()
        document = json.loads((hollow / "manifest.json").read_text(encoding="utf-8"))
        document["files"] = {
            "catalog/catalog.json": hashlib.sha256(
                (hollow / "catalog/catalog.json").read_bytes()).hexdigest()}
        document["file_count"] = 1
        document["output_digest"] = jcs_sha256_hex({"files": document["files"]})
        (hollow / "manifest.json").write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8")

        report = verify_readmodel_artifact(hollow)
        self.assertEqual(report["status"], "STRUCTURE_MISMATCH", report)
        # 清单自绑定本身是"通过"的——正因如此，单靠自洽证明不够。
        self.assertTrue(report["manifest_binding"]["ok"])
        kinds = {problem["kind"] for problem in report["structure"]["problems"]}
        self.assertIn("MISSING_REQUIRED_CARRIER", kinds)
        self.assertIn("POINTER_UNRESOLVABLE", kinds)
        health = readmodel_health(hollow, expected_canonical_revision=self.revision)
        self.assertEqual(health["status"], "INCOMPLETE_ARTIFACT", health)

    def test_shrinking_without_rebinding_is_still_rejected(self):
        hollow = self._copy("norebind")
        keep = {"manifest.json", "catalog/catalog.json"}
        for path in sorted(hollow.rglob("*")):
            if path.is_file() and path.relative_to(hollow).as_posix() not in keep:
                path.unlink()
        health = readmodel_health(hollow, expected_canonical_revision=self.revision)
        self.assertEqual(health["status"], "INCOMPLETE_ARTIFACT", health)

    def test_frontdoor_marker_is_part_of_the_contract(self):
        broken = self._copy("nofrontdoor")
        (broken / "README.md").write_text("# no anchor here\n", encoding="utf-8")
        document = json.loads((broken / "manifest.json").read_text(encoding="utf-8"))
        document["files"]["README.md"] = hashlib.sha256(
            (broken / "README.md").read_bytes()).hexdigest()
        document["output_digest"] = jcs_sha256_hex({"files": document["files"]})
        (broken / "manifest.json").write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8")
        report = verify_readmodel_artifact(broken)
        self.assertEqual(report["status"], "STRUCTURE_MISMATCH")
        kinds = {problem["kind"] for problem in report["structure"]["problems"]}
        self.assertIn("FRONTDOOR_MARKER_ABSENT", kinds)

    def test_legal_zero_byte_carrier_is_not_a_defect(self):
        zero = self._copy("zerobyte")
        target = zero / "catalog" / "knowledge-map.jsonl"
        target.write_bytes(b"")
        document = json.loads((zero / "manifest.json").read_text(encoding="utf-8"))
        document["files"]["catalog/knowledge-map.jsonl"] = hashlib.sha256(b"").hexdigest()
        document["output_digest"] = jcs_sha256_hex({"files": document["files"]})
        (zero / "manifest.json").write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8")
        report = verify_readmodel_artifact(zero)
        self.assertEqual(report["status"], "OK", report)
        self.assertIn("catalog/knowledge-map.jsonl", report["empty_files"])


class R5OrdinaryProseIsNotASecret(unittest.TestCase):
    """IR-C1-F04：字段名说明不是凭据，真实赋值仍然是凭据。"""

    LEGAL = (
        "The password field is optional.",
        "Do not log the password value.",
        "api_key: null",
        "client_secret is read from the environment.",
        "token: true",
        "secret: null",
        "The repair was completed.",
        "The password rotation policy is documented in the runbook.",
    )
    REAL_ASSIGNMENTS = (
        "password = hunter2",
        "password=" + "J" * 16,
        "api_key=abcdefghijklmnopqrstu",
        "client_secret: " + "N" * 32,
        "aws_secret_access_key = " + "K" * 40,
        "postgres://user:" + "L" * 16 + "@localhost:5432/db",
        "Bearer " + "M" * 40,
        "sk-" + "H" * 32,
        "-----BEGIN RSA PRIVATE KEY-----",
    )

    def _classify(self, text):
        return classify_structured_source({"constraints": [text]})

    def test_legal_prose_is_not_blocked(self):
        for text in self.LEGAL:
            with self.subTest(text=text):
                result = self._classify(text)
                self.assertEqual(result["decision"], "SAFE",
                                 "合法工程文本被误判: %s (rule=%s)"
                                 % (text, (result.get("diagnostic") or {}).get("rule_id")))

    def test_real_assignments_are_still_blocked(self):
        for text in self.REAL_ASSIGNMENTS:
            with self.subTest(text=text[:32]):
                result = self._classify(text)
                self.assertEqual(result["decision"], "SECRET_BLOCKED",
                                 "真实凭据形态漏判: %s" % text)
                self.assertTrue((result.get("diagnostic") or {}).get("rule_id"))

    def test_credential_key_name_as_dict_key_is_blocked_by_structure(self):
        """key 的覆盖靠结构位置，不靠行内上下文。"""
        for value in ({"password": "hunter2"}, {"api_key": None},
                      {"config": {"client_secret": "hunter2"}}):
            with self.subTest(value=value):
                result = classify_structured_source({"constraints": [value]})
                self.assertEqual(result["decision"], "SECRET_BLOCKED", result)

    def test_bare_field_name_is_still_a_key_but_prose_is_not(self):
        """独立键名仍算凭据键（既有语义），散文里的字段名不算。"""
        for text in ("password", "api_key", "client_secret"):
            with self.subTest(text=text):
                result = classify_structured_source({"constraints": [text]})
                self.assertEqual(result["decision"], "SECRET_BLOCKED", result)
        for text in ("The password field is optional.",
                     "Do not log the password value.",
                     "client_secret is read from the environment."):
            with self.subTest(text=text):
                result = classify_structured_source({"constraints": [text]})
                self.assertEqual(result["decision"], "SAFE", result)

    def test_write_switch_keywords_are_all_preserved(self):
        result = classify_structured_source(
            {"constraints": [{"token": None}, {"api_key": None}]})
        self.assertEqual(result["decision"], "SECRET_BLOCKED", result)

    def test_diagnostic_still_never_echoes_the_literal(self):
        literal = "password = hunter2"
        result = self._classify(literal)
        self.assertEqual(result["decision"], "SECRET_BLOCKED")
        self.assertNotIn("hunter2", json.dumps(result))


class R6HiddenRoomAggregateScope(unittest.TestCase):
    """IR-C1-F05：跨项目隐藏聚合不受现有合同支持，计数只在本项目范围内成立。"""

    CALLER = "project:alpha"
    FOREIGN = "project:other-alpha"

    def _block(self, rooms, scope=("ROOM-VISIBLE", "ROOM-GLOBAL")):
        engine = RecallEngine.__new__(RecallEngine)   # 只测 _scope_block
        request = {"budget": 8000, "include_history": False,
                   "include_provenance": False}

        class _Canon:
            def rooms(self):
                return rooms

        return engine._scope_block(_Canon(), set(scope), request, self.CALLER)

    @staticmethod
    def _room(room_id, project_id, status="CLOSED", discoverable=False,
              title="T", room_type="PROJECT"):
        return {"room_id": room_id, "status": status, "room_type": room_type,
                "project_id": project_id, "title": title,
                "catalog_discoverable": discoverable, "summary_readable": False}

    def test_canonical_rooms_are_not_project_scoped(self):
        """事实纠正：`CanonicalSession.rooms()` 返回全体 ROOM，没有项目过滤。"""
        import tempfile
        with tempfile.TemporaryDirectory(prefix="emh-c2-r6-") as tmp:
            canonical, world = _world(tmp, "scope")
            try:
                with CanonicalSession(str(canonical)) as session:
                    projects = {room.get("project_id") for room in session.rooms()}
                self.assertGreater(len(projects), 1,
                                   "canon.rooms() 事实上含多个项目")
            finally:
                _close(world)

        block = self._block([self._room("ROOM-MINE", self.CALLER),
                             self._room("ROOM-FOREIGN", self.FOREIGN)])
        self.assertEqual(block["hidden_room_count"], 1)
        self.assertNotIn("ROOM-FOREIGN", json.dumps(block, ensure_ascii=False))

    def test_foreign_hidden_room_does_not_change_the_caller_count(self):
        mine_only = self._block([self._room("ROOM-MINE", self.CALLER)])
        with_foreign = self._block([
            self._room("ROOM-MINE", self.CALLER),
            self._room("ROOM-FOREIGN", self.FOREIGN, title="FOREIGN SECRET"),
        ])
        self.assertEqual(mine_only["hidden_room_count"], 1)
        self.assertEqual(with_foreign["hidden_room_count"], 1)
        blob = json.dumps(with_foreign, ensure_ascii=False)
        self.assertNotIn("ROOM-FOREIGN", blob)
        self.assertNotIn("FOREIGN SECRET", blob)

    def test_global_hidden_room_counts_and_response_keys_are_stable(self):
        block = self._block([
            self._room("ROOM-MINE", self.CALLER),
            self._room("ROOM-GLOBALHIDDEN", None, title="GLOBAL HIDDEN",
                       room_type="GLOBAL"),
        ])
        self.assertEqual(block["hidden_room_count"], 2)
        self.assertEqual(
            set(block),
            {"room_ids", "rooms", "discoverable_closed_rooms", "hidden_room_count",
             "budget", "include_history", "include_provenance"})


if __name__ == "__main__":
    unittest.main()
