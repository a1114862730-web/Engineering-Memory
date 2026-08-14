"""Independent generated/publish tree sensitive-content gate regression."""
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from readmodel.publish_gate_v0_1 import (sanitize_scan,
                                        validate_release_tree)


def test_generated_or_publish_tree_secret_is_blocked(tmp_path):
    workspace = Path(__file__).resolve().parents[2]
    target = tmp_path / "publish-tree"
    shutil.copytree(workspace / "github-readmodel", target)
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
