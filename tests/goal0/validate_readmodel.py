"""Compatibility entrypoint for the active Read Model semantic gate.

Run: python tests/goal0/validate_readmodel.py
Exit code 0 = PASS, 1 = FAIL.
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from readmodel.publish_gate_v0_1 import validate_release_tree
from runtime.readmodel_builder import ReadModelBuilder
from tests.runtime.readmodel_fixture_world import build_world


def main():
    with tempfile.TemporaryDirectory() as temp_dir:
        fixture_root = Path(temp_dir)
        world = build_world(fixture_root / "canonical")
        target = fixture_root / "generated-readmodel"
        try:
            ReadModelBuilder(
                world["proj"], output_dir=str(target)).build(commit=True)
            report = validate_release_tree(target)
        finally:
            world["proj"].close()
            world["eng"].close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
