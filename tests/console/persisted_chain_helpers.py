"""Synthetic persisted-chain fixtures and a standalone OS-process read oracle.

No live store inputs, mocked reads, private SQLite writes, or inherited objects.
Run this file with ROOT RECEIPT_ID TASK_ID to read an already published store.
"""
import gc
import json
import os
import stat
from pathlib import Path
import subprocess
import sys
from collections import Counter

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "console", REPO / "tests" / "runtime"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from console_runtime.bootstrap import restore_engineering_context
from console_runtime.canonical import CanonicalSession
from runtime.engine import JournalEngine
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.ids import new_event_id, ulid
from runtime.sqlite_projection import SQLiteProjection
from tools.sqlite_restore_lab import freeze_seed, gateway_for, prepare_world, receipt_for

PROJECT = "project:sandbox-alpha"
GOAL = "GOAL-PERSISTED-RECOVERY"
QUERY = "QuasarPersistedRecoveryEvidence"
PHASE = "PERSISTED_CHAIN_COMPLETE"
NEXT = "VERIFY_FRESH_RECOVERY"


def save(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=True, indent=2), encoding="utf-8")


def cli_profile(root):
    """Use this test's own profile; never fall back after an explicit refusal."""
    supplied = os.environ.get("EMH_TEST_CLI_PROFILE_ROOT")
    if supplied == "":
        raise ValueError("CLI_TEST_PROFILE_EMPTY")
    profile = Path(supplied) if supplied is not None else Path(root).parent / "cli-profile"
    if not profile.is_absolute() or ".." in profile.parts:
        raise ValueError("CLI_TEST_PROFILE_NOT_ABSOLUTE")
    for item in (profile, *profile.parents):
        if item == profile and supplied is None and not os.path.lexists(item):
            continue
        info = item.lstat()  # Explicit missing inputs fail before child launch.
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("CLI_TEST_PROFILE_REPARSE")
    if supplied is None and not os.path.lexists(profile):
        profile.mkdir()
    if not profile.is_dir():
        raise ValueError("CLI_TEST_PROFILE_NOT_DIRECTORY")
    if os.path.lexists(profile / ".emh-installation"):
        raise ValueError("CLI_TEST_PROFILE_HAS_CONTROL")
    return profile


