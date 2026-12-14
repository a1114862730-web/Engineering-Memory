"""Exercise public query options against a disposable journal and its real projection."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch


source = Path(__file__).resolve().parents[1]
if (source / "console" / "emh.py").is_file() and "--installed" not in sys.argv:
    sys.path[:0] = [str(source / "console"), str(source)]

import emh
from console_runtime import setup
from console_runtime.canonical import CanonicalProjectionStaleError
from console_runtime.paths import ResolvedEmhRoots
from ingestion.projection_restore import measure_restore, restore_enabled
from runtime.engine import JournalEngine
from runtime.journal import JournalError
from runtime.schema_gate import ENTITY_SCHEMA_FILES, SchemaGate, _bind_leaf_properties
from runtime.sqlite_projection import DEFAULT_DB_FILENAME


class PublicSchemaReplay(unittest.TestCase):
    def test_prebound_fields_agree_with_original_draft_validators(self):
        from jsonschema import Draft202012Validator

        gate = SchemaGate()
        count = 0
        for kind, filename in ENTITY_SCHEMA_FILES.items():
            doc = json.loads((gate.schema_dir / filename).read_bytes())
            actual = gate._validators[kind].schema
            self.assertEqual(doc.keys(), actual.keys())
            for key in doc.keys() - {"properties"}:
                self.assertEqual(doc[key], actual[key])
            self.assertEqual(doc["properties"].keys(), actual["properties"].keys())
            for field, before in doc["properties"].items():
                after = actual["properties"][field]
                if before == after:
                    continue
                count += 1
                self.assertIn("$ref", before)
                validators = [Draft202012Validator(
                    {"$id": doc["$id"], "properties": {field: rule}}, registry=gate._registry)
                    for rule in (before, after)]
                for value in (None, True, 0, [], {}, "", "x", "ROOM-" + "0" * 26,
                              "2026-01-01T00:00:00Z", "测试", *after.get("enum", [])):
                    with self.subTest(kind=kind, field=field, value=value):
                        outcomes = [[(tuple(e.path), e.message) for e in v.iter_errors({field: value})]
                                    for v in validators]
                        self.assertEqual(*outcomes)
        self.assertGreater(count, 0)

    def test_refs_with_sibling_constraints_and_nested_scope_keep_the_resolver(self):
        gate = SchemaGate()
        doc = {"$id": "sample.schema.json", "properties": {
            "short": {"$ref": "common.schema.json#/$defs/nonEmptyString", "maxLength": 3},
            "date": {"$ref": "common.schema.json#/$defs/nullableTimeValue"},
            "digest": {"$ref": "common.schema.json#/$defs/entityDigest"},
        }}
        self.assertEqual(_bind_leaf_properties(doc, gate._registry), doc)


class PublicRestore(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.roots = ResolvedEmhRoots.resolve(state_root=root / "state",
                                             install_root=root / "install",
                                             resource_root=root / "resource")
        self.canonical = self.roots.canonical_root
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("EMH_")}
        env.update(HOME=str(root), USERPROFILE=str(root), XDG_CONFIG_HOME=str(root),
                   LOCALAPPDATA=str(root), APPDATA=str(root),
                   EMH_CANONICAL_ROOT=str(self.canonical), EMH_RUN_DIR=str(self.roots.run_root))
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.project = "project:restorecheck"
        seed = setup._create_canonical_genesis(self.roots, self.project, "LOCAL_OWNER")
        self.room = seed["room_id"]
        setup._ensure_derived(self.roots)

    def publish_fixture_proof(self):
        # Generate the pre-existing 0.2 proof format only in this private fixture.
        with closing(JournalEngine(str(self.canonical))) as engine:
            engine.open()
            engine.publish_state_commitment()
            engine.create_checkpoint()
        setup._ensure_derived(self.roots)

    def query(self, args):
        out = StringIO()
        with redirect_stdout(out), measure_restore() as opens:
            self.assertEqual(emh.main(args), 0)
        self.assertFalse(restore_enabled())
        self.assertEqual(len(opens), 1)
        self.assertIn(self.room, out.getvalue())
        return out.getvalue(), opens[0]

    def compare_queries(self, expected_path):
        journal = self.canonical / "events.jsonl"
        before = journal.read_bytes()
        for args in (["search", "restorecheck"], ["context", "restorecheck", "--project", self.project]):
            with self.subTest(command=args[0]):
                baseline, full = self.query(args)
                output, fast = self.query([*args, "--projection-restore"])
                self.assertEqual(output, baseline)
                self.assertEqual(full["path"], "FULL_REPLAY")
                self.assertGreater(full["replay_executed"], 0)
                self.assertEqual(fast["path"], expected_path)
                if expected_path == "DIRECT_RESTORE":
                    self.assertEqual(fast["replay_executed"], 0)
                else:
                    self.assertEqual(fast["fallback_reason"], "JOURNAL_STATE_COMMITMENT_MISSING")
                    self.assertEqual(fast["replay_executed"], full["replay_executed"])
                self.assertEqual(journal.read_bytes(), before)

    def test_unproved_journal_uses_full_replay(self):
        self.compare_queries("FULL_REPLAY")

    def test_checkpoint_bound_projection_answers_identically(self):
        self.publish_fixture_proof()
        self.compare_queries("DIRECT_RESTORE")

    def test_rejected_projection_preserves_the_current_context_read_gate(self):
        self.publish_fixture_proof()
        with closing(sqlite3.connect(self.canonical / DEFAULT_DB_FILENAME)) as db:
            db.execute("DELETE FROM canonical_entities WHERE entity_id=?", (self.room,))
            db.commit()
        with measure_restore() as opens, self.assertRaises(CanonicalProjectionStaleError):
            emh.main(["context", "restorecheck", "--project", self.project, "--projection-restore"])
        self.assertEqual(opens[-1]["path"], "FULL_REPLAY")
        self.assertGreater(opens[-1]["replay_executed"], 0)
        self.assertFalse(restore_enabled())

    def test_invalid_journal_fails_closed_even_with_a_projection(self):
        self.publish_fixture_proof()
        journal = self.canonical / "events.jsonl"
        content = journal.read_bytes()
        self.assertIn(b"restorecheck", content)
        journal.write_bytes(content.replace(b"restorecheck", b"alteredcheck"))
        for flag in ([], ["--projection-restore"]):
            with self.subTest(flag=flag), self.assertRaises(JournalError), redirect_stdout(StringIO()):
                emh.main(["search", "restorecheck", *flag])

    def test_standalone_gateway_forwards_explicit_opt_in(self):
        for flag in ([], ["--projection-restore"]):
            with self.subTest(flag=flag), patch("console_runtime.mcp_server.main") as serve:
                self.assertEqual(emh.main(["mcp-serve", "--state-root", str(self.roots.state_root),
                                           "--install-root", str(self.roots.install_root),
                                           "--resource-root", str(self.roots.resource_root), *flag]), 0)
                self.assertEqual("--projection-restore" in serve.call_args.args[0], bool(flag))
                self.assertEqual(serve.call_args.kwargs["root_routes"], self.roots)


if __name__ == "__main__":
    if "--installed" in sys.argv:
        sys.argv.remove("--installed")
    unittest.main()
