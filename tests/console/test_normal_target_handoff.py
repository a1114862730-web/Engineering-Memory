"""Fixed e821 LAB contract tests; no production or Native qualification."""
import copy
import hashlib
import json
import shutil
from pathlib import Path
import pytest
from console_runtime import installation as i, committed_upgrade as u, normal_target_handoff as h


def make_lab_world(run, monkeypatch):
    from test_setup_first_write import forward_world
    from test_committed_v2_upgrade import normal_card_world
    from console_runtime import candidate_store_maintenance as maintenance
    candidate = Path(__file__).resolve().parents[2]
    task_root = candidate.parent
    original_save = i.Installation.save

    def establish(manager, record, **kw):
        # Model the sealed floor/order 5 before genesis through the real writer.
        # This is fixture input, not a mutation of a historical control record.
        if kw.get("intent") == i.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH:
            record = copy.deepcopy(record)
            record["release_floor"] = record["current"]["release_order"] = 5
        return original_save(manager, record, **kw)

    monkeypatch.setattr(i.Installation, "save", establish)
    world, tunnel = forward_world(run / "world", monkeypatch, business=True)
    monkeypatch.setattr(i.Installation, "save", original_save)
    tunnel["runtime_key_file"] = str(run / "synthetic-runtime-key-reference")
    normal, receipt = normal_card_world(world, tunnel, monkeypatch)
    manager, roots, _ = world
    target = manager.root / "artifacts" / h.TARGET["archive_sha256"]
    shutil.copytree(task_root / "runs/frozen-e821", target)
    rows = [{"path": p.relative_to(candidate).as_posix(), "bytes": p.stat().st_size,
             "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
            for p in sorted(candidate.rglob("*")) if p.is_file()]
    manifest = run / "management-source.json"
    manifest.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    archive = Path("C:/Users/Administrator/EMH-G14-Qualified-20261007/NRB2/output/emh-private-runtime-windows-x64-cp311.zip")
    store = roots.candidate_store_path.read_bytes()
    card = {k: v for k, v in normal.items() if k != "carrier"}
    card.update(schema=h.SCHEMA, scope="SYNTHETIC_LAB_ONLY",
        store_transition={"before_sha256": hashlib.sha256(store).hexdigest(),
                          "after_sha256": hashlib.sha256(maintenance.flatten_bytes(store)).hexdigest()},
        management_carrier={"source_root": str(candidate), "source_manifest": str(manifest),
            "source_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "qualification": "LAB_SOURCE_ONLY_NOT_RELEASE"},
        target_artifact={**h.TARGET, "source_root": str(target), "archive_path": str(archive),
                         "descriptor_path": str(archive.with_suffix(".artifact.json"))})
    return world, card, receipt


@pytest.mark.parametrize("name", ["validate_card", "preflight", "verify", "status", "reserve",
                                  "resume", "retire_and_bind", "finalize", "admit"])
def test_production_upgrade_does_not_reinterpret_lab_card(name):
    card = {"schema": h.SCHEMA}
    with pytest.raises(i.InstallationError, match="LAB_QUALIFIED_PERMIT_NOT_PRODUCTION_AUTHORITY"):
        if name == "validate_card":
            u.validate_card(card)
        else:
            getattr(u, name)(None, card)


def test_historical_intents_and_dispatch_are_preserved():
    assert len(i._HISTORICAL_WRITE_INTENT_DECLARATION) == 73
    assert i._WRITE_INTENT_DECLARATION[:-1] == i._HISTORICAL_WRITE_INTENT_DECLARATION
    assert i._WRITE_INTENT_DECLARATION[-1] == "V2_NORMAL_COMPAT_BIND"
    assert i._WRITE_INTENT_POLICY[i.WriteIntent.V2_NORMAL_COMPAT_BIND][0]["target"] == "V2_ROLLOUT"


def test_private_context_cannot_be_omitted():
    with pytest.raises(i.InstallationError, match="NORMAL_COMPAT_PRIVATE_SCOPE_REQUIRED"):
        h.transition("V2_NORMAL_COMPAT_BIND", {}, {})


def test_production_entry_always_closed():
    with pytest.raises(i.InstallationError, match="LAB_QUALIFIED_PERMIT_NOT_PRODUCTION_AUTHORITY"):
        h.production_request(None, {"scope": "PRODUCTION_QUALIFIED"})


def test_cli_cannot_enable_lab_with_a_flag(capsys):
    import emh
    assert emh.main(["normal-target-handoff", "--lab", "--execute"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["reason_code"] == "LAB_QUALIFIED_PERMIT_NOT_PRODUCTION_AUTHORITY"
    assert result["mutation_performed"] is False
