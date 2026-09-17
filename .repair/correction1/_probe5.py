import sys,json,sqlite3
from pathlib import Path
sys.path[:0]=['.','console','tests/runtime']
from readmodel_fixture_world import build_world
from console_runtime.canonical import CanonicalSession
from console_runtime.orchestrator import OrchestratorGateway
tmp=Path('.repair/correction1/_w4'); 
import shutil; shutil.rmtree(tmp, ignore_errors=True)
c=tmp/'canonical'
w=build_world(c); w['eng'].close(); w['proj'].close()
db=str(c/'canonical_projection.sqlite3')
with sqlite3.connect(db) as x:
    r=x.execute("SELECT canonical_json FROM canonical_entities WHERE entity_id=?",(w['ids']['active_room'],)).fetchone()
pid=json.loads(r[0])['project_id']
gw=OrchestratorGateway(canonical_root_dir=str(c))
try:
    ctx=gw._context(pid, require_current=True)
    print('READ_SIDE_OK', sorted(ctx[1]['room_ids']))
except Exception as e:
    print('READ_SIDE_BLOCK', type(e).__name__, getattr(e,'code',None))
try:
    ctx=gw._context(pid, require_current=False)
    print('WRITE_SIDE_EXEMPT_OK', bool(ctx[1]['room_ids']))
except Exception as e:
    print('WRITE_SIDE_EXEMPT_BLOCK', type(e).__name__, str(e)[:120])
# stale classification: roll projection back one entity count to simulate lag without journal change
with sqlite3.connect(db) as x:
    x.execute("DELETE FROM canonical_entities WHERE entity_id=?",(w['ids']['mem_c'],)); x.commit()
with CanonicalSession(str(c)) as s:
    print('GATE', s.read_gate()[0])
