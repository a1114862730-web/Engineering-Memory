"""Generate fixtures/goal0/fixtures.jsonl from the sandbox room read model.

Keeps the unified fixture file (source of truth for the test matrix)
consistent with the categorized read model files.
Run: python tests/goal0/generate_fixtures.py
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ROOM = ROOT / "readmodel" / "engineering-memory-room-sandbox"
OUT = ROOT / "fixtures" / "goal0" / "fixtures.jsonl"

GROUPS = [
    ("memory", ROOM / "memories" / "memories.json"),
    ("decision", ROOM / "decisions" / "decisions.json"),
    ("timeline", ROOM / "timeline" / "timeline.json"),
]

lines = []
for fixture_type, path in GROUPS:
    items = json.loads(path.read_text(encoding="utf-8"))
    for item in items:
        row = {"fixture_type": fixture_type, **item}
        lines.append(row)

with OUT.open("w", encoding="utf-8") as f:
    for row in lines:
        f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

print(f"written {len(lines)} fixtures -> {OUT}")
