"""Compatibility entrypoint for the active Read Model semantic gate.

Run: python tests/goal0/validate_readmodel.py
Exit code 0 = PASS, 1 = FAIL.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from readmodel.publish_gate_v0_1 import validate_release_tree


def main():
    report = validate_release_tree(ROOT / "github-readmodel")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
