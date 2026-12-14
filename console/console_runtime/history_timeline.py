"""A revision-bound index of receipt history. Never choose the current rule."""
from collections import defaultdict, deque
from graphlib import CycleError, TopologicalSorter
import hmac
import re
import secrets

from runtime.jcs import canonical_json

from .epistemic import _relation_provenance_verified, relation_visible
from .gateway_contracts import GatewayError
from .recall import (_history_header, _history_ids, _observation_instant,
                     _validate_history_filter, RecallError)


_KINDS = {"SUPERSEDES", "CONTRADICTS", "INVALIDATES"}
_MID = re.compile(r"MEM-[0-7][0-9A-HJKMNP-TV-Z]{25}")
_PAGE_KEY = secrets.token_bytes(32)  # Process-local, never a substitute for authorization.


def _invalid():
    raise GatewayError("INVALID_TIMELINE", "use one exact memory ID or a structured history filter")


def _cursor(base, offset):
    signature = hmac.digest(_PAGE_KEY, (base + ":" + str(offset)).encode(), "sha256")
    return "%d.%s" % (offset, signature.hex())


def _position(cursor, base):
    if cursor is None:
        return 0
    if isinstance(cursor, str) and re.fullmatch(r"[1-9][0-9]{0,14}\.[a-f0-9]{64}", cursor):
        offset = int(cursor.partition(".")[0])
        if hmac.compare_digest(cursor, _cursor(base, offset)):
            return offset
    raise GatewayError("TIMELINE_RESTART_REQUIRED", "restart this history query without the cursor")


def _time_key(item, basis):
    instant = _observation_instant(item[basis + "_at"])
    return (instant is None, instant, item["memory_id"])


def timeline(canon, project, room, actor, *, identifier, filters, cursor, limit):
    """Return identifiers and explicit links. Text stays behind receipt readback."""
    if (identifier is None) == (filters is None) or type(limit) is not int or limit < 1:
        _invalid()
    if identifier is not None:
        if not isinstance(identifier, str) or not _MID.fullmatch(identifier):
            _invalid()
        memory = canon.get_entity(identifier) or {}
        seeds = {identifier} if (memory.get("memory_id") == identifier
                                 and memory.get("room_id") == room
                                 and memory.get("sensitivity_class") in ("PUBLIC", "INTERNAL")) else set()
    else:
        try:
            filters = _validate_history_filter(filters)
        except RecallError:
            _invalid()
        seeds = _history_ids(canon, {room}, filters)
    limit = min(limit, 12)
    basis = (filters or {}).get("time_basis", "observed")
    base = canonical_json([1, actor, project, room, canon.canonical_revision(),
                           identifier, filters, limit])
    offset = _position(cursor, base)
    if offset % limit:
        _invalid()
    if not seeds:
        raise GatewayError("NO_VISIBLE_HISTORY", "no match in the active project room",
                           status="EVIDENCE_GAP")

    by_end = defaultdict(list)
    for rel in canon.entities_by_type("RELATION"):
        if rel["status"] == "ACTIVE" and rel["relation_type"] in _KINDS:
            for key in ("from_entity_id", "to_entity_id"):
                by_end[rel[key]].append(rel)

    seen = set(seeds)
    pending = deque(seeds)
    checked = set()
    edges = []
    successors = defaultdict(set)
    gaps = set()
    while pending:
        for rel in by_end[pending.popleft()]:
            key = rel["relation_id"]
            if key in checked:
                continue
            checked.add(key)
            src, dst = rel["from_entity_id"], rel["to_entity_id"]
            if (not _MID.fullmatch(src) or not _MID.fullmatch(dst)
                    or not relation_visible(canon, rel, {room})):
                continue
            for mid in (src, dst):
                if mid not in seen:
                    pending.append(mid)
                    seen.add(mid)
            kind = rel["relation_type"]
            verified = _relation_provenance_verified(canon, rel, {room})
            if not verified:
                gaps.add("RELATION_SOURCE_UNVERIFIED")
            if kind == "SUPERSEDES":
                successors[dst].add(src)
            else:
                gaps.add("CONFLICT_OR_INVALIDATION")
            edge = dict(relation_id=key, relation_type=kind, from_entity_id=src,
                        to_entity_id=dst, relation_provenance_verified=verified)
            for field in ("valid_from", "valid_to"):
                stamp = rel.get(field)
                if stamp is not None:
                    if _observation_instant(stamp) and len(stamp) <= 64:
                        edge[field] = stamp
                    else:
                        gaps.add("INVALID_RELATION_TIME")
            edges.append(edge)
    if any(len(items) > 1 for items in successors.values()):
        gaps.add("BRANCH")
    try:
        TopologicalSorter(successors).prepare()
    except CycleError:
        gaps.add("CYCLE")

    nodes = []
    for mid in seen:
        mem = canon.get_entity(mid)
        observed = (_history_header(mem) or {}).get("observation_observed_at")
        created = mem.get("created_at")
        # Keep both clocks separate, even for a late entry or an undated source.
        node = dict(memory_id=mid, observed_at=observed if _observation_instant(observed) and len(observed) <= 64 else None,
                    created_at=created if _observation_instant(created) and len(created) <= 64 else None,
                    matched=mid in seeds, stored_status=mem["status"])
        if node[basis + "_at"] is None:
            gaps.add("UNDATED")
        if mem["status"] == "DISPUTED":
            gaps.add("CONFLICT_OR_INVALIDATION")
        nodes.append(node)
    nodes.sort(key=lambda row: _time_key(row, basis))
    edges.sort(key=lambda row: row["relation_id"])
    count = len(nodes) + len(edges)
    if offset >= count:
        _invalid()
    end = min(offset + limit, count)
    return dict(coverage="ACTIVE_PROJECT_ROOM_MATCHES_AND_EXPLICIT_MEMORY_LINKS",
                time_basis=basis, order="ASCENDING_UNDATED_LAST", matched_count=len(seeds),
                memory_count=len(nodes), relation_count=len(edges), offset=offset,
                memories=nodes[offset:end],
                relations=edges[max(0, offset-len(nodes)):max(0, end-len(nodes))],
                gaps=sorted(gaps), auto_winner_selected=False, action_permission="NONE",
                present_applicability="NEEDS_REVERIFY", page_set_complete=end == count,
                next_cursor=None if end == count else _cursor(base, end))
