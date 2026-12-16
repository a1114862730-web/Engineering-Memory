"""Authenticated, bounded reads of original receipt sections, never raw envelopes."""
import hashlib
import json
from pathlib import Path
import re

from ingestion.evidence_store import EvidenceStore
from ingestion.receipt import _receipt_dir
from ingestion.sensitivity import (
    INTERNAL, PUBLIC_SAFE, SEMANTIC_SAFE, UNKNOWN_REVIEW_REQUIRED, classify_structured_source,
)
from runtime.jcs import canonical_json

from .gateway_contracts import EMBEDDED_MEMORY_REF, GatewayError, sanitize_remote
from .receipt_schema import CONTENT_SECTIONS
from .submission_identity import _bound_commit_evidence


_PAGE = 3072  # Unicode code points, at most 12 KiB of UTF-8 before transport quoting
_VIEW = "decision_materials"
_MATERIALS = ("decisions", "verification", "evidence", "facts", "constraints",
              "unresolved", "applicability")
_MEMORY = re.compile(r"MEM-[0-7][0-9A-HJKMNP-TV-Z]{25}")
_LOCAL = re.compile(r"\\|[a-zA-Z]:/|(?<![a-zA-Z0-9_.-])/\S|file://", re.IGNORECASE)


def _gap():
    raise GatewayError("RECEIPT_CONTENT_UNAVAILABLE", "no verified visible source",
                       status="EVIDENCE_GAP")


def load_source_json(data):
    """Reject ambiguous fields, including nested evidence and envelope metadata."""
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate source field")
        return obj
    return json.loads(data, object_pairs_hook=unique)


def _verify_source_report(report, refs, prov, size, candidate):
    # This read path admits exactly one origin and one provenance. A recorded
    # file path belongs to the old installation and is never an input here.
    evidence = report["evidence"]
    envelope = report["envelope"]
    if (evidence["content_hash"] != prov["content_hash"]
            or evidence["verify"] is not True or type(evidence["bytes"]) is not int
            or evidence["bytes"] != size or evidence.get("attachments", []) != []
            or report.get("additional_ingestion_ids", []) != []
            or envelope["ingestion_id"] != refs["ingestion_id"]
            or envelope["requested_room_id"] != prov["room_scope"]
            or envelope["source_content_hash"] != prov["content_hash"]
            or any(envelope[k] != prov[k] for k in ("source_type", "source_ref", "source_revision"))):
        _gap()
    rows = report["candidates"]
    if (len(rows) != 2 or {r["entity_id"]: (r["entity_type"], r.get("claim")) for r in rows} != {
            refs["memory_id"]: ("MEMORY", candidate["claim"]),
            refs["provenance_id"]: ("PROVENANCE", None)}):
        _gap()


def verify_source_commit(root, canon, candidate, prov, receipt):
    refs = candidate["canonical_refs"]
    iid = refs["ingestion_id"]
    content_hash = prov["content_hash"]
    raw = canonical_json(receipt).encode("utf-8")
    if (hashlib.sha256(raw).hexdigest() != content_hash
            or EvidenceStore(root).load(content_hash) != raw):
        _gap()

    # Check the persisted commit report independently of the candidate's copy.
    path = Path(_receipt_dir(root)) / (iid + ".json")
    if path.resolve(strict=True) != path or not path.is_file():
        _gap()
    with path.open("rb") as stream:
        data = stream.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024:
        _gap()
    report = load_source_json(data)
    evidence = _bound_commit_evidence(report, iid)
    if not evidence:
        _gap()
    _verify_source_report(report, refs, prov, len(raw), candidate)
    checkpoint, expected = evidence
    revision = refs["canonical_revision"]
    bound = canon.engine.checkpoints.get_by_digest(revision.removeprefix("journal:"))
    if (not bound or bound["checkpoint_id"] != refs["checkpoint_id"]
            or revision != "journal:" + bound["checkpoint_digest"]
            or checkpoint["canonical_revision"] != revision
            or checkpoint["checkpoint_id"] != refs["checkpoint_id"]):
        _gap()
    events = [ev for ev in canon.engine.journal.events_for_actor(
        "ingestion:" + iid, bound["last_event_sequence"]) if ev["event_type"] == "ENTITY_CREATED"]
    created = {ev["payload"]["entity_id"]: ev["payload"]["entity"] for ev in events}
    origin = created[refs["memory_id"]]
    if (len(created) != len(events) or set(created) != expected
            or [ev["event_id"] for ev in events] != report["journal"]["event_ids"]
            or any(created[refs["provenance_id"]][key] != prov[key] for key in (
                "content_hash", "source_type", "source_revision", "source_ref", "room_scope"))
            or origin["room_id"] != candidate["room_id"] or origin["authority_scope"] != "ROOM"
            or origin["claim"] != candidate["claim"]
            or origin["sensitivity_class"] != candidate["sensitivity"]["canonical"]
            or origin["provenance_refs"] != [refs["provenance_id"]]):
        _gap()


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _report_safety(receipt, admitted):
    # Only the whole, already bound report can confirm an INTERNAL marker
    # outside the requested section. Scan once per read, even for a composite.
    if admitted["class"] == INTERNAL and admitted["canonical"] == INTERNAL:
        return classify_structured_source(receipt, source_type="AGENT_REPORT")
    return None


