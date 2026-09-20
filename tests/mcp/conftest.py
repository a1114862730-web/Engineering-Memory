"""Isolated GOAL-EMH-11 MCP fixtures; never touch canonical-main."""
import sys
from pathlib import Path

import pytest


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console", WORKSPACE / "tests" / "runtime"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from generation_admission_fixture import (  # noqa: E402
    install_converged_generation_admission,
)


@pytest.fixture(autouse=True)
def converged_generation_admission(monkeypatch):
    """Keep downstream MCP tests behind a healthy, exactly attested gate.

    The dedicated production-generation admission regression restores the real
    runtime-manifest and request-header parsers to attack the gate itself.
    """
    install_converged_generation_admission(monkeypatch)


@pytest.fixture
def gateway_world(tmp_path):
    canonical = tmp_path / "canonical-fixture"
    world = build_world(canonical)
    world["eng"].close()
    world["proj"].close()

    fts = Fts5DiscoveryIndex(str(canonical))
    fts.rebuild()
    fts.close()

    run_dir = tmp_path / "run"
    readmodel_dir = tmp_path / "readmodel"
    run_dir.mkdir()
    readmodel_dir.mkdir()

    from console_runtime.orchestrator import OrchestratorGateway
    gateway = OrchestratorGateway(
        canonical_root_dir=str(canonical),
        run_dir_path=str(run_dir),
        readmodel_dir_path=str(readmodel_dir),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT",
    )
    return {
        "canonical": canonical,
        "run_dir": run_dir,
        "readmodel_dir": readmodel_dir,
        "world": world,
        "gateway": gateway,
    }


def journal_snapshot(root):
    root = Path(root)
    return {
        "events": (root / "events.jsonl").read_bytes(),
        "head": (root / "journal_head.json").read_bytes(),
        "checkpoint": (root / "checkpoint_head.json").read_bytes(),
    }
