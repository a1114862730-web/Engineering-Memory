import sys,tempfile,json
from pathlib import Path
sys.path[:0]=['.','console','tests/runtime']
from readmodel_fixture_world import build_world
tmp=Path(tempfile.mkdtemp()); c=tmp/'canonical'
w=build_world(c); w['eng'].close(); w['proj'].close()
from runtime.engine import JournalEngine
e=JournalEngine(str(c)); e.open(read_only=True)
for ev in e.journal.events:
    p = ev.get('payload') or {}
    ent = p.get('entity') or {}
    print(ev['event_type'], '|', ent.get('entity_type'), '|', sorted(p.keys())[:6])
e.close()
