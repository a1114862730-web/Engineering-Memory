"""EMH_EVIDENCE_SET_V1 logical mapping contract tests.

An Evidence Set stores only canonical JSON references to immutable EvidenceStore
objects.  Member bytes remain solely in the existing content-addressed store.
"""
import copy
import hashlib
import json
from pathlib import Path

import pytest

from ingestion.envelope import build_envelope
from ingestion.evidence_set import EvidenceSet, EvidenceSetError
from ingestion.evidence_store import EvidenceStore
from runtime.jcs import canonical_json


OBSERVED_AT = "2026-08-31T13:26:42.4065927Z"


def _snapshot(store, raw, *, filename="member.bin"):
    envelope = build_envelope(
        raw,
        source_ref="<OS_TEMP>/auth3/" + filename,
        source_type="DOCUMENT",
        requested_room_id="ROOM-TEST",
        producer="INGESTOR",
        adapter_id="local-file-adapter-v1",
        adapter_version="0.1.0",
        source_filename=filename,
        source_revision="test-revision",
        received_at="2026-08-31T13:26:42.406Z",
    )
    return store.snapshot(envelope)["content_hash"]


def _member(artifact_id, digest, size, *,
            media_type="application/x-ndjson", eligible=True,
            locator=None, logical_name=None, classification=None):
    return {
        "artifact_id": artifact_id,
        "logical_name": logical_name or artifact_id.replace("_", " "),
        "evidence_sha256": digest,
        "size_bytes": size,
        "media_type": media_type,
        "classification": classification or "SANITIZED_DIAGNOSTIC",
        "transform": "NONE",
        "support_attachment_eligible": eligible,
        "observed_at": OBSERVED_AT,
        "source_locator_sanitized": locator or (
            "<OS_TEMP>/auth3/" + artifact_id + ".bin"),
    }


def _manifest(members):
    return {
        "evidence_set_version": "EMH_EVIDENCE_SET_V1",
        "set_type": "EXTERNAL_SUPPORT_EVIDENCE",
        "project_id": "project:engineering-memory",
        "goal_id": "GOAL-EMH-UNIVERSAL-AI-ACCESS-LIFECYCLE-1",
        "title": "AUTH-3 OpenAI Hosted Tunnel OAuth boundary evidence",
        "members": members,
    }


def _created_set_id(created):
    assert isinstance(created, dict)
    assert created["evidence_set_complete"] is True
    assert created["evidence_set_id"] == created["manifest_sha256"]
    assert isinstance(created["manifest"], dict)
    assert isinstance(created["member_records"], list)
    assert isinstance(created["evidence_record"], dict)
    assert (created["evidence_record"]["content_hash"]
            == created["evidence_set_id"])
    return created["evidence_set_id"]


def _entry_hashes(store):
    return {entry["content_hash"] for entry in store.entries()}


def test_canonical_bytes_are_jcs_plus_one_lf_and_members_are_sorted(tmp_path):
    store = EvidenceStore(str(tmp_path))
    alpha = b"alpha trace\n"
    zulu = b"zulu trace\n"
    alpha_hash = _snapshot(store, alpha, filename="alpha.jsonl")
    zulu_hash = _snapshot(store, zulu, filename="zulu.jsonl")
    unsorted_manifest = _manifest([
        _member("zulu", zulu_hash, len(zulu)),
        _member("alpha", alpha_hash, len(alpha)),
    ])
    sorted_manifest = _manifest([
        _member("alpha", alpha_hash, len(alpha)),
        _member("zulu", zulu_hash, len(zulu)),
    ])

    evidence_set = EvidenceSet(store)
    first = evidence_set.canonical_bytes(unsorted_manifest)
    replay = evidence_set.canonical_bytes(sorted_manifest)

    assert first == replay
    assert first.endswith(b"\n")
    assert not first.endswith(b"\n\n")
    decoded = json.loads(first.decode("utf-8"))
    assert [item["artifact_id"] for item in decoded["members"]] == [
        "alpha", "zulu"]
    assert first == (canonical_json(decoded) + "\n").encode("utf-8")


