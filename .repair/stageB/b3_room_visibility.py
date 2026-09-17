"""Stage B3 driver - ROOM_DISCOVERY_VISIBILITY (RC-34).

Matrix over {same-project, cross-project} x {public CLOSED, hidden CLOSED,
hidden ARCHIVED, hidden ACTIVE} using the real recall entry point, asserting that
explicit hiding intent (catalog_discoverable / summary_readable) is respected
while legitimate public discovery is preserved.
"""
import json
import sys
import tempfile
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(WT), str(WT / "console"), str(WT / "tests" / "runtime")]

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from console_runtime.orchestrator import OrchestratorGateway  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="emh-b3-"))
canonical = tmp / "canonical"
world = build_world(canonical)
eng, proj = world["eng"], world["proj"]
f = Fts5DiscoveryIndex(str(canonical))
f.rebuild()
f.close()
run = tmp / "run"
readmodel = tmp / "readmodel"
run.mkdir()
readmodel.mkdir()

# Build extra rooms directly in canonical so each flag combination exists.
from runtime.ids import new_event_id, ulid  # noqa: E402
from readmodel_fixture_world import make_room  # noqa: E402

PROJECT = "project:sandbox-alpha"
made = {}


def add_room(tag, *, project_id, status, catalog_discoverable, summary_readable):
    room = make_room("ROOM-" + ulid(), "PROJECT", "VIS-%s" % tag, status,
                     project_id=project_id,
                     default_detail_search=False)
    room["catalog_discoverable"] = catalog_discoverable
    room["summary_readable"] = summary_readable
    eng.append_event(event_id=new_event_id(), event_type="ENTITY_CREATED",
                     producer="INGESTOR",
                     payload={"entity_type": "ROOM", "entity_id": room["room_id"],
                              "entity": room})
    made[tag] = room["room_id"]
    return room["room_id"]


add_room("same_project_public_closed", project_id=PROJECT, status="CLOSED",
         catalog_discoverable=True, summary_readable=True)
add_room("same_project_hidden_closed", project_id=PROJECT, status="CLOSED",
         catalog_discoverable=False, summary_readable=False)
add_room("cross_project_public_closed", project_id="project:sandbox-beta",
         status="CLOSED", catalog_discoverable=True, summary_readable=True)
add_room("cross_project_hidden_closed", project_id="project:sandbox-beta",
         status="CLOSED", catalog_discoverable=False, summary_readable=False)
add_room("cross_project_discoverable_no_summary", project_id="project:sandbox-beta",
         status="CLOSED", catalog_discoverable=True, summary_readable=False)
add_room("cross_project_hidden_archived", project_id="project:sandbox-beta",
         status="ARCHIVED", catalog_discoverable=False, summary_readable=False)
eng.create_checkpoint()
# The new read gate (RC-13) correctly refuses to serve a projection that lags the
# journal, so the driver must bring the projection forward instead of relying on
# the previous silent mixed-generation read.
projection = world["proj"]
events = list(eng.journal.events)
checkpoint = eng.checkpoints.latest
projection.apply_events([e for e in events
                         if e["sequence_number"] > projection.metadata()["last_applied_sequence"]])
projection.bind_checkpoint(checkpoint)
eng.close()
proj.close()

gateway = OrchestratorGateway(
    canonical_root_dir=str(canonical), run_dir_path=str(run),
    readmodel_dir_path=str(readmodel), delegation_mode="CONFIRM_ON_HIGH_IMPACT")

pack = gateway.recall(query="room visibility matrix", project_id=PROJECT,
                      intent="CURRENT_CONTEXT")
scope = pack.get("scope") or {}
discoverable = {r["room_id"]: r for r in scope.get("discoverable_closed_rooms") or []}
in_scope = {r["room_id"]: r for r in scope.get("rooms") or []}

checks = []


def check(name, ok, detail=""):
    checks.append({"check": name, "ok": bool(ok), "detail": str(detail)[:200]})


public_closed = made["same_project_public_closed"]
hidden_closed = made["same_project_hidden_closed"]
x_public = made["cross_project_public_closed"]
x_hidden = made["cross_project_hidden_closed"]
x_nosummary = made["cross_project_discoverable_no_summary"]
x_archived = made["cross_project_hidden_archived"]

check("public_closed_still_discoverable", public_closed in discoverable,
      "legitimate discovery must survive the fix")
check("cross_project_public_still_discoverable", x_public in discoverable)
check("cross_project_public_has_title",
      bool((discoverable.get(x_public) or {}).get("title")))

for tag, rid in (("same_project_hidden_closed", hidden_closed),
                 ("cross_project_hidden_closed", x_hidden),
                 ("cross_project_hidden_archived", x_archived)):
    check("hidden_%s_absent_from_discoverable" % tag, rid not in discoverable)
    check("hidden_%s_absent_from_scope_rooms" % tag, rid not in in_scope)
    blob = json.dumps(pack, ensure_ascii=False)
    check("hidden_%s_id_not_leaked_anywhere" % tag, rid not in blob)

nosum = discoverable.get(x_nosummary) or {}
check("discoverable_but_summary_readable_false_has_no_title",
      x_nosummary in discoverable and not nosum.get("title"),
      json.dumps(nosum, ensure_ascii=False)[:120])
check("discoverable_but_summary_readable_false_is_marked",
      nosum.get("summary_available") is False)

check("hidden_room_count_reported",
      isinstance(scope.get("hidden_room_count"), int) and scope["hidden_room_count"] >= 3,
      scope.get("hidden_room_count"))

report = {"isolation_root": str(tmp), "rooms": made, "checks": checks,
          "passed": all(c["ok"] for c in checks),
          "failed": [c for c in checks if not c["ok"]]}
Path(sys.argv[1]).write_text(json.dumps(report, indent=2, ensure_ascii=False),
                             encoding="utf-8")
print(json.dumps({"passed": report["passed"], "checks": len(checks),
                  "failed": report["failed"]}, indent=2, ensure_ascii=False))
