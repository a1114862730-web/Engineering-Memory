"""Local NORMAL chain with real writers/pipeline; explicit OS/artifact substitutes.

This reuses the disclosed process/Scheduler fixture and never substitutes a
CONVERGED result. It is isolated integration evidence, not Native qualification.
"""
import copy
import hashlib
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import committed_upgrade as u, installation as i
import test_committed_v2_upgrade as upgrade_tests
from test_setup_first_write import forward_world, forward_runtime, _full_readback
from tools.sqlite_restore_lab import receipt_for


def local_card_world(world, tunnel, monkeypatch):
    card, receipt = upgrade_tests.normal_card_world(world, tunnel, monkeypatch)
    card.update(schema=u.NORMAL_LOCAL_CARD_VERSION, deployment_profile="LOCAL_CORE")
    card["normal_source"] = u.normal_source_plan(world[0], None, deployment_profile="LOCAL_CORE")
    assert card["normal_source"]["tunnel"] is None
    return card, receipt


def prepare_local_runtime(world, tunnel, monkeypatch):
    card, receipt = local_card_world(world, tunnel, monkeypatch)
    manager = world[0]
    u.reserve(manager, card)
    u.retire_and_bind(manager, card)
    u.migrate_tasks(manager, card)
    assert set(manager.read()["guard"]["generation"]["tasks"]) == {"gateway"}
    return card, receipt


def test_local_normal_reserve_bind_sole_writer_without_optional_tasks(tmp_path, monkeypatch):
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager = world[0]
    card, _ = local_card_world(world, tunnel, monkeypatch)
    calls = []
    save = manager.save
    def traced_save(*args, **kwargs):
        calls.append(str(kwargs["intent"]))
        return save(*args, **kwargs)
    monkeypatch.setattr(manager, "save", traced_save)
    def forbidden(*args, **kwargs):
        raise RuntimeError("OPTIONAL_ROLE_MUST_NOT_BE_CONSTRUCTED")
    monkeypatch.setattr(manager, "_console_xml", forbidden)
    monkeypatch.setattr(manager, "_tunnel_xml", forbidden)
    u.reserve(manager, card)
    before = (manager.root / i.RECORD).read_bytes()
    assert "local_write" not in manager.read()["guard"]
    u.retire_and_bind(manager, card)
    u.migrate_tasks(manager, card)
    c = manager.read()["guard"]["generation"]
    assert i.generations.deployment_profile(c) == "LOCAL_CORE"
    assert set(c["tasks"]) == {"gateway"}
    assert manager.scheduler.observe(i.CONSOLE_TASK) is None
    assert manager.scheduler.observe(i.TUNNEL_TASK) is None
    assert c["tunnel_dependencies"] is None
    assert any("V2_NORMAL_UPGRADE_RESERVE" in v for v in calls)
    assert any("V2_NORMAL_UPGRADE_BIND" in v for v in calls)
    assert (manager.root / i.RECORD).read_bytes() != before


@pytest.mark.parametrize("attack", ["active-optional", "raw", "unknown-profile", "missing-profile"])
def test_local_migration_refusals_preserve_control(tmp_path, monkeypatch, attack):
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager = world[0]
    card, _ = local_card_world(world, tunnel, monkeypatch)
    path = manager.root / i.RECORD
    if attack == "active-optional":
        manager.scheduler.tasks[i.TUNNEL_TASK] = {"identity": "9" * 64,
            "enabled": True, "instances": [{"engine_pid": 123}], "state": 4}
    elif attack == "raw": path.write_bytes(path.read_bytes() + b" ")
    elif attack == "unknown-profile": card["deployment_profile"] = "PERSONAL"
    else: del card["deployment_profile"]
    before = path.read_bytes()
    with pytest.raises(i.InstallationError): u.reserve(manager, card)
    assert path.read_bytes() == before