def test_create_has_deterministic_manifest_hash_identity_and_verify(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw_a = b"first member\n"
    raw_b = b"second member\n"
    hash_a = _snapshot(store, raw_a, filename="a.jsonl")
    hash_b = _snapshot(store, raw_b, filename="b.jsonl")
    evidence_set = EvidenceSet(store)
    manifest = _manifest([
        _member("b", hash_b, len(raw_b)),
        _member("a", hash_a, len(raw_a)),
    ])

    canonical = evidence_set.canonical_bytes(manifest)
    expected = hashlib.sha256(canonical).hexdigest()
    first_id = _created_set_id(evidence_set.create(manifest))
    replay_id = _created_set_id(evidence_set.create(
        _manifest(list(reversed(manifest["members"])))))

    assert first_id == expected
    assert replay_id == expected
    assert store.load(expected) == canonical
    verified = evidence_set.verify(expected)
    assert _created_set_id(verified) == expected
    assert [item["artifact_id"] for item in verified["manifest"]["members"]] \
        == ["a", "b"]
    assert len(verified["member_records"]) == 2


@pytest.mark.parametrize("location", ["top", "member"])
def test_unknown_fields_are_rejected(tmp_path, location):
    store = EvidenceStore(str(tmp_path))
    raw = b"closed set\n"
    digest = _snapshot(store, raw)
    manifest = _manifest([_member("trace", digest, len(raw))])
    if location == "top":
        manifest["unexpected"] = "forbidden"
    else:
        manifest["members"][0]["unexpected"] = "forbidden"

    with pytest.raises(EvidenceSetError):
        EvidenceSet(store).canonical_bytes(manifest)


@pytest.mark.parametrize("field", [
    "artifact_id", "logical_name", "evidence_sha256", "size_bytes",
    "media_type", "classification", "transform",
    "support_attachment_eligible", "observed_at",
    "source_locator_sanitized",
])
def test_missing_member_fields_are_rejected(tmp_path, field):
    store = EvidenceStore(str(tmp_path))
    raw = b"required fields\n"
    digest = _snapshot(store, raw)
    manifest = _manifest([_member("trace", digest, len(raw))])
    del manifest["members"][0][field]

    with pytest.raises(EvidenceSetError):
        EvidenceSet(store).canonical_bytes(manifest)


def test_duplicate_artifact_id_is_rejected(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw_a = b"a"
    raw_b = b"b"
    hash_a = _snapshot(store, raw_a, filename="a.bin")
    hash_b = _snapshot(store, raw_b, filename="b.bin")
    attacker_artifact_id = "attackerArtifactSentinel"
    manifest = _manifest([
        _member(attacker_artifact_id, hash_a, len(raw_a)),
        _member(attacker_artifact_id, hash_b, len(raw_b)),
    ])

    with pytest.raises(EvidenceSetError) as raised:
        EvidenceSet(store).canonical_bytes(manifest)
    assert attacker_artifact_id not in str(raised.value)
    assert "DUPLICATE_ARTIFACT_ID" in str(raised.value)


def test_duplicate_evidence_hash_is_rejected(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"one object cannot silently be two members"
    digest = _snapshot(store, raw)
    manifest = _manifest([
        _member("first", digest, len(raw)),
        _member("second", digest, len(raw)),
    ])

    with pytest.raises(EvidenceSetError) as raised:
        EvidenceSet(store).canonical_bytes(manifest)
    assert digest not in str(raised.value)
    assert "DUPLICATE_EVIDENCE_SHA256" in str(raised.value)


def test_missing_member_rejects_without_creating_manifest(tmp_path):
    store = EvidenceStore(str(tmp_path))
    missing_raw = b"not stored"
    missing_hash = hashlib.sha256(missing_raw).hexdigest()
    manifest = _manifest([
        _member("missing", missing_hash, len(missing_raw)),
    ])
    before = _entry_hashes(store)

    with pytest.raises(EvidenceSetError) as raised:
        EvidenceSet(store).create(manifest)

    assert _entry_hashes(store) == before
    assert missing_hash not in str(raised.value)
    assert "missing" not in str(raised.value).lower()
    assert "MEMBER_OBJECT_INVALID" in str(raised.value)


def test_corrupt_member_rejects_without_creating_manifest(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"original member bytes"
    digest = _snapshot(store, raw)
    manifest = _manifest([_member("trace", digest, len(raw))])
    member_path = Path(store.dir) / digest / "source.bin"
    member_path.write_bytes(b"corrupt member bytes!")
    before = _entry_hashes(store)

    with pytest.raises(EvidenceSetError):
        EvidenceSet(store).create(manifest)

    assert _entry_hashes(store) == before


def test_member_size_mismatch_rejects_without_creating_manifest(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"exact size"
    digest = _snapshot(store, raw)
    manifest = _manifest([_member("trace", digest, len(raw) + 1)])
    before = _entry_hashes(store)

    with pytest.raises(EvidenceSetError):
        EvidenceSet(store).create(manifest)

    assert _entry_hashes(store) == before


@pytest.mark.parametrize("locator", [
    r"C:\Users\Administrator\trace.jsonl",
    "file:///C:/Users/Administrator/trace.jsonl",
    "/home/alice/trace.jsonl",
    "<OS_TEMP>/C:/Users/Administrator/trace.jsonl",
    "<OS_TEMP>/Users/Administrator/trace.jsonl",
    "content-ref:sha256:not-a-hash",
    "urn:emh:C:/Users/Administrator/trace.jsonl",
])
def test_absolute_local_source_locator_is_rejected(tmp_path, locator):
    store = EvidenceStore(str(tmp_path))
    raw = b"portable locator"
    digest = _snapshot(store, raw)
    manifest = _manifest([
        _member("trace", digest, len(raw), locator=locator),
    ])

    with pytest.raises(EvidenceSetError):
        EvidenceSet(store).canonical_bytes(manifest)


@pytest.mark.parametrize(("location", "unsafe"), [
    ("title", "Captured at C:/Users/Administrator/trace.jsonl"),
    ("logical_name", "/home/alice/trace.jsonl"),
    ("title", "local_username=Administrator"),
    ("title", "Windows Credential Manager target"),
    ("title", "credential-carrier value"),
    ("title", "EMH/WEB_CHATGPT"),
    ("title", "Authorization%3DBearer%20abcdefghijklmnop"),
    ("title", "Authorization%0A%3DBearer%20abcdefghijklmnop"),
    ("title", "Ａｕｔｈｏｒｉｚａｔｉｏｎ：Bearer abcdefghijklmnop"),
    ("locator", "<OS_TEMP>/%43%3A/%55sers/%41dministrator/trace.jsonl"),
    ("locator", "<OS_TEMP>/%2543%253A/%2555sers/%2541dministrator/trace.jsonl"),
])
def test_manifest_privacy_gate_rejects_normalized_view_bypasses(
        tmp_path, location, unsafe):
    store = EvidenceStore(str(tmp_path))
    raw = b"sanitized trace"
    digest = _snapshot(store, raw)
    member = _member("trace", digest, len(raw))
    manifest = _manifest([member])
    if location == "title":
        manifest["title"] = unsafe
    elif location == "logical_name":
        member["logical_name"] = unsafe
    else:
        member["source_locator_sanitized"] = unsafe

    with pytest.raises(EvidenceSetError) as raised:
        EvidenceSet(store).canonical_bytes(manifest)

    diagnostic = str(raised.value)
    assert "Administrator" not in diagnostic
    assert "abcdefghijklmnop" not in diagnostic


@pytest.mark.parametrize("title", [
    "State: stable",
    "system state healthy",
    "nonce handling reviewed",
    "code challenge handling reviewed",
])
def test_ordinary_oauth_parameter_prose_is_not_a_secret(tmp_path, title):
    store = EvidenceStore(str(tmp_path))
    raw = b"state transition evidence\n"
    digest = _snapshot(store, raw)
    manifest = _manifest([_member("state_trace", digest, len(raw))])
    manifest["title"] = title

    canonical = EvidenceSet(store).canonical_bytes(manifest)

    assert title.encode("utf-8") in canonical


@pytest.mark.parametrize("title", [
    "state=abcdefghijklmnop",
    "state=x",
    "nonce=abc",
    "code_challenge=z",
    '"state": "x"',
    "NONCE: abcdefghijklmnop",
    "code_challenge=abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG",
])
def test_sensitive_oauth_parameter_assignments_are_rejected(tmp_path, title):
    store = EvidenceStore(str(tmp_path))
    raw = b"sanitized trace"
    digest = _snapshot(store, raw)
    manifest = _manifest([_member("trace", digest, len(raw))])
    manifest["title"] = title

    with pytest.raises(EvidenceSetError):
        EvidenceSet(store).canonical_bytes(manifest)


def test_unknown_field_diagnostic_never_echoes_attacker_key(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"closed set"
    digest = _snapshot(store, raw)
    manifest = _manifest([_member("trace", digest, len(raw))])
    attacker_key = "attacker_controlled_unknown_key"
    manifest[attacker_key] = "ordinary value"

    with pytest.raises(EvidenceSetError) as raised:
        EvidenceSet(store).canonical_bytes(manifest)

    assert attacker_key not in str(raised.value)
    assert "unknown_count=1" in str(raised.value)


def test_structured_secret_marker_is_rejected(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"sanitized trace"
    digest = _snapshot(store, raw)
    manifest = _manifest([_member(
        "trace", digest, len(raw),
        locator="<OS_TEMP>/trace.jsonl?access_token=secret-value",
    )])

    with pytest.raises(EvidenceSetError):
        EvidenceSet(store).canonical_bytes(manifest)


@pytest.mark.parametrize("marker", [
    "Authorization=secret-value",
    "Cookie=secret-value",
])
def test_authorization_and_cookie_equal_markers_are_rejected(tmp_path, marker):
    store = EvidenceStore(str(tmp_path))
    raw = b"sanitized trace"
    digest = _snapshot(store, raw)
    manifest = _manifest([_member("trace", digest, len(raw))])
    manifest["title"] = marker

    with pytest.raises(EvidenceSetError):
        EvidenceSet(store).canonical_bytes(manifest)


def test_natural_language_state_is_not_misclassified_as_secret(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"state transition evidence\n"
    digest = _snapshot(store, raw)
    manifest = _manifest([_member(
        "state_trace", digest, len(raw),
        logical_name="OAuth state transition trace",
        locator="<PROJECT_ROOT>/state/trace.jsonl",
    )])
    manifest["title"] = "State remained observable during the trigger window"

    evidence_set = EvidenceSet(store)
    canonical = evidence_set.canonical_bytes(manifest)
    set_id = _created_set_id(evidence_set.create(manifest))

    assert b"State remained observable" in canonical
    assert _created_set_id(evidence_set.verify(set_id)) == set_id


def test_pe_member_must_not_be_support_attachment_eligible(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"MZ" + b"\x00" * 62
    digest = _snapshot(store, raw, filename="observer.exe")
    manifest = _manifest([_member(
        "observer_binary", digest, len(raw),
        media_type="application/vnd.microsoft.portable-executable",
        eligible=True,
        classification="INTERNAL_REPRODUCIBILITY_PROVENANCE",
    )])

    with pytest.raises(EvidenceSetError):
        EvidenceSet(store).create(manifest)


def test_mz_member_cannot_bypass_with_false_media_type(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"MZ" + b"\x00" * 62
    digest = _snapshot(store, raw, filename="mislabelled.bin")
    manifest = _manifest([_member(
        "observer_binary", digest, len(raw),
        media_type="application/octet-stream",
        eligible=True,
        classification="INTERNAL_REPRODUCIBILITY_PROVENANCE",
    )])

    with pytest.raises(EvidenceSetError) as raised:
        EvidenceSet(store).create(manifest)

    assert "observer_binary" not in str(raised.value)
    assert "MEMBER_ATTACHMENT_POLICY_REJECTED" in str(raised.value)


def test_pe_member_with_attachment_false_is_valid(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"MZ" + b"\x00" * 62
    digest = _snapshot(store, raw, filename="observer.exe")
    manifest = _manifest([_member(
        "observer_binary", digest, len(raw),
        media_type="application/vnd.microsoft.portable-executable",
        eligible=False,
        classification="INTERNAL_REPRODUCIBILITY_PROVENANCE",
    )])

    set_id = _created_set_id(EvidenceSet(store).create(manifest))

    assert _created_set_id(EvidenceSet(store).verify(set_id)) == set_id


def test_manifest_embeds_no_member_bytes_and_creates_no_duplicate_raw_object(
        tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"UNIQUE-RAW-MEMBER-SENTINEL\x00\xff\x01"
    digest = _snapshot(store, raw, filename="diagnostic.bin")
    manifest = _manifest([_member(
        "diagnostic", digest, len(raw),
        media_type="application/octet-stream", eligible=False,
        classification="INTERNAL_REPRODUCIBILITY_PROVENANCE",
    )])
    evidence_set = EvidenceSet(store)
    canonical = evidence_set.canonical_bytes(manifest)

    set_id = _created_set_id(evidence_set.create(manifest))

    assert raw not in canonical
    assert _entry_hashes(store) == {digest, set_id}
    assert store.total_bytes() == len(raw) + len(canonical)
    assert store.load(digest) == raw


def test_partial_member_presence_never_creates_complete_set(tmp_path):
    store = EvidenceStore(str(tmp_path))
    retained = b"valid independently retained member"
    absent = b"member whose ingest failed"
    retained_hash = _snapshot(store, retained, filename="retained.jsonl")
    absent_hash = hashlib.sha256(absent).hexdigest()
    manifest = _manifest([
        _member("retained", retained_hash, len(retained)),
        _member("absent", absent_hash, len(absent)),
    ])
    ordered = copy.deepcopy(manifest)
    ordered["members"] = sorted(
        ordered["members"], key=lambda item: item["artifact_id"])
    prospective_set_id = hashlib.sha256(
        (canonical_json(ordered) + "\n").encode("utf-8")).hexdigest()

    with pytest.raises(EvidenceSetError):
        EvidenceSet(store).create(manifest)

    assert store.has(retained_hash)
    assert not store.has(absent_hash)
    assert not store.has(prospective_set_id)
    assert _entry_hashes(store) == {retained_hash}


def test_verify_fails_after_member_corruption(tmp_path):
    store = EvidenceStore(str(tmp_path))
    raw = b"member later corrupted"
    digest = _snapshot(store, raw)
    evidence_set = EvidenceSet(store)
    manifest = _manifest([_member("trace", digest, len(raw))])
    set_id = _created_set_id(evidence_set.create(manifest))
    (Path(store.dir) / digest / "source.bin").write_bytes(b"tampered")

    with pytest.raises(EvidenceSetError):
        evidence_set.verify(set_id)
