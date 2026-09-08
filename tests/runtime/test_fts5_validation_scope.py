"""Freshness attacks against the closed, operation-local discovery snapshots."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading
from unittest.mock import patch

from tests.runtime.test_fts5_discovery import FtsBase, make_memory
from runtime.fts5_discovery import (
    Fts5DiscoveryIndex, FtsIndexNotReadyError, FtsQueryError,
    FTS_HEALTH_UNAVAILABLE, FTS_HEALTH_REBUILD_REQUIRED,
)
from runtime.readmodel_builder import ReadModelBuilder, BuildNotPublishableError
from runtime.sqlite_projection import SQLiteProjection


class ValidationScopeTests(FtsBase):
    def setUp(self):
        super().setUp()
        events, checkpoint = self.build_corpus()
        self.proj.rebuild(events, checkpoint)
        self._fts = Fts5DiscoveryIndex(str(self.data_dir), projection=self.proj)
        self.index = self._fts
        self.index.rebuild()
        self.queries = ["审批规则", "工程记忆", "sandbox", "MEM-", "missing query"]

    def mutate(self, path, sql):
        writer = sqlite3.connect(path)
        try:
            writer.execute(sql)
            writer.commit()
        finally:
            writer.close()

    def test_same_operation_reuses_one_validation_and_preserves_ranking(self):
        expected = [self.index.search(q) for q in self.queries]
        before = self.projection_snapshot()
        with patch.object(self.index, "health", wraps=self.index.health) as health:
            actual = self.index.search_many(self.queries)
            self.assertEqual(health.call_count, 1)
        self.assertEqual(expected, actual)
        self.assertEqual(before, self.projection_snapshot())
        for conn in (self.index._conn, self.proj._conn):
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 0)

    def test_new_request_same_revision_and_independent_search_revalidate(self):
        with patch.object(self.index, "health", wraps=self.index.health) as health:
            a = self.index.search_many(self.queries)
            b = self.index.search_many(self.queries)
            self.index.search(self.queries[0])
            self.assertEqual(health.call_count, 3)
            self.assertEqual(a, b)

    def test_revision_change_between_operations(self):
        first = self.index.search_many(["new validation memory"])
        memory = make_memory(room_id=self.ids["room_alpha"], claim="new validation memory")
        self.proj.apply_event(self.append("MEMORY", memory))
        self.bind_checkpoint()
        self.index.sync()
        second = self.index.search_many(["new validation memory"])
        self.assertNotEqual(first[0]["index_state"]["source_canonical_revision"],
                            second[0]["index_state"]["source_canonical_revision"])
        self.assertIn(memory["memory_id"], [c["entity_id"] for c in second[0]["candidates"]])

    def test_fts_artifact_corruption_same_canonical_revision_is_detected(self):
        self.index.search_many(self.queries)
        revision = self.eng.canonical_revision()
        self.mutate(self.index.db_path,
                    "UPDATE search_documents SET source_entity_digest='" + "f" * 64 + "'")
        self.assertEqual(revision, self.eng.canonical_revision())
        with self.assertRaises(FtsIndexNotReadyError):
            self.index.search_many(self.queries)
        with self.assertRaises(FtsIndexNotReadyError):
            self.index.search(self.queries[0])

    def test_projection_corruption_between_independent_operations(self):
        self.index.search_many(self.queries)
        self.mutate(self.proj.db_path, "UPDATE canonical_entities SET canonical_json='{}'")
        with self.assertRaises(FtsIndexNotReadyError):
            self.index.search_many(self.queries)

    def test_failed_first_health_stops_batch_and_never_publishes_proof(self):
        for status in (FTS_HEALTH_UNAVAILABLE, FTS_HEALTH_REBUILD_REQUIRED):
            with self.subTest(status=status):
                with patch.object(self.index, "health", return_value=status) as health:
                    with patch.object(self.index, "_room_context") as query_body:
                        with self.assertRaises(FtsIndexNotReadyError):
                            self.index.search_many(self.queries)
                        self.assertEqual(health.call_count, 1)
                        query_body.assert_not_called()
                self.assertFalse(self.index._conn.in_transaction)
                self.assertFalse(self.proj._conn.in_transaction)
        with patch.object(self.index, "health", wraps=self.index.health) as health:
            self.index.search_many(self.queries)
            self.assertEqual(health.call_count, 1)

    def test_lagging_and_empty_keep_existing_semantics(self):
        self.mutate(self.index.db_path,
                    "UPDATE fts_index_metadata SET source_projection_state_digest='" + "f" * 64 + "'")
        self.assertEqual(self.index.search_many(self.queries),
                         [self.index.search(q) for q in self.queries])
        self.index.discard()
        self.index.create()
        self.assertEqual(self.index.search_many(self.queries),
                         [self.index.search(q) for q in self.queries])

    def test_invalid_input_and_query_exception_release_owned_transactions(self):
        with self.assertRaises(FtsQueryError):
            self.index.search_many([None])
        with self.assertRaises(FtsQueryError):
            self.index.search_many(self.queries, limit=0)
        self.assertFalse(self.index._conn.in_transaction)
        self.assertFalse(self.proj._conn.in_transaction)
        self.index.search_many(self.queries)

    def test_caller_transaction_is_never_borrowed_or_rolled_back(self):
        self.proj._conn.execute("BEGIN")
        try:
            with self.assertRaises(FtsIndexNotReadyError):
                self.index.search_many(self.queries)
            self.assertTrue(self.proj._conn.in_transaction)
        finally:
            self.proj._conn.rollback()

    def test_two_concurrent_requests_have_distinct_validations_and_connections(self):
        barrier = threading.Barrier(2)
        seen = []
        lock = threading.Lock()
        original = Fts5DiscoveryIndex.health
        def health(index):
            with lock:
                seen.append((index, index._conn, index._projection._conn))
            barrier.wait(timeout=10)
            return original(index)
        def request():
            proj = SQLiteProjection(str(self.data_dir))
            index = Fts5DiscoveryIndex(str(self.data_dir), projection=proj)
            try:
                return index.search_many(self.queries)
            finally:
                index.close()
                proj.close()
        with patch.object(Fts5DiscoveryIndex, "health", health):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(request) for _ in range(2)]
                results = [f.result(timeout=20) for f in futures]
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(a is not b for a, b in zip(seen[0], seen[1])))

    def test_concurrent_projection_writer_rejects_whole_operation(self):
        original = self.index._search_validated
        calls = []
        def search(*args):
            result = original(*args)
            if not calls:
                self.mutate(self.proj.db_path, "UPDATE canonical_entities SET canonical_json='{}'")
            calls.append(result)
            return result
        with patch.object(self.index, "_search_validated", search):
            with self.assertRaisesRegex(FtsIndexNotReadyError, "state changed"):
                self.index.search_many(self.queries)
        with self.assertRaises(FtsIndexNotReadyError):
            self.index.search_many(self.queries)

    def test_concurrent_fts_republication_same_revision_rejects_old_proof(self):
        expected = [self.index.search(q) for q in self.queries]
        other = self.make_index()
        original = self.index._search_validated
        calls = []
        def search(*args):
            result = original(*args)
            if not calls:
                other.rebuild()
            calls.append(result)
            return result
        try:
            with patch.object(self.index, "_search_validated", search):
                with self.assertRaisesRegex(FtsIndexNotReadyError, "state changed"):
                    self.index.search_many(self.queries)
        finally:
            other.close()
            other._projection.close()
        self.assertEqual(expected, self.index.search_many(self.queries))

    def test_publication_during_validation_is_not_accepted_as_a_stable_proof(self):
        original = self.index.health
        def health():
            result = original()
            self.mutate(self.index.db_path,
                        "UPDATE fts_index_metadata SET updated_at='concurrent publication'")
            return result
        with patch.object(self.index, "health", health):
            with self.assertRaisesRegex(FtsIndexNotReadyError, "state changed"):
                self.index.search_many(self.queries)

    def test_local_write_is_prevented_and_prior_query_only_setting_is_restored(self):
        self.proj._conn.execute("PRAGMA query_only=ON")
        original = self.index._search_validated
        def search(*args):
            original(*args)
            self.index._conn.execute("DELETE FROM search_documents")
        with patch.object(self.index, "_search_validated", search):
            with self.assertRaises(sqlite3.OperationalError):
                self.index.search_many(self.queries)
        self.assertEqual(self.proj._conn.execute("PRAGMA query_only").fetchone()[0], 1)
        self.assertEqual(self.index._conn.execute("PRAGMA query_only").fetchone()[0], 0)
        self.assertFalse(self.proj._conn.in_transaction)
        self.assertFalse(self.index._conn.in_transaction)

    def test_file_replacement_identity_is_not_a_revision_string(self):
        original = self.index._search_snapshot_identity
        calls = []
        def identity(conn, path):
            value = original(conn, path)
            calls.append(value)
            # Portable injection at the OS identity boundary; Windows may prohibit
            # physically replacing an open SQLite file. Real SQL writers tested above.
            return value if len(calls) <= 2 else (value[0], value[1] + 1) + value[2:]
        with patch.object(self.index, "_search_snapshot_identity", identity):
            with self.assertRaisesRegex(FtsIndexNotReadyError, "state changed"):
                self.index.search_many(self.queries)

    def test_readmodel_second_verify_detects_change_after_first_health(self):
        original = self.proj.health
        def health():
            result = original()
            self.mutate(self.proj.db_path, "UPDATE canonical_entities SET canonical_json='{}'")
            return result
        with patch.object(self.proj, "health", health):
            with patch.object(self.proj, "verify", wraps=self.proj.verify) as verify:
                with self.assertRaisesRegex(BuildNotPublishableError, "verify"):
                    ReadModelBuilder(self.proj)._assert_publishable()
                self.assertEqual(verify.call_count, 2)