def environment(root, *, minimal=True):
    # Minimal now means closed OS variables plus an explicit isolated profile;
    # it does not exercise the product's missing-HOME native-profile fallback.
    profile = cli_profile(root)
    keys = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP"}
    if not minimal:
        keys |= {"SYSTEMDRIVE", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keys}
    env.update(EMH_CANONICAL_ROOT=str(root / "canonical"),
               EMH_RUN_DIR=str(root / "run"), EMH_READMODEL_DIR=str(root / "readmodel"),
               HOME=str(profile), USERPROFILE=str(profile),
               PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    return env


def process(arguments, *, root, cwd, minimal=True):
    result = subprocess.run([sys.executable, "-B", *map(str, arguments)],
        cwd=cwd, env=environment(root, minimal=minimal), capture_output=True,
        text=True, encoding="utf-8", timeout=600,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert "Traceback (most recent call last)" not in result.stderr, result.stderr
    return result


def cli(root, cwd, *arguments, minimal=True):
    return process([REPO / "console" / "emh.py", *arguments],
                   root=root, cwd=cwd, minimal=minimal)


def navigation_receipt(task):
    receipt = receipt_for(task)
    receipt.update(goal_id=GOAL, receipt_type="MAINLINE_NAVIGATION")
    receipt["facts"] = [{"fact": QUERY + " " + task}]
    receipt["outcome"]["resulting_state"] = {
        "active_goal": GOAL, "lane_state": "ACTIONABLE", "current_phase": PHASE,
        "latest_decision": "Verify real persisted data through public readers",
        "next_action": NEXT, "blockers": []}
    return receipt


def corpus(root, count):
    """Exactly count additional MEMORY history items, plus the baseline world.

    JournalEngine is the existing formal writer. SQLite is built using only
    apply_event/bind_checkpoint; FTS and ReadModel use their real builders.
    The navigation Receipt separately traverses the complete Receipt Pipeline.
    """
    freeze_seed(root)
    engine = JournalEngine(str(root / "canonical"))
    projection = SQLiteProjection(str(root / "canonical"))
    engine.open()
    projection.open()
    try:
        identity = json.loads((root / "identity.json").read_text(encoding="utf-8"))
        template = engine.state.get(identity["mem_c"])[1]
        for index in range(count):
            entity = dict(template)
            entity.pop("entity_digest", None)
            entity.update(memory_id="MEM-" + ulid(),
                          claim="Deterministic persisted history item %04d" % index)
            event = engine.append_event(new_event_id(), "ENTITY_CREATED", {
                "entity_type": "MEMORY", "entity_id": entity["memory_id"],
                "entity": entity}, "INGESTOR")
            projection.apply_event(event)
        projection.bind_checkpoint(engine.create_checkpoint())
        rows = [json.loads(row["canonical_json"]) for row in projection.entities()]
        assert sum(row.get("claim", "").startswith("Deterministic persisted history item")
                   for row in rows) == count
    finally:
        projection.close()
        engine.close()
    prepare_world(root)
    gateway = gateway_for(root)
    task = "TASK-PERSISTED-%d" % count
    result = gateway.submit_engineering_receipt(navigation_receipt(task), transport="CLI")
    assert result["canonical_effect"] == "CANONICAL_COMMITTED", result
    assert result["candidate_status"] == "APPROVED", result
    # Attack A: retain only serializable identities after all product owners die.
    del gateway, projection, engine, rows, template
    gc.collect()
    return result, task


def recover(root, receipt_id, task_id):
    """Read every public surface; profile real functions without replacing them."""
    calls = Counter()
    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {
                "health", "search_many", "_room_context", "recall", "detach_json_snapshot"}:
            name = Path(frame.f_code.co_filename).name + ":" + frame.f_code.co_name
            if name in {"fts5_discovery.py:health", "fts5_discovery.py:search_many",
                        "fts5_discovery.py:_room_context", "recall.py:recall",
                        "json_snapshot.py:detach_json_snapshot"}:
                calls[name] += 1
    previous = sys.getprofile()
    try:
        gateway = gateway_for(root)
        bootstrap = restore_engineering_context(gateway, PROJECT)
        assert bootstrap["status"] == "ENGINEERING_CONTEXT_READY", bootstrap
        revision = bootstrap["canonical_revision"]
        nav = bootstrap["current_context"]["projection"]
        health = gateway.health(PROJECT)
        inspection = gateway.inspect(kind="projection", project_id=PROJECT)
        before = calls["fts5_discovery.py:health"]
        # Instrument only the operation whose validation boundary is asserted.
        # Profiling every replay in the entire chain distorts scale-test cost.
        sys.setprofile(profile)
        recall = gateway.recall(query=QUERY, project_id=PROJECT, intent="EVIDENCE", budget=24000)
        sys.setprofile(previous)
        recall_validations = calls["fts5_discovery.py:health"] - before
        exacts = [gateway.inspect(kind="exact_lookup", identifier=value, project_id=PROJECT)
                  for value in (receipt_id, task_id)]
        goal = gateway.inspect(kind="goal_evidence", identifier=GOAL, project_id=PROJECT)
        assert {x["canonical_revision"] for x in [health, inspection, recall, goal, *exacts]} == {revision}
        assert all(x["status"] == "OK" for x in [health, inspection, recall, goal, *exacts])
        hits = [row for bucket in recall["result"]["included"].values() for row in bucket
                if (row.get("fts") or {}).get("query_source") == "user_query"]
        candidates = gateway.write_loop.store.by_receipt_id(receipt_id)
        assert len(candidates) == 1
        candidate = candidates[0]
        # Claim text may be redacted by the public sanitizer. Stable entity
        # identity remains the contractual bridge from FTS to exact evidence.
        assert candidate["canonical_refs"]["memory_id"] in {
            row["entity_id"] for row in hits}, recall
        for exact in exacts:
            assert exact["result"]["match_status"] == "FOUND", exact
            assert exact["result"]["target"]["receipt_id"] == receipt_id
        assert "receipt:" + receipt_id in goal["result"]["receipt_refs"], goal
        for field, value in (("active_goal", GOAL), ("current_phase", PHASE), ("next_action", NEXT)):
            assert nav[field]["status"] == "AVAILABLE"
            assert nav[field]["value"] == value
        assert health["result"]["sqlite"] == "CURRENT_AT_CHECKPOINT", health
        assert health["result"]["fts"] == "CURRENT_AT_PROJECTION", health
        assert health["result"]["read_model"]["status"] == "OK", health
        with CanonicalSession(str(root / "canonical")) as canon:
            sqlite_revision = canon.projection.metadata()["source_canonical_revision"]
            fts_revision = canon.fts.metadata()["source_canonical_revision"]
            state_digest = canon.state_digest()
            assert recall["result"]["state_digest"] == state_digest
            fts_hits = canon.fts.search(QUERY)["candidates"]
            assert candidate["canonical_refs"]["memory_id"] in {
                row["entity_id"] for row in fts_hits}
            assert candidate["status"] == "APPROVED"
            refs = candidate["canonical_refs"]
            assert refs["canonical_revision"] == revision
            assert canon.engine.checkpoints.latest["checkpoint_id"] == refs["checkpoint_id"]
        readmodel_revision = health["result"]["read_model"]["canonical_revision"]
        assert {sqlite_revision, fts_revision, readmodel_revision} == {revision}
        assert recall_validations == 1, calls
        assert calls["fts5_discovery.py:_room_context"] > 0
        # Package 3: compare the complete real projection with its legacy JSON
        # round-trip oracle and prove a caller mutation does not poison recovery.
        from runtime.jcs import canonical_json
        from console_runtime.json_snapshot import detach_json_snapshot
        sys.setprofile(profile)
        actual_copy = detach_json_snapshot(nav)
        sys.setprofile(previous)
        assert actual_copy == json.loads(canonical_json(nav))
        assert calls["json_snapshot.py:detach_json_snapshot"] > 0
        detached = detach_json_snapshot(nav)
        detached["next_action"]["value"] = "CALLER_MUTATION"
        assert restore_engineering_context(gateway, PROJECT)["current_context"]["projection"] == nav
        state = {"canonical_revision": revision, "state_digest": state_digest,
                 "project_id": PROJECT, "goal_id": GOAL, "task_id": task_id,
                 "receipt_id": receipt_id, "current_phase": PHASE, "next_action": NEXT,
                 "exact_evidence_refs": goal["result"]["receipt_refs"],
                 "projection": nav, "sqlite_revision": sqlite_revision,
                 "fts_revision": fts_revision, "readmodel_revision": readmodel_revision}
        return {"state": state, "pid": os.getpid(), "calls": dict(calls),
                "recall_validations": recall_validations}
    finally:
        sys.setprofile(previous)


def fresh_recover(root, receipt_id, task_id, cwd):
    result = process([Path(__file__).resolve(), root, receipt_id, task_id], root=root, cwd=cwd)
    assert result.returncode == 0, (result.stdout, result.stderr)
    body = json.loads(result.stdout)
    assert body["pid"] != os.getpid()
    assert body["recall_validations"] == 1
    return body


if __name__ == "__main__":
    print(json.dumps(recover(Path(sys.argv[1]), sys.argv[2], sys.argv[3]), ensure_ascii=True))
