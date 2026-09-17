import sys,tempfile,json
from pathlib import Path
sys.path[:0]=['.','console','tests/runtime']
from readmodel_fixture_world import build_world
tmp=Path(tempfile.mkdtemp()); c=tmp/'canonical'
w=build_world(c); w['eng'].close(); w['proj'].close()
from runtime.engine import JournalEngine
e=JournalEngine(str(c)); e.open(read_only=True)
evs=e.journal.events
print('N', len(evs))
print('KEYS', sorted(evs[0].keys()))
from collections import Counter
print('TYPES', Counter(x.get('event_type') if 'event_type' in x else x.get('type') for x in evs))
print('ONE', json.dumps(evs[0], ensure_ascii=False)[:500])
e.close()
