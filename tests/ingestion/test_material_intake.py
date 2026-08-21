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
from ingestion.synthesis import (MAX_SYNTHESIS_CLAIM_CHARS, MemorySynthesizer,
                                 SynthesisError)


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
        self.assertIn("material intake", result.claim)
        self.assertIn("documentation aligned", result.claim)
        self.assertFalse(any(item["field"] == "completed"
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

    def test_large_input_is_bounded_priority_preserving_and_deterministic(self):
        adapter = LocalFileAdapter()
        current = adapter.read_inline(json.dumps({
            "current_goal": "GOAL-REAL-SCALE",
            "current_state": "implementation-ready",
            "completed": ["bounded intake verified"],
            "unresolved": ["independent delta review"],
            "next_route": "prepare candidate",
            "constraints": ["no canonical write without approval"],
            "decisions": ["retain complete provenance"],
        }), source_ref="chat://priority/current")
        historical = adapter.read_inline(
            "# Current State\nimplementation-ready\n"
            "# Historical\n" +
            "\n".join("legacy-state-%05d" % index
                      for index in range(5000)),
            source_ref="doc://priority/history")
        background = adapter.read_inline(
            "# Product background\n" +
            "\n".join("background-context-%05d" % index
                      for index in range(5000)),
            source_ref="doc://priority/background")
        git_history = adapter.read_inline(json.dumps({
            "material_contract_version": "EMH_GIT_MATERIAL_V1",
            "material_kind": "GIT_HISTORY",
            "repository_identity": "repo-stable-id",
            "head_facts": {"head_sha": "a" * 40, "branch": "main"},
            "commits": [{"commit_sha": "%040d" % index,
                         "message": "history " + ("x" * 1000)}
                        for index in range(50)],
        }), source_ref="git://priority/history", source_type="GIT_COMMIT")

        materials = [current, historical, background, git_history]
        result = MemorySynthesizer().synthesize(materials)
        replay = MemorySynthesizer().synthesize(list(reversed(materials)))
        larger_background = adapter.read_inline(
            "# Product background\n" +
            "\n".join("background-context-%05d" % index
                      for index in range(10000)),
            source_ref="doc://priority/background")
        larger = MemorySynthesizer().synthesize(
            [current, historical, larger_background, git_history])

        self.assertEqual(MAX_SYNTHESIS_CLAIM_CHARS, 16000)
        self.assertLessEqual(len(result.claim), MAX_SYNTHESIS_CLAIM_CHARS)
        for expected in ("Current goal: GOAL-REAL-SCALE",
                         "Current state: implementation-ready",
                         "Unresolved: independent delta review",
                         "Next route: prepare candidate",
                         "Constraints: no canonical write without approval",
                         "Current Git facts: repository=repo-stable-id"):
            self.assertIn(expected, result.claim)
        self.assertNotIn("legacy-state-04999", result.claim)
        self.assertTrue(result.metadata["content_bounds"]["applied"])
        self.assertGreater(
            result.metadata["content_bounds"]["historical_sections_omitted"],
            0)
        self.assertEqual(len(result.metadata["sources"]), 4)
        self.assertEqual(result.claim, replay.claim)
        self.assertEqual(result.material_set_digest,
                         replay.material_set_digest)
        self.assertEqual(result.claim, larger.claim)
        self.assertNotEqual(result.material_set_digest,
                            larger.material_set_digest)

    def test_many_same_facts_dedupe_claim_keep_provenance_and_conflicts(self):
        adapter = LocalFileAdapter()
        repeated = [adapter.read_inline(
            '{"current_state":"corroborated-at-scale"}',
            source_ref="chat://corroboration/%03d" % index)
                    for index in range(64)]
        many = MemorySynthesizer().synthesize(repeated)
        single = MemorySynthesizer().synthesize(repeated[:1])
        current = many.metadata["statements"]["current_state"]
        self.assertEqual(many.claim.count(
            "Current state: corroborated-at-scale"), 1)
        self.assertEqual(many.claim, single.claim)
        self.assertEqual(len(many.metadata["sources"]), 64)
        self.assertEqual(len(current), 1)
        self.assertEqual(len(current[0]["provenance"]), 64)

        first = adapter.read_inline(json.dumps({
            "current_state": "alternative-a-" + ("A" * 5000),
        }), source_ref="chat://conflict/a")
        second = adapter.read_inline(json.dumps({
            "current_state": "alternative-b-" + ("B" * 5000),
        }), source_ref="chat://conflict/b")
        conflict = MemorySynthesizer().synthesize([first, second])
        self.assertIn("Current state: EVIDENCE_GAP", conflict.claim)
        structured = next(item for item in conflict.metadata["conflicts"]
                          if item["field"] == "current_state")
        self.assertEqual(len(structured["alternatives"]), 2)
        self.assertTrue(all("[OMITTED " in item["value"]
                            for item in structured["alternatives"]))
        self.assertLessEqual(len(conflict.claim),
                             MAX_SYNTHESIS_CLAIM_CHARS)

    def test_current_sections_survive_after_dated_and_history_headings(self):
        dated_sections = "".join(
            "# %d Delivery snapshot\narchived-delivery-%d\n" % (year, year)
            for year in range(2014, 2024))
        material = LocalFileAdapter().read_inline(
            dated_sections +
            "# Historical archive\narchived context\n"
            "# 永久安全边界\nno unapproved canonical write\n"
            "# 当前历史风险\nlegacy exposure remains bounded\n"
            "# 当前路线\nindependent semantic review\n"
            "# 当前稳定能力\nbounded synthesis\n"
            "# 历史遗留问题\nexternal validation remains\n",
            source_ref="chat://semantic/current-after-history",
            source_type="CHAT_RECORD")
        result = MemorySynthesizer().synthesize([material])
        for expected in (
                "Constraints:", "no unapproved canonical write",
                "legacy exposure remains bounded",
                "Next route: independent semantic review",
                "Completed: bounded synthesis",
                "Unresolved: external validation remains"):
            self.assertIn(expected, result.claim)
        self.assertNotIn("archived-delivery-", result.claim)
        self.assertNotIn("unresolved_not_explicit",
                         result.metadata["evidence_gaps"])

    def test_completion_heading_polarity_is_not_inverted(self):
        adapter = LocalFileAdapter()
        cases = (
            ("未完成能力", "capability-a", "Unresolved"),
            ("尚未完成", "capability-pending", "Unresolved"),
            ("已完成能力", "capability-b", "Completed"),
            ("完成能力", "capability-c", "Completed"),
        )
        for heading, value, expected_label in cases:
            with self.subTest(heading=heading):
                material = adapter.read_inline(
                    "# %s\n- %s\n" % (heading, value),
                    source_ref="chat://polarity/%s" % value,
                    source_type="CHAT_RECORD")
                result = MemorySynthesizer().synthesize([material])
                self.assertIn("%s: %s" % (expected_label, value),
                              result.claim)
                wrong_label = ("Completed" if expected_label == "Unresolved"
                               else "Unresolved")
                self.assertNotIn("%s: %s" % (wrong_label, value),
                                 result.claim)

    def test_mixed_completion_polarity_survives_dates_and_source_order(self):
        adapter = LocalFileAdapter()
        dated = "".join(
            "# %d Delivery snapshot\narchived-%d\n" % (year, year)
            for year in range(2014, 2024))
        missing = adapter.read_inline(
            dated + "# 未完成能力\n- missing-b\n",
            source_ref="chat://polarity/missing",
            source_type="CHAT_RECORD")
        finished = adapter.read_inline(
            "# 已完成能力\n- finished-a\n",
            source_ref="chat://polarity/finished",
            source_type="CHAT_RECORD")
        forward = MemorySynthesizer().synthesize([missing, finished])
        reverse = MemorySynthesizer().synthesize([finished, missing])
        self.assertEqual(forward.claim, reverse.claim)
        self.assertIn("Completed: finished-a", forward.claim)
        self.assertIn("Unresolved: missing-b", forward.claim)
        self.assertNotIn("Completed: missing-b", forward.claim)
        self.assertNotIn("Unresolved: finished-a", forward.claim)

    def test_newest_comparable_dated_snapshot_wins_in_either_order(self):
        adapter = LocalFileAdapter()
        ascending = adapter.read_inline(
            "# 2023 current_goal\nstale-goal\n"
            "# 2024 current_goal\ncurrent-goal\n",
            source_ref="chat://dated/ascending", source_type="CHAT_RECORD")
        descending = adapter.read_inline(
            "# 2024 current_goal\ncurrent-goal\n"
            "# 2023 current_goal\nstale-goal\n",
            source_ref="chat://dated/descending", source_type="CHAT_RECORD")
        first = MemorySynthesizer().synthesize([ascending])
        second = MemorySynthesizer().synthesize([descending])
        self.assertIn("Current goal: current-goal", first.claim)
        self.assertNotIn("stale-goal", first.claim)
        self.assertEqual(first.claim, second.claim)
        for result in (first, second):
            selections = result.metadata["content_bounds"][
                "dated_snapshot_selections"]
            self.assertEqual(selections[0]["selected_date"], "2024")
            self.assertEqual(selections[0]["omitted_older_sections"], 1)

    def test_unparseable_dated_snapshots_fail_closed_as_ambiguity(self):
        material = LocalFileAdapter().read_inline(
            "# 20xx current_goal\npossible-goal-a\n"
            "# 20?? current_goal\npossible-goal-b\n",
            source_ref="chat://dated/ambiguous", source_type="CHAT_RECORD")
        result = MemorySynthesizer().synthesize([material])
        self.assertIn("Current goal: EVIDENCE_GAP", result.claim)
        self.assertIn("current_goal", result.metadata["content_bounds"][
            "ambiguous_current_fields"])
        conflict = next(item for item in result.metadata["conflicts"]
                        if item["field"] == "current_goal")
        self.assertEqual({item["value"] for item in conflict["alternatives"]},
                         {"possible-goal-a", "possible-goal-b"})

    def test_source_priority_is_real_and_duplicates_do_not_amplify(self):
        adapter = LocalFileAdapter()
        high = adapter.read_inline(json.dumps({
            "current_goal": "priority-goal",
            "current_state": "z-high-current",
            "next_route": "priority-route",
            "constraints": "priority-constraint",
        }), source_ref="chat://priority/high", source_type="CHAT_RECORD")
        background = adapter.read_inline(
            "# Project map\n" + "\n".join(
                "background-%05d" % index for index in range(10000)),
            source_ref="doc://priority/map", source_type="DOCUMENT")
        low = [adapter.read_inline(
            '{"current_state":"a-low-duplicate"}',
            source_ref="doc://priority/low-%03d" % index,
            source_type="DOCUMENT") for index in range(64)]

        result = MemorySynthesizer().synthesize(
            [background] + low + [high])
        reversed_result = MemorySynthesizer().synthesize(
            list(reversed([background] + low + [high])))
        for expected in ("Current goal: priority-goal",
                         "Current state: z-high-current",
                         "Next route: priority-route",
                         "Constraints: priority-constraint"):
            self.assertIn(expected, result.claim)
        self.assertEqual(result.claim, reversed_result.claim)
        self.assertFalse(any(item["field"] == "current_state"
                             for item in result.metadata["conflicts"]))
        background_state = result.metadata["background_alternatives"][
            "current_state"]
        low_alternative = background_state["alternatives"][0]
        self.assertEqual(low_alternative["value"], "a-low-duplicate")
        self.assertEqual(len(low_alternative["provenance"]), 64)
        resolution = result.metadata["current_fact_resolution"][
            "current_state"]
        self.assertEqual(resolution["selected_source_priority"], 0)
        self.assertEqual(resolution["selected_alternative_count"], 1)
        self.assertEqual(resolution["background_alternative_count"], 1)
        self.assertLessEqual(len(result.claim), MAX_SYNTHESIS_CLAIM_CHARS)

    def test_structured_current_handoff_beats_large_historical_background(self):
        adapter = LocalFileAdapter()
        handoff = adapter.read_inline(
            "# Current handoff\n"
            "current_goal:\n"
            "GOAL-NEW\n"
            "current_state:\n"
            "AWAITING_RED_TEAM\n"
            "## Next Route\n"
            "Immediate next action:\n"
            "RED_TEAM_3\n"
            "Not:\n"
            "- BUILD_NEXT_PHASE\n"
            "- ACTIVATE_RUNTIME\n"
            "formal_database_migration: NOT_PERFORMED\n"
            "research_only: true\n"
            "allow_git_closeout: false\n"
            "永久不连接券商，不自动下单，不进入实盘。\n",
            source_ref="chat://handoff/current", source_type="CHAT_RECORD")
        background = adapter.read_inline(
            "# Current Goal\nGOAL-OLD-HISTORICAL\n"
            "# Current State\nOLD_CURRENT_STATE\n"
            "# Next Route\nM2_4D_CONSTRUCTION\n"
            "# Project background\n" + "\n".join(
                "historical-context-%05d" % index
                for index in range(8000)),
            source_ref="doc://project/map", source_type="DOCUMENT")

        result = MemorySynthesizer().synthesize([background, handoff])
        replay = MemorySynthesizer().synthesize([handoff, background])
        self.assertEqual(result.claim, replay.claim)
        for expected in (
                "Current goal: GOAL-NEW",
                "Current state: AWAITING_RED_TEAM",
                "Next route: RED_TEAM_3",
                "prohibited: BUILD_NEXT_PHASE",
                "prohibited: ACTIVATE_RUNTIME",
                "formal_database_migration=NOT_PERFORMED",
                "research_only=true",
                "allow_git_closeout=false",
                "永久不连接券商，不自动下单，不进入实盘"):
            self.assertIn(expected, result.claim)
        for historical in (
                "Current goal: GOAL-OLD-HISTORICAL",
                "Current state: OLD_CURRENT_STATE",
                "Next route: M2_4D_CONSTRUCTION"):
            self.assertNotIn(historical, result.claim)
        self.assertNotIn("Next route: BUILD_NEXT_PHASE", result.claim)
        self.assertNotIn("Next route: ACTIVATE_RUNTIME", result.claim)
        self.assertFalse(any(item["field"] in {
            "current_goal", "current_state", "next_route"}
            for item in result.metadata["conflicts"]))
        self.assertEqual(
            result.metadata["background_alternatives"]["current_goal"]
            ["alternatives"][0]["value"],
            "GOAL-OLD-HISTORICAL")

    def test_fenced_structured_newest_snapshot_selects_current_facts(self):
        material = LocalFileAdapter().read_inline(
            "## 2026-08-14 Current handoff\n"
            "```yaml\n"
            "current_goal: GOAL-CURRENT\n"
            "state: CURRENT_AWAITING_RED_TEAM_3\n"
            "next_action: RED_TEAM_3\n"
            "allow_next_phase: false\n"
            "research_only: true\n"
            "```\n"
            "## 2025-01-01 Earlier snapshot\n"
            "```yaml\n"
            "current_goal: GOAL-OLD\n"
            "state: OLD_STATE\n"
            "next_action: BUILD_NEXT_PHASE\n"
            "```\n",
            source_ref="doc://status/current", source_type="DOCUMENT")
        result = MemorySynthesizer().synthesize([material])
        for expected in (
                "Current goal: GOAL-CURRENT",
                "Current state: CURRENT_AWAITING_RED_TEAM_3",
                "Next route: RED_TEAM_3",
                "allow_next_phase=false",
                "research_only=true"):
            self.assertIn(expected, result.claim)
        self.assertNotIn("GOAL-OLD", result.claim)
        self.assertNotIn("OLD_STATE", result.claim)
        self.assertNotIn("BUILD_NEXT_PHASE", result.claim)
        self.assertEqual(
            result.metadata["content_bounds"]["dated_snapshot_selections"]
            [0]["selected_date"], "2026-08-14")

    def test_many_conflicts_use_truthful_omitted_attribution_wording(self):
        adapter = LocalFileAdapter()
        materials = [adapter.read_inline(json.dumps({
            "current_state": "alternative-%02d" % index,
        }), source_ref="doc://conflicts/%02d" % index,
            source_type="DOCUMENT") for index in range(12)]
        result = MemorySynthesizer().synthesize(materials)
        conflict = next(item for item in result.metadata["conflicts"]
                        if item["field"] == "current_state")
        self.assertEqual(len(conflict["alternatives"]), 8)
        self.assertEqual(conflict["omitted_alternative_count"], 4)
        self.assertEqual(conflict["omitted_attribution"],
                         "AGGREGATE_SOURCE_IDENTITIES_ONLY")
        self.assertIn("INDIVIDUAL_ALTERNATIVE_TO_SOURCE_LINKS_NOT_RETAINED",
                      result.metadata["content_bounds"][
                          "omitted_attribution"])
        self.assertIn("individual alternative-to-source attribution is not "
                      "retained", result.claim)
        self.assertNotIn("provenance retained", result.claim)
        self.assertEqual(len(result.metadata["sources"]), 12)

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

    def test_explicit_claim_cannot_bypass_synthesis_output_limit(self):
        material = LocalFileAdapter().read_inline(
            '{"current_state":"ready"}', source_ref="chat://bounded")
        with self.assertRaises(SynthesisError) as ctx:
            MemorySynthesizer().synthesize(
                [material], explicit_claim="x" * (
                    MAX_SYNTHESIS_CLAIM_CHARS + 1))
        self.assertEqual(str(ctx.exception), "SYNTHESIS_OUTPUT_OVERSIZE")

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
