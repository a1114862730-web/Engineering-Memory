"""Product mutation probe for the rewritten v0.2 boundary test.

The previous test was a tautology (it raised its own exception inside
pytest.raises). The replacement asserts real product facts. This probe proves the
replacement actually DISCRIMINATES: it weakens a real product decision - the event
schema version the format operation stamps - and checks the test goes red.

Usage: python .repair/stageC/c2_boundary_mutation.py
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET = "tests/console/test_fastpath_rollout.py::test_v02_store_remains_an_explicit_old_binary_fail_closed_boundary"

# Mutation: make the format operation stamp 0.1 instead of 0.2, i.e. pretend the
# store never advanced. The test must notice.
CHILD = r'''
import sys
from pathlib import Path
ROOT = Path(r"{root}")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "console"))
import importlib
m = importlib.import_module("runtime.envelope")
orig = m.event_version
def mutated(event_type):
    v = orig(event_type)
    return "0.1" if v == "0.2" else v
m.event_version = mutated
import pytest
sys.exit(pytest.main(["-p", "no:cacheprovider", "-q", {target!r}]))
'''


def main():
    child = CHILD.format(root=str(ROOT), target=TARGET)
    proc = subprocess.run([sys.executable, "-c", child], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=900,
                          env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    out = (proc.stdout or "") + (proc.stderr or "")

    # control: the same test on the unmutated product
    control = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
                              "-q", TARGET], cwd=str(ROOT),
                             capture_output=True, text=True, timeout=900,
                             env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    report = {
        "artifact": "BOUNDARY_TEST_MUTATION_PROBE",
        "target_test": TARGET,
        "control_exit": control.returncode,
        "control_passed": control.returncode == 0,
        "mutated_exit": proc.returncode,
        "mutated_failed_as_expected": proc.returncode != 0,
        "verdict": ("MUTATION_CAUGHT"
                    if control.returncode == 0 and proc.returncode != 0
                    else "NOT_DISCRIMINATING"),
        "mutated_tail": out.strip().splitlines()[-5:],
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["verdict"] == "MUTATION_CAUGHT" else 1


if __name__ == "__main__":
    sys.exit(main())
