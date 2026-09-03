"""Independent generated/publish tree sensitive-content gate regression."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from readmodel.publish_gate_v0_1 import (sanitize_scan,
                                        validate_release_tree)
from runtime.readmodel_builder import ReadModelBuilder
from tests.runtime.readmodel_fixture_world import build_world


def test_generated_or_publish_tree_secret_is_blocked(tmp_path):
    target = tmp_path / "publish-tree"
    world = build_world(tmp_path / "canonical")
    try:
        ReadModelBuilder(
            world["proj"], output_dir=str(target)).build(commit=True)
    finally:
        world["proj"].close()
        world["eng"].close()
    assert validate_release_tree(target)["pass"] is True

    sentinel = "api_key=" + ("Z" * 24)
    with (target / "README.md").open("a", encoding="utf-8") as handle:
        handle.write("\n" + sentinel + "\n")

    byte_gate = sanitize_scan(target)
    assert byte_gate["blocked"] is True
    assert any(hit["file"] == "README.md"
               for hit in byte_gate["high_risk_hits"])
    release_gate = validate_release_tree(target)
    assert release_gate["pass"] is False
    assert release_gate["sanitization"]["blocked"] is True
