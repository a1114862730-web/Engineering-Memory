"""Package-2 generic/git/handoff/batch/synthesis contract tests."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ingestion.adapters.contract import (AdapterError, AdapterResult,
                                         ERR_HISTORY_RANGE_EXCEEDED,
                                         ERR_OVERSIZE_SOURCE,
                                         ERR_REPOSITORY_MISMATCH,
                                         ERR_UNSUPPORTED_SOURCE_ENCODING)
from ingestion.adapters.git_file import GitFileAdapter
from ingestion.adapters.local_file import LocalFileAdapter
from ingestion.batch import (MaterialBatchDriver, MaterialBatchError,
                             bounded_directory, load_manifest)
from ingestion.envelope import source_bytes_sha256
from ingestion.receipt import load_receipt, write_receipt
from ingestion.synthesis import MemorySynthesizer, SynthesisError


def _git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          shell=False, timeout=30)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr.decode("utf-8", errors="replace"))
    return proc.stdout.decode("utf-8", errors="replace").strip()


def _repo(root):
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Material Tester")
    _git(repo, "config", "user.email", "material@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "state.txt").write_text("state=one\n", encoding="utf-8")
    _git(repo, "add", "state.txt")
    _git(repo, "commit", "-q", "-m", "state one")
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "state.txt").write_text("state=two\n", encoding="utf-8")
    _git(repo, "add", "state.txt")
    _git(repo, "commit", "-q", "-m", "state two")
    second = _git(repo, "rev-parse", "HEAD")
    (repo / "notes.md").write_text("# Notes\nverified\n", encoding="utf-8")
    _git(repo, "add", "notes.md")
    _git(repo, "commit", "-q", "-m", "add notes")
    third = _git(repo, "rev-parse", "HEAD")
    return repo, first, second, third


class TestMaterialIntake(unittest.TestCase):

    def test_generic_material_utf8_size_hash_and_inline(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "handoff.md"
            path.write_text("# Current State\nready\n", encoding="utf-8")
            result = LocalFileAdapter().read_source(
                path, source_type="CHAT_RECORD", requested_room_id="ROOM-X")
            self.assertEqual(result.source_type, "CHAT_RECORD")
            self.assertEqual(result.exact_source_bytes, path.read_bytes())
            self.assertEqual(len(result.source_content_hash), 64)
            self.assertEqual(result.to_envelope()["source_content_hash"],
                             result.source_content_hash)

            invalid = root / "invalid.txt"
            invalid.write_bytes(b"\xff\xfe")
            with self.assertRaises(AdapterError) as ctx:
                LocalFileAdapter().read_source(invalid)
            self.assertEqual(ctx.exception.code,
                             ERR_UNSUPPORTED_SOURCE_ENCODING)
            with self.assertRaises(AdapterError) as ctx:
                LocalFileAdapter().read_inline(
                    b"x" * 9, source_ref="chat://bounded",
                    max_source_bytes=8)
            self.assertEqual(ctx.exception.code, ERR_OVERSIZE_SOURCE)

    def test_manifest_directory_batch_partial_fail_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            material_dir = root / "materials"
            material_dir.mkdir()
            (material_dir / "a.md").write_text("alpha", encoding="utf-8")
            (material_dir / "b.txt").write_text("alpha", encoding="utf-8")
            (material_dir / "skip.bin").write_bytes(b"ignored")
            items = bounded_directory(material_dir)
            self.assertEqual([Path(item["path"]).name for item in items],
                             ["a.md", "b.txt"])

            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"items": [
                {"kind": "file", "path": "materials/a.md"},
                {"kind": "file", "path": "missing.md"},
                {"kind": "file", "path": "materials/b.txt"},
            ]}), encoding="utf-8")
            specs = load_manifest(manifest)
            report = MaterialBatchDriver().acquire(
                specs, requested_room_id="ROOM-X")
            public = MaterialBatchDriver.public_report(report)
            self.assertEqual(public["accepted_count"], 2)
            self.assertEqual(public["failed_count"], 1)
            self.assertEqual(public["duplicate_count"], 1)
            self.assertEqual([item["status"] for item in public["items"]], [
                "ACQUIRED", "FAILED", "ACQUIRED"])
            self.assertEqual(public["items"][2]["content_duplicate_of"], 0)
            replay = MaterialBatchDriver.public_report(
                MaterialBatchDriver().acquire(
                    specs, requested_room_id="ROOM-X"))
            self.assertEqual(public, replay)
            with self.assertRaises(MaterialBatchError):
                bounded_directory(root / "missing")

    def test_bounded_directory_skips_symlink_file_and_directory(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bounded = root / "bounded"
            nested = bounded / "nested"
            outside = root / "outside"
            nested.mkdir(parents=True)
            outside.mkdir()
            (bounded / "normal.md").write_text("normal", encoding="utf-8")
            (nested / "nested.txt").write_text("nested", encoding="utf-8")
            outside_file = outside / "leak.txt"
            outside_file.write_text("outside file", encoding="utf-8")
            (outside / "leak.json").write_text("{}", encoding="utf-8")
            os.symlink(outside_file, bounded / "file-link.txt")
            os.symlink(outside, bounded / "dir-link", target_is_directory=True)

            items = bounded_directory(bounded, recursive=True)
            relative = [Path(item["path"]).relative_to(bounded).as_posix()
                        for item in items]
            self.assertEqual(relative, ["nested/nested.txt", "normal.md"])
            rendered = json.dumps(items, ensure_ascii=False)
            self.assertNotIn(str(outside_file), rendered)
            self.assertNotIn(str(outside / "leak.json"), rendered)

    @unittest.skipUnless(os.name == "nt", "Windows junction contract")
    def test_bounded_directory_does_not_descend_windows_junction(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bounded = root / "bounded"
            outside = root / "outside"
            bounded.mkdir()
            outside.mkdir()
            (bounded / "normal.md").write_text("normal", encoding="utf-8")
            (outside / "leak.json").write_text("{}", encoding="utf-8")
            junction = bounded / "junction"
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False)
            self.assertEqual(proc.returncode, 0,
                             proc.stderr.decode("utf-8", errors="replace"))
            items = bounded_directory(bounded, recursive=True)
            self.assertEqual([Path(item["path"]).name for item in items],
                             ["normal.md"])
            self.assertNotIn(str(outside / "leak.json"),
                             json.dumps(items, ensure_ascii=False))

    def test_git_commit_history_and_attribution(self):
        with tempfile.TemporaryDirectory() as td:
            repo, first, second, third = _repo(Path(td))
            adapter = GitFileAdapter()
            commit = adapter.read_commit(
                repo, second, requested_room_id="ROOM-X")
            payload = json.loads(commit.exact_source_bytes)
            self.assertEqual(commit.source_revision, second)
            self.assertEqual(payload["commit"]["commit_sha"], second)
            self.assertEqual(payload["commit"]["changed_files"], [
                {"path": "state.txt", "status": "M"}])
            self.assertIn("-state=one", payload["commit"]["patch"])
            self.assertIn("+state=two", payload["commit"]["patch"])

            history = adapter.read_history(
                repo, start_revision=first, end_revision=third,
                max_commits=2, requested_room_id="ROOM-X")
            history_payload = json.loads(history.exact_source_bytes)
            self.assertEqual(
                [item["commit_sha"] for item in history_payload["commits"]],
                [second, third])
            self.assertEqual(history_payload["head_facts"]["head_sha"], third)
            self.assertEqual(history_payload["head_facts"]["branch"], "main")
            with self.assertRaises(AdapterError) as ctx:
                adapter.read_history(
                    repo, start_revision=first, end_revision=third,
                    max_commits=1)
            self.assertEqual(ctx.exception.code, ERR_HISTORY_RANGE_EXCEEDED)
            with self.assertRaises(AdapterError) as ctx:
                adapter.read_commit(
                    repo, third,
                    expected_repository_identity="different-repository")
            self.assertEqual(ctx.exception.code, ERR_REPOSITORY_MISMATCH)
            with self.assertRaises(AdapterError):
                adapter.read_commit(repo, "not-a-ref")

    def test_handoff_synthesis_complete_partial_conflict_and_superseded(self):
        adapter = LocalFileAdapter()
        complete = adapter.read_inline(
            json.dumps({
                "current_state": "tests=green",
                "completed": ["material intake"],
                "why": "task card requires post-hoc mainline",
                "evidence_refs": ["git:abc"],
                "superseded": ["runtime capture mainline"],
                "next_route": "independent review",
            }), source_ref="chat://handoff/complete")
        partial = adapter.read_inline(
            "# Completed\n- documentation aligned\n",
            source_ref="chat://handoff/partial")
        result = MemorySynthesizer().synthesize([complete, partial])
        self.assertIn("Current state: tests=green", result.claim)
        self.assertIn(
            "Superseded references: runtime capture mainline", result.claim)
        self.assertFalse(result.metadata["causality_inferred"])
        self.assertTrue(any(item["field"] == "completed"
                            for item in result.metadata["conflicts"]))

        conflicting = adapter.read_inline(
            json.dumps({"current_state": "tests=red",
                        "next_route": "stop"}),
            source_ref="chat://handoff/conflict")
        conflict = MemorySynthesizer().synthesize([complete, conflicting])
        self.assertIn("Current state: EVIDENCE_GAP", conflict.claim)
        self.assertTrue(any(item["field"] == "current_state"
                            for item in conflict.metadata["conflicts"]))
        self.assertIn("conflicting_current_state",
                      conflict.metadata["evidence_gaps"])

    def test_same_content_retains_all_provenance_without_duplicate_statement(self):
        adapter = LocalFileAdapter()
        first = adapter.read_inline(
            '{"current_state":"ready"}', source_ref="chat://source/a")
        second = adapter.read_inline(
            '{"current_state":"ready"}', source_ref="chat://source/b")
        result = MemorySynthesizer().synthesize([first, second])
        self.assertEqual(len(result.metadata["sources"]), 2)
        self.assertEqual({item["source_ref"] for item in result.metadata["sources"]},
                         {"chat://source/a", "chat://source/b"})
        self.assertEqual(result.claim.count("Current state: ready"), 1)
        single = MemorySynthesizer().synthesize([first])
        self.assertNotEqual(result.material_set_digest,
                            single.material_set_digest)

    def test_conflicts_are_structured_and_prose_colon_is_not_assignment(self):
        adapter = LocalFileAdapter()
        first = adapter.read_inline(json.dumps({
            "decisions": ["keep A", "defer B"],
            "assignments": {"owner": "team-a"},
        }), source_ref="chat://structured/a")
        second = adapter.read_inline(json.dumps({
            "decisions": ["keep C", "defer D"],
            "assignments": {"owner": "team-b"},
        }), source_ref="chat://structured/b")
        prose = adapter.read_inline(
            "Ordinary prose: this colon is descriptive, not an assignment.",
            source_ref="chat://prose")
        result = MemorySynthesizer().synthesize([first, second, prose])
        decision = next(item for item in result.metadata["conflicts"]
                        if item["field"] == "decisions")
        self.assertTrue(all(isinstance(item["value"], list)
                            for item in decision["alternatives"]))
        self.assertTrue(all(item["provenance"]
                            for item in decision["alternatives"]))
        self.assertTrue(any(item["field"] == "assignment:owner"
                            for item in result.metadata["conflicts"]))
        self.assertFalse(any("ordinary prose" in item["field"].lower()
                             for item in result.metadata["conflicts"]))

    def test_direct_synthesizer_invalid_utf8_is_structured_failure(self):
        raw = b"\xff\xfe"
        invalid = AdapterResult(
            adapter_id="local-file-adapter-v1", adapter_version="0.1.0",
            source_type="DOCUMENT", source_ref="file://invalid",
            source_revision=None, exact_source_bytes=raw,
            source_content_hash=source_bytes_sha256(raw))
        with self.assertRaises(SynthesisError) as ctx:
            MemorySynthesizer().synthesize([invalid])
        self.assertEqual(str(ctx.exception), "UNSUPPORTED_SOURCE_ENCODING")

    def test_receipt_atomic_replace_and_failure_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            first = {"ingestion_id": "ING-ATOMIC", "status": "FIRST"}
            second = {"ingestion_id": "ING-ATOMIC", "status": "SECOND"}
            path = Path(write_receipt(td, "ING-ATOMIC", first))
            self.assertEqual(load_receipt(td, "ING-ATOMIC"), first)
            with mock.patch("ingestion.receipt.os.replace",
                            side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    write_receipt(td, "ING-ATOMIC", second)
            self.assertEqual(load_receipt(td, "ING-ATOMIC"), first)
            self.assertEqual(list(path.parent.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