def test_local_chain_real_controller_two_receipts_and_complete_history(tmp_path, monkeypatch, record_property):
    monkeypatch.setattr(upgrade_tests, "prepare_normal_runtime", prepare_local_runtime)
    fixture = forward_runtime.__wrapped__(tmp_path, monkeypatch, SimpleNamespace(param="normal-upgrade"))
    f = next(fixture)
    try:
        manager, roots, gateway = f["world"]
        card, first = f["normal_card"]
        assert u.resume(manager, card)["status"] == "ADMISSION_OPEN"
        status = manager.production_generation_status()
        assert status["status"] == "CONVERGED"
        assert status["readiness"] == {"local": "READY", "remote": "NOT_ENABLED", "full": "NOT_ENABLED"}
        first_result = gateway.receipts.submit(first, transport="CLI")
        first_candidate = _full_readback(roots, gateway, first_result)
        assert u.finalize(manager, card)["status"] == "UPGRADE_FINALIZED"
        completed = copy.deepcopy(manager.read())
        second_result = gateway.receipts.submit(receipt_for("local-profile-second-ordinary"), transport="CLI")
        second_candidate = _full_readback(roots, gateway, second_result)
        assert u.source_history(manager, card) == card["normal_source"]["history"]
        assert u.terminal_history(manager, manager.read()) == completed["upgrade"]["completion"]
        assert manager.scheduler.observe(i.CONSOLE_TASK) is None
        assert manager.scheduler.observe(i.TUNNEL_TASK) is None
        assert len([v for v in manager.scheduler.calls if v[0] == "start"]) == 1
        verification = u.verify(manager, card)
        assert verification["verified_ok"] is True
        assert verification["history"]["status"] == "HISTORY_VERIFIED"
        assert verification["runtime"]["readiness"]["remote"] == "NOT_ENABLED"
        before = (manager.root / i.RECORD).read_bytes()
        assert u.finalize(manager, card)["status"] == "ALREADY_FINALIZED"
        assert (manager.root / i.RECORD).read_bytes() == before
        # The next approved upgrade inherits the persisted LOCAL profile; it
        # neither asks for provider material nor silently upgrades to FULL.
        next_card = upgrade_tests.card_for(manager)
        next_root = manager.root / "artifacts" / next_card["carrier"]["archive_sha256"]
        shutil.copytree(roots.install_root, next_root)
        manifest = json.loads((next_root / "runtime-manifest.json").read_bytes())
        manifest["source"] = {"repository": "Engineering-Memory", "commit": "1" * 40, "tree": "2" * 40}
        manifest["production_generation_contract"] = i.generations.build_artifact_contract(
            source=manifest["source"], files=manifest["files"], application_identity=manifest["application_identity"])
        raw = json.dumps(manifest, sort_keys=True).encode()
        (next_root / "runtime-manifest.json").write_bytes(raw)
        next_card["carrier"]["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        next_plan = u.preflight(manager, next_card)
        assert next_plan["generation"]["deployment_profile"] == "LOCAL_CORE"
        assert next_plan["tunnel"] is None
        assert set(next_plan["generation"]["tasks"]) == {"gateway"}
        record_property("actual_pipeline", {"first_result": first_result, "second_result": second_result,
            "first_candidate": first_candidate, "second_candidate": second_candidate,
            "completion": completed["upgrade"]["completion"], "readiness": status,
            "next_upgrade_readonly_plan": next_plan,
            "control_sha256": hashlib.sha256(before).hexdigest(),
            "substitutions": ["Scheduler", "Windows_processes", "ACL", "artifact_and_loaded_image_qualification", "selected_ingress_process_facts"],
            "actual": ["Installation.save", "WriterLock", "RAW_CAS", "controller", "ReceiptGateway", "Candidate", "Canonical_full_body_readback"]})
        # Optional runtime conflicts refuse the same local ingress; they cannot
        # be hidden behind NOT_ENABLED or mutate the history on rejection.
        manager.scheduler.tasks[i.TUNNEL_TASK] = {"identity": "7" * 64,
            "enabled": True, "instances": [{"engine_pid": 987604}], "state": 4}
        data_before = roots.candidate_store_path.read_bytes()
        assert manager.production_generation_status()["status"] == "NOT_READY"
        denied = gateway.receipts.submit(receipt_for("local-conflicting-tunnel"), transport="CLI")
        assert denied["ingestion_status"] == "REJECTED"
        assert denied["reason_code"] == "LOCAL_CORE_NOT_READY"
        assert roots.candidate_store_path.read_bytes() == data_before
        assert (manager.root / i.RECORD).read_bytes() == before
        assert not f["errors"]
    finally:
        try: next(fixture)
        except StopIteration: pass
