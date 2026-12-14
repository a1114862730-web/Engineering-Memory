"""A shard can be rendered in bounded batches without changing a single byte."""
import json
import tempfile
from contextlib import closing
import unittest
from unittest.mock import patch

from runtime import readmodel_v2_sharded as rm
from runtime.jcs import canonical_json


class BatchRender(unittest.TestCase):
    def make_builder(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        projection = self.enterContext(closing(rm.SQLiteProjection(root)))
        return rm.ReadModelBuilderV2(projection, output_dir=root)

    def test_sections_and_canonical_bytes_agree_for_all_types(self):
        b = self.make_builder()
        for kind in rm.ENTITY_TYPE_ORDER:
            with self.subTest(kind=kind):
                records = []
                for i in range(131):
                    records.append(dict(entity_id="%04d" % i,
                        eligibility={"status": ("ELIGIBLE", "DISPUTED", "other")[i % 3]},
                        publish_status="EMITTED" if i % 5 else "BLOCKED",
                        fields={"freshness_status": "STALE", "text": '中文🗂 "entries":[]',
                                "status": ("ACTIVE", "OPEN", "CANDIDATE", "SUPERSEDED")[i % 4]}))
                doc = dict(readmodel_schema_version=rm.READMODEL_V2_SCHEMA_VERSION, room_id="r",
                           entity_type=kind, shard_id="06", shard_count=64,
                           default_scope=False, explicit_scope_required=True,
                           sections=b._sections(kind, records), entries=records)
                batches = []
                old = b._sections

                def capture(kind, values):
                    batches.append(len(values))
                    return old(kind, values)

                with patch.object(b, "_sections", side_effect=capture):
                    result = b._shard_text("r", kind, 6, False, iter(records))
                self.assertEqual(result, canonical_json(doc) + "\n")
                self.assertEqual(json.loads(result), doc)
                self.assertLessEqual(max(batches), 64)
                self.assertEqual(sum(batches), 131)

    def test_reject_duplicate_or_disordered_id_across_batches(self):
        b = self.make_builder()
        for last in ("0063", "0002"):
            records = [dict(entity_id="%04d" % i) for i in range(64)] + [dict(entity_id=last)]
            with self.assertRaises(rm.BuildInvalidError):
                b._shard_text("r", "MEMORY", 1, True, iter(records))

    def test_batching_does_not_suppress_output_scans(self):
        from test_public_readmodel_cost import ReadModelCostTests
        fixture = ReadModelCostTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        builder = fixture.builder
        old = builder._shard_text

        def inject(*args):
            data = json.loads(old(*args))
            data["entries"][-1]["unexpected"] = 'password="' + "x"*40 + '"'
            return canonical_json(data) + "\n"

        with patch.object(builder, "_shard_text", side_effect=inject):
            with self.assertRaises(rm.BuildInvalidError):
                builder.build(commit=False)