def _checked_text(canon, room, value, admitted, *, report_safety=None):
    # Always check the complete structured section before cutting it. Withhold
    # a changed section rather than labeling a redaction as original evidence.
    safety = classify_structured_source(value)
    if safety["decision"] != SEMANTIC_SAFE or sanitize_remote(value, receipt_item=True) != value:
        _gap()
    if safety["classification"] == UNKNOWN_REVIEW_REQUIRED:
        if admitted["canonical"] != INTERNAL:
            _gap()
        if admitted["class"] == INTERNAL:
            if (not report_safety or report_safety["decision"] != SEMANTIC_SAFE
                    or report_safety["classification"] != INTERNAL):
                _gap()
        elif admitted["class"] != UNKNOWN_REVIEW_REQUIRED:
            _gap()
    elif safety["classification"] not in (PUBLIC_SAFE, INTERNAL):
        _gap()
    for text in _strings(value):
        if _LOCAL.search(text) or sanitize_remote(text, receipt_item=True) != text:
            _gap()
    text = canonical_json(value)
    for mid in set(EMBEDDED_MEMORY_REF.findall(text)):
        if not _MEMORY.fullmatch(mid):
            _gap()
        mem = canon.get_entity(mid) or {}
        if (mem.get("memory_id") != mid or mem.get("room_id") != room or mem.get("status") != "ACTIVE"
                or mem.get("authority_scope") != "ROOM"
                or mem.get("sensitivity_class") not in ("PUBLIC", "INTERNAL")):
            _gap()
    return text


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _page(result, text, section, cursor):
    digest = _hash(text)
    binding = canonical_json([result["memory_id"], result["source_sha256"], section, digest])

    def continuation(pos):
        return str(pos) + "." + _hash(binding + "." + str(pos))

    offset = 0
    if cursor is not None:
        if not isinstance(cursor, str) or not re.fullmatch(r"[1-9][0-9]{0,6}\.[a-f0-9]{64}", cursor):
            _gap()
        offset = int(cursor.partition(".")[0])
        if offset >= len(text) or offset % _PAGE or cursor != continuation(offset):
            _gap()
    end = min(len(text), offset + _PAGE)
    return dict(result, section=section, section_sha256=digest, total_chars=len(text),
                offset=offset, text=text[offset:end], complete=end == len(text),
                next_cursor=None if end == len(text) else continuation(end))


def read_section(gateway, canon, project, room, identifier, section, cursor):
    """Caller holds the current authenticated project view and rechecks it after each page."""
    try:
        if not isinstance(identifier, str):
            _gap()
        mid = identifier
        if re.fullmatch(r"EFR-[0-9A-F]{32}", identifier):
            with gateway._source_lookup_lock:
                matches = gateway.read_candidate_store().by_receipt_id(identifier)
            if len(matches) != 1 or matches[0]["project_id"] != project:
                _gap()
            mid = matches[0]["canonical_refs"]["memory_id"]
        if not _MEMORY.fullmatch(mid):
            _gap()
        bound = gateway._bound_report(canon, mid, room, project)
        if not bound:
            _gap()
        receipt, digest, candidate, prov = bound
        if identifier not in (mid, receipt["receipt_id"]):
            _gap()
        fields = {name: receipt[name] for name in CONTENT_SECTIONS}
        if "applicability" in receipt["extensions"]:
            fields["applicability"] = receipt["extensions"]["applicability"]
        result = dict(verification_scope="SOURCE_BINDING_ONLY", memory_id=mid,
                      receipt_id=receipt["receipt_id"], receipt_digest=digest,
                      provenance_id=prov["provenance_id"], source_sha256=prov["content_hash"],
                      committed_revision=candidate["canonical_refs"]["canonical_revision"])
        if section is None and cursor is None:
            return dict(result, sections=list(fields), views=[_VIEW])
        admitted = candidate["sensitivity"]
        report_safety = _report_safety(receipt, admitted)
        if section == _VIEW:
            # One source, never join by topic or infer which test proves which claim.
            # Screen every member before returning any text or member fingerprints.
            parts = {name: fields[name] for name in _MATERIALS if name in fields}
            hashes = {name: _hash(_checked_text(canon, room, value, admitted, report_safety=report_safety))
                      for name, value in parts.items()}
            gaps = ["EMPTY_" + name.upper() for name in ("decisions", "verification", "evidence")
                    if not parts[name]]
            result.update(association="SAME_RECEIPT_ONLY", field_sha256=hashes, gaps=gaps,
                          support_assessed=False, action_permission="NONE")
            return _page(result, canonical_json(parts), section, cursor)
        if section not in fields:
            _gap()
        text = _checked_text(canon, room, fields[section], admitted, report_safety=report_safety)
        return _page(result, text, section, cursor)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        _gap()
