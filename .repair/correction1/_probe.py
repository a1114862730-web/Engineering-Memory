import sys,tempfile,json,sqlite3
from pathlib import Path
sys.path[:0]=['.','console','tests/runtime']
from readmodel_fixture_world import build_world
tmp=Path(tempfile.mkdtemp()); c=tmp/'canonical'
w=build_world(c); w['eng'].close(); w['proj'].close()
print('IDS', json.dumps(w['ids'], default=str)[:900])
db=str(c/'canonical_projection.sqlite3')
q="SELECT entity_id, canonical_json FROM canonical_entities WHERE entity_type='ROOM'"
with sqlite3.connect(db) as x:
    for r in x.execute(q):
        print('ROOM', r[0], str(r[1])[:240])
