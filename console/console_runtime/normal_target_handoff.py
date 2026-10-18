"""Bounded LAB rehearsal of an honest NORMAL -> fixed-target rollout handoff.

The public production entry is closed. This does not issue an Owner permit.
The LAB entry only serves the explicitly authorized synthetic task root. All
control persistence still belongs to Installation.save. No NORMAL upgrade record
is created and subsequently hidden; the new operation retains the exact source
and card in its immutable operation directory before reserving the old source.
"""
import copy
import json
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import committed_upgrade as u

SCHEMA = "EMH_NORMAL_FIXED_TARGET_LAB_CARD_V1"
PERSONAL_SCHEMA = "EMH_NORMAL_FIXED_TARGET_PERSONAL_CARD_V1"
MANAGED_PERSONAL_SCHEMA = "EMH_NORMAL_FIXED_TARGET_PRIVATE_PERSONAL_CARD_V1"
INTENTS = ("V2_NORMAL_COMPAT_BIND",)
LAB_ROOT = Path("C:/Users/Administrator/EMH-G14-Qualified-20261007/MCA03/repair/runs")
TARGET = {
    "source_commit": "cc88b8a31220a45334fa1762d5e1b50c6655ce38",
    "source_tree": "fc6c94e7f5653712eac532356c98915755d29bf8",
    "archive_sha256": "e8212f48679bbe7031e74485964cdafa6a60f4d0ab5ee7792b0737158f12af5f",
    "manifest_sha256": "e6bdf2c9594b32644fd033d90505555bf8f195204b13f1e51a567c2d3d69ad87",
    "descriptor_sha256": "d7cfb2f92a001ec5b9e638625be3710e848abb6d11c55085e5a39732d3e30ad3",
}
_PROOF = ContextVar("normal_target_handoff_proof", default=None)


def production_request(*args, **kwargs):
    # A proposal is structurally inspectable but never a production capability.
    from . import owner_forward_permit as permit
    request = args[-1] if args else kwargs.get("request")
    if isinstance(request, dict) and request.get("schema") == permit.NORMAL_REQUEST_SCHEMA:
        try:
            permit.consume_production_permit(request)
        except permit.OwnerPermitError as exc:
            u.error(exc.code)
    u.error("LAB_QUALIFIED_PERMIT_NOT_PRODUCTION_AUTHORITY")


def inspect_management_source(source_root, source_manifest, manifest_sha256, target_root):
    """Read only: prove loaded source bytes; explicitly withhold release authority.

    The pinned source manifest is a caller-supplied identity constraint, not an
    issuer witness. Formal admission still requires the private carrier gate.
    No Installation, Scheduler, carrier process or production root is created.
    """
    import stat
    from . import artifact_verification as artifacts
    paths = [Path(v) for v in (source_root, source_manifest, target_root)]
    for p in paths:
        if not p.is_absolute():
            u.error("MANAGEMENT_ABSOLUTE_PATH_REQUIRED")
        for node in (p, *p.parents):
            if node.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                u.error("MANAGEMENT_PATH_ALIAS_REJECTED")
    source, manifest, target = [p.resolve() for p in paths]
    if source == target or source.is_relative_to(target) or target.is_relative_to(source):
        u.error("MANAGEMENT_TARGET_ROOT_CONFLICT")
    if (Path(__file__).resolve() != source / "console/console_runtime/normal_target_handoff.py"
            or Path(u.__file__).resolve() != source / "console/console_runtime/committed_upgrade.py"):
        u.error("NORMAL_COMPAT_MANAGEMENT_MODULE_CHANGED")
    raw = manifest.read_bytes()
    if not artifacts.valid_digest(manifest_sha256) or artifacts.digest_bytes(raw) != manifest_sha256:
        u.error("NORMAL_COMPAT_MANAGEMENT_MANIFEST_CHANGED")
    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows:
        u.error("NORMAL_COMPAT_MANAGEMENT_MANIFEST_INCOMPLETE")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"path", "bytes", "sha256"}:
            u.error("NORMAL_COMPAT_MANAGEMENT_MANIFEST_INCOMPLETE")
        name = row["path"]
        if not isinstance(name, str) or name in seen:
            u.error("NORMAL_COMPAT_MANAGEMENT_MANIFEST_INCOMPLETE")
        artifacts.member_name(name)
        p = source / name
        if not p.resolve().is_relative_to(source):
            u.error("MANAGEMENT_PATH_ALIAS_REJECTED")
        for node in (p, *p.parents):
            if node.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                u.error("MANAGEMENT_PATH_ALIAS_REJECTED")
        if (type(row["bytes"]) is not int or p.stat().st_size != row["bytes"]
                or artifacts.digest_file(p) != row["sha256"]):
            u.error("NORMAL_COMPAT_MANAGEMENT_BYTES_CHANGED")
        seen.add(name)
    required = {"console/console_runtime/normal_target_handoff.py",
                "console/console_runtime/committed_upgrade.py",
                "console/console_runtime/owner_forward_permit.py",
                "console/console_runtime/installation.py"}
    if not required <= seen:
        u.error("NORMAL_COMPAT_MANAGEMENT_MANIFEST_INCOMPLETE")
    artifacts.verify_directory(target, manifest_sha256=TARGET["manifest_sha256"],
                               require_application_identity=True)
    if (target / "console/console_runtime/normal_target_handoff.py").exists():
        u.error("MANAGEMENT_TARGET_ROOT_CONFLICT")
    return {"status": "MANAGEMENT_SOURCE_IDENTIFIED_PRODUCTION_UNQUALIFIED",
            "source_manifest_sha256": manifest_sha256, "verified_members": len(seen),
            "target_manifest_sha256": TARGET["manifest_sha256"],
            "production_execution_authorized": False, "authority_issued": False,
            "effect_performed": False,
            "missing_qualification": ["PRIVATE_MANAGEMENT_ARTIFACT", "TRUSTED_V2_OWNER_ISSUER",
                                      "DURABLE_PERMIT_CONSUMPTION", "HOST_NATIVE_QUALIFICATION"]}


def normal_projection(card):
    """Explicit target-only input to the unchanged NORMAL planning primitives.

This is not a management execution card. Its nonce commits the entire new card,
including management bytes; the old card.carrier meaning remains unchanged.
"""
    value = {k: copy.deepcopy(v) for k, v in card.items()
             if k not in ("management_carrier", "target_artifact", "scope", "store_transition")}
    value.update(schema=u.NORMAL_CARD_VERSION, carrier=copy.deepcopy(card["target_artifact"]),
                 nonce=u.control_digest(card)[:32])
    return value


def validate_card(card):
    from . import installation as i
    if (not isinstance(card, dict) or card.get("schema") not in (SCHEMA, PERSONAL_SCHEMA, MANAGED_PERSONAL_SCHEMA)
            or set(card) != (u.NORMAL_FIELDS - {"carrier"}) |
                {"management_carrier", "target_artifact", "scope", "store_transition"}
            or card.get("scope") != ({PERSONAL_SCHEMA: "PERSONAL_LOCAL_ISOLATED",
                MANAGED_PERSONAL_SCHEMA: "PERSONAL_LOCAL_QUALIFIED_MANAGEMENT"}.get(card.get("schema"), "SYNTHETIC_LAB_ONLY"))):
        u.error("NORMAL_COMPAT_CARD_INVALID")
    target = card["target_artifact"]
    if not isinstance(target, dict) or any(target.get(k) != v for k, v in TARGET.items()):
        u.error("NORMAL_COMPAT_FIXED_TARGET_CHANGED")
    management = card["management_carrier"]
    if card["schema"] == MANAGED_PERSONAL_SCHEMA:
        fields = {"source_root", "source_commit", "source_tree", "archive_path", "archive_sha256",
                  "manifest_sha256", "descriptor_path", "descriptor_sha256"}
        if (not isinstance(management, dict) or set(management) != fields
                or any(not i.artifacts.valid_digest(management[k]) for k in
                       ("archive_sha256", "manifest_sha256", "descriptor_sha256"))
                or management["archive_sha256"] == target["archive_sha256"]):
            u.error("NORMAL_COMPAT_MANAGEMENT_BINDING_INVALID")
        for key in ("source_commit", "source_tree"):
            value = management[key]
            if not isinstance(value, str) or len(value) != 40 or any(c not in "0123456789abcdef" for c in value):
                u.error("NORMAL_COMPAT_MANAGEMENT_BINDING_INVALID")
        for value in [card["control_root"], *(management[k] for k in ("source_root", "archive_path", "descriptor_path")),
                      *(target[k] for k in ("source_root", "archive_path", "descriptor_path"))]:
            if not isinstance(value, str):
                u.error("MANAGEMENT_ABSOLUTE_PATH_REQUIRED")
            path = Path(value)
            if not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts:
                u.error("MANAGEMENT_ABSOLUTE_PATH_REQUIRED")
        if Path(management["source_root"]) == Path(target["source_root"]):
            u.error("MANAGEMENT_TARGET_ROOT_CONFLICT")
    elif (not isinstance(management, dict) or set(management) != {
            "source_root", "source_manifest", "source_manifest_sha256", "qualification"}
            or management["qualification"] != ("PERSONAL_SOURCE_ONLY_NOT_RELEASE" if card["schema"] == PERSONAL_SCHEMA else "LAB_SOURCE_ONLY_NOT_RELEASE")
            or not i.artifacts.valid_digest(management["source_manifest_sha256"])
            or Path(management["source_root"]).resolve() == Path(target["source_root"]).resolve()):
        u.error("NORMAL_COMPAT_MANAGEMENT_BINDING_INVALID")
    u.validate_normal_card(normal_projection(card))
    plan = card["store_transition"]
    if (not isinstance(plan, dict) or set(plan) != {"before_sha256", "after_sha256"}
            or any(not i.artifacts.valid_digest(v) for v in plan.values())):
        u.error("NORMAL_COMPAT_STORE_PLAN_INVALID")
    return copy.deepcopy(card)


def _target_identity(manager, card):
    from . import installation as i
    if card["schema"] == MANAGED_PERSONAL_SCHEMA:
        reference = Path(card["target_artifact"]["source_root"])
        i._plain_path(reference)
        i.artifacts.verify_directory(reference, manifest_sha256=TARGET["manifest_sha256"],
                                    require_application_identity=True)
    i.artifacts.verify_archive(card["target_artifact"]["archive_path"],
        archive_sha256=TARGET["archive_sha256"], manifest_sha256=TARGET["manifest_sha256"],
        require_application_identity=True)
    if i.artifacts.digest_file(Path(card["target_artifact"]["descriptor_path"])) != TARGET["descriptor_sha256"]:
        u.error("NORMAL_COMPAT_DESCRIPTOR_CHANGED")
    i.artifacts.verify_directory(manager.root / "artifacts" / TARGET["archive_sha256"],
        manifest_sha256=TARGET["manifest_sha256"], require_application_identity=True)


def qualify_personal_management(manager, card, *, child):
    """Actual existing private carrier gate; no source-list or claimed flag substitute."""
    from . import installation as i, selected_artifact_recovery as carrier, normal_owner_authority as owner
    card = validate_card(card)
    if card["schema"] != MANAGED_PERSONAL_SCHEMA:
        u.error("PERSONAL_MANAGEMENT_CARD_REQUIRED")
    if Path(card["control_root"]) != manager.root or card["owner_sid"] != i.windows.current_sid():
        u.error("PERSONAL_INSTALLATION_CHANGED")
    m = card["management_carrier"]
    root = manager.root / "artifacts" / m["archive_sha256"]
    # Reject a source interpreter before consulting a caller-provided Git path.
    if child and (Path(sys.executable).resolve() != root / "python.exe"
            or Path(__file__).resolve() != root / "console/console_runtime/normal_target_handoff.py"
            or Path(owner.__file__).resolve() != root / "console/console_runtime/normal_owner_authority.py"):
        u.error("PERSONAL_PRIVATE_MANAGEMENT_RUNTIME_REQUIRED")
    record = manager.read()
    if record["owner_sid"] != card["owner_sid"]:
        u.error("PERSONAL_OS_OWNER_MISMATCH")
    proof = carrier.qualify_carrier(manager, record, m, child=child,
        allow_registered_worktree=True, management_images=True)
    if any(proof.get(k) != m[k] for k in ("archive_sha256", "manifest_sha256", "source_commit", "source_tree")):
        u.error("PERSONAL_MANAGEMENT_PROOF_CHANGED")
    _target_identity(manager, card)
    return proof


def operation(card):
    return u.operation(normal_projection(card))


def _lab(manager, card):
    """Scope fence, not production authority or a transferable permit."""
    from . import installation as i
    card = validate_card(card)
    root = manager.root.resolve()
    from . import owner_forward_permit as permits
    laboratory = permits.source_lab_environment()
    if laboratory is not None:
        laboratory.validate(root, module_file=__file__)
    elif not root.is_relative_to(LAB_ROOT.resolve()) or root == LAB_ROOT.resolve():
        u.error("NORMAL_COMPAT_LAB_SCOPE_REQUIRED")
    if (Path(card["control_root"]).resolve() != root
            or card["owner_sid"] != "synthetic-owner"
            or card["source_record"]["guard"]["local_write"]["initial_state"]["project_id"]
                != "project:sandbox-alpha"):
        u.error("NORMAL_COMPAT_LAB_SCOPE_REQUIRED")
    # Reject aliases before the bounded synthetic effects; do not relax ACLs.
    i._plain_path(root)
    m = card["management_carrier"]
    source = Path(m["source_root"]).resolve()
    if any(Path(module.__file__).resolve() != source / relative for module, relative in (
            (i, "console/console_runtime/installation.py"),
            (u, "console/console_runtime/committed_upgrade.py"))) or (
            Path(__file__).resolve() != source / "console/console_runtime/normal_target_handoff.py"):
        u.error("NORMAL_COMPAT_MANAGEMENT_MODULE_CHANGED")
    raw = Path(m["source_manifest"]).read_bytes()
    if i.artifacts.digest_bytes(raw) != m["source_manifest_sha256"]:
        u.error("NORMAL_COMPAT_MANAGEMENT_MANIFEST_CHANGED")
    rows = json.loads(raw)
    required = {"console/console_runtime/normal_target_handoff.py",
                "console/console_runtime/installation.py", "console/console_runtime/committed_upgrade.py"}
    seen = set()
    for row in rows:
        name = row["path"]
        path = source / name
        if (name in seen or not path.resolve().is_relative_to(source)
                or path.is_symlink() or i.artifacts.digest_file(path) != row["sha256"]
                or path.stat().st_size != row["bytes"]):
            u.error("NORMAL_COMPAT_MANAGEMENT_BYTES_CHANGED")
        seen.add(name)
    if not required <= seen:
        u.error("NORMAL_COMPAT_MANAGEMENT_MANIFEST_INCOMPLETE")
    t = card["target_artifact"]
    if i.artifacts.digest_file(Path(t["descriptor_path"])) != t["descriptor_sha256"]:
        u.error("NORMAL_COMPAT_DESCRIPTOR_CHANGED")
    manifest = i.artifacts.verify_archive(t["archive_path"], archive_sha256=t["archive_sha256"],
                                          manifest_sha256=t["manifest_sha256"])
    if any(manifest["source"][key] != t["source_" + key] for key in ("commit", "tree")):
        u.error("NORMAL_COMPAT_TARGET_SOURCE_CHANGED")
    i.artifacts.verify_directory(root / "artifacts" / t["archive_sha256"],
                                manifest_sha256=t["manifest_sha256"], require_application_identity=True)
    return card


def verify_personal_card(manager, card):
    """Exact source/target identity, without issuing authority or changing control."""
    from . import normal_owner_authority as owner, installation as i
    card = validate_card(card)
    if card["schema"] == MANAGED_PERSONAL_SCHEMA:
        owner.require_management_card(manager, card)
        qualify_personal_management(manager, card, child=True)
        return card
    if card["schema"] != PERSONAL_SCHEMA:
        u.error("PERSONAL_VERSIONED_CARD_REQUIRED")
    if Path(card["control_root"]).resolve() != owner.checked_root(manager.root):
        u.error("PERSONAL_INSTALLATION_CHANGED")
    if card["owner_sid"] != owner.host.current_sid():
        u.error("PERSONAL_OS_OWNER_MISMATCH")
    m = card["management_carrier"]
    inspect_management_source(m["source_root"], m["source_manifest"],
                              m["source_manifest_sha256"], card["target_artifact"]["source_root"])
    rows = json.loads(Path(m["source_manifest"]).read_bytes())
    if "console/console_runtime/normal_owner_authority.py" not in {x["path"] for x in rows}:
        u.error("NORMAL_COMPAT_MANAGEMENT_MANIFEST_INCOMPLETE")
    _target_identity(manager, card)
    return card


def _admission(manager, card):
    if card.get("schema") in (PERSONAL_SCHEMA, MANAGED_PERSONAL_SCHEMA):
        from . import normal_owner_authority as owner
        owner.require_context(manager, card)
        return verify_personal_card(manager, card)
    return _lab(manager, card)


def _directory(manager, card):
    return manager.root / "normal-compat-operations" / operation(card)


def _retained_card(manager, card):
    from . import installation as i
    path = _directory(manager, card)
    if json.loads((path / "card.json").read_bytes()) != card:
        u.error("NORMAL_COMPAT_RETAINED_CARD_CHANGED")
    raw = (path / "source.bin").read_bytes()
    if (i.artifacts.digest_bytes(raw) != card["source_control_sha256"]
            or json.loads(raw) != card["source_record"]):
        u.error("NORMAL_COMPAT_SOURCE_HISTORY_CHANGED")


def _reservation(manager, card):
    from . import installation as i
    record = manager.read()
    expected = u.reservation_image(card["source_record"], normal_projection(card),
                                   card["normal_source"]["runtime"])
    if (record != expected or (manager.root / i.RECORD).read_bytes()
            != i._canonical_record_bytes(expected)):
        u.error("NORMAL_COMPAT_RESERVATION_RAW_CHANGED")
    return record


def lab_reserve(manager, card):
    from . import installation as i
    card = _admission(manager, card)
    normal = normal_projection(card)
    with manager.locked(timeout=10):
        current = manager.read()
        directory = _directory(manager, card)
        if directory.exists():
            _retained_card(manager, card)
            if u.bridge(current, normal):
                return _reservation(manager, card)
            # A lost response before the unique writer ran is retryable only
            # with the same exact source and immutable operation identity.
            if current != card["source_record"]:
                u.error("NORMAL_COMPAT_EXISTING_OPERATION_REQUIRES_INSPECT")
        raw = (manager.root / i.RECORD).read_bytes()
        if i.artifacts.digest_bytes(raw) != card["source_control_sha256"] or current != card["source_record"]:
            u.error("CONTROL_DIGEST_CONFLICT")
        directory.mkdir(parents=True, exist_ok=True)
        # Immutable preimage files are evidence, never a Canonical writer.
        if not (directory / "source.bin").exists():
            (directory / "source.bin").write_bytes(raw)
            i.atomic_record(directory / "card.json", card)
        _retained_card(manager, card)
    return u.reserve(manager, normal)


_OWNER_RESERVE = ContextVar("normal_owner_reserve", default=None)


def _owner_card_binding(card, request):
    """Pure binding comparison; passing this function grants no authority."""
    source = card["source_record"]["current"]
    source_artifact = {k: source["artifact"][k] for k in ("archive_sha256", "manifest_sha256")}
    source_artifact["release_order"] = source["release_order"]
    target = {k: card["target_artifact"][k] for k in ("archive_sha256", "manifest_sha256")}
    target["release_order"] = card["release_order"]
    if (request["operation"]["id"] != operation(card)
            or request["owner"]["identity"] != card["owner_sid"]
            or request["source"]["control_sha256"] != card["source_control_sha256"]
            or request["source"]["artifact"] != source_artifact
            or request["target"] != target
            or request["management"]["manifest_sha256"] != card["management_carrier"]["source_manifest_sha256"]
            or request["first_request"] != card["first_request"]):
        u.error("NORMAL_OWNER_HANDOFF_BINDING_CHANGED")


def lab_owner_reserve(manager, card, request, ledger, verifier, observer):
    """Bind a LAB-only durable use to the existing NORMAL reservation writer.

    All carrier/source checks remain in lab_reserve and Installation.save.
    Production entry points never dispatch here. A consumed use is inspect-only.
    """
    from . import installation as i, owner_forward_permit as p
    request = p.validate_normal_production_intent(request)
    if request["qualification"] != p.LAB_QUALIFIED:
        u.error("V2_OWNER_ISSUER_NOT_QUALIFIED")
    _lab(manager, card)
    if (type(ledger) is not p.NormalLabOperationLedger
            or ledger.root != manager.root.resolve()):
        u.error("NORMAL_OWNER_HANDOFF_BINDING_CHANGED")
    _owner_card_binding(card, request)
    ledger._request(request)
    # Never replay an already-consumed permit, including a proven no-control-effect gap.
    if ledger.db.execute("SELECT 1 FROM uses WHERE grant_id=? OR operation_id=?",
                         (request["grant_id"], request["operation"]["id"])).fetchone():
        u.error("NORMAL_OWNER_USE_ALREADY_REGISTERED_INSPECT_ONLY")
    token = _OWNER_RESERVE.set((manager, copy.deepcopy(card), request, ledger,
                              verifier, observer, i._execution_identity()))
    try:
        return lab_reserve(manager, card)
    finally:
        _OWNER_RESERVE.reset(token)


def prepare_owner_control_commit(manager, intent, before_sha, intended):
    """Called by the sole writer after its unchanged authorization and validation.

    No context means legacy behavior is unchanged. The context grants no bypass:
    lock, RAW CAS, actual source proof and artifact checks have already passed.
    """
    from . import installation as i, owner_forward_permit as p, normal_owner_authority as owner
    owner.prepare_control_commit(manager, intent, before_sha, intended)
    bound = _OWNER_RESERVE.get()
    if bound is None:
        return
    original, card, request, ledger, verifier, observer, execution = bound
    name = intent.name if isinstance(intent, i.WriteIntent) else intent
    if (original is not manager or execution != i._execution_identity()
            or i._owned_control_lock(manager.root) is None
            or name != "V2_NORMAL_UPGRADE_RESERVE"):
        u.error("NORMAL_OWNER_WRITER_CONTEXT_INVALID")
    ledger.prepare(request, verifier, observer, before_sha=before_sha,
                   after_bytes=intended, card_digest=u.control_digest(card))
    # A revocation or RAW change after durable use burns the use; never roll it back.
    p.verify_normal_lab_admission(request, verifier, observer)
    if i.artifacts.digest_file(manager.root / i.RECORD) != before_sha:
        u.error("NORMAL_OWNER_CONTROL_RAW_CHANGED")


def lab_owner_inspect(manager, request, ledger):
    """Use the real control lock; no source/carrier admission or write is repeated."""
    from . import installation as i
    if manager.root.resolve() != ledger.root:
        u.error("NORMAL_OWNER_INSTALLATION_CHANGED")
    with manager.locked(timeout=10):
        return ledger.inspect(request, lambda: (manager.root / i.RECORD).read_bytes())


def image(before, card, target, generation):
    """New rollout consumer operation, with true source retained, still fenced.

No claim that a prior rollout completed. e821 must itself perform its cold
boundary, task migration, activation, request binding and finalization.
"""
    from . import installation as i
    if not u.bridge(before, normal_projection(card)) or "upgrade" in before:
        u.error("NORMAL_COMPAT_RESERVATION_CHANGED")
    after = copy.deepcopy(before)
    after["current"] = copy.deepcopy(target)
    source = card["source_record"]["current"]
    suppressed = {**card["normal_source"]["legacy_tasks"],
                  source["task_name"]: source["task_identity"]}
    # The boot observation is supplied only by writer_proof's current execution.
    # It is not an invented source generation or a claimed completed cold boundary.
    after["pending"] = {"id": operation(card), "kind": "rollout", "stage": "cold_pending_reboot",
        "before": copy.deepcopy(source), "target": copy.deepcopy(target), "retirement": {
            "boot_before": i.windows.boot_identity(), "source_root": source["roots"]["install_root"],
            "task_before": source["task_identity"], "task_target": target["task_identity"],
            "suppressed": suppressed, "legacy_runtime": None,
            "execution_card": str(Path(card["control_root"])/"normal-compat-operations"/operation(card)/"card.json"),
            "old_artifact": copy.deepcopy(source["artifact"]),
            "tunnel": {**copy.deepcopy(card["normal_source"]["tunnel"]),
                       "expected_generation": generation["generation_id"]}}}
    after["guard"].update(controller=copy.deepcopy(target), generation=copy.deepcopy(generation),
                          revision=before["guard"]["revision"] + 1,
                          production=i.production_binding(target))
    i.validate_rollout(after["pending"])
    i.validate_control_record_structure(after)
    return after


@contextmanager
def _scope(manager, card):
    from . import installation as i
    token = _PROOF.set((manager.root.resolve(), copy.deepcopy(card), i._execution_identity()))
    try:
        yield
    finally:
        _PROOF.reset(token)


def transition(name, before, after):
    proof = _PROOF.get()
    if not proof:
        u.error("NORMAL_COMPAT_PRIVATE_SCOPE_REQUIRED")
    card = proof[1]
    if name != INTENTS[0]:
        u.error("NORMAL_COMPAT_COMPLETION_NOT_IMPLEMENTED")
    if after != image(before, card, after["current"], after["guard"]["generation"]):
        u.error("NORMAL_COMPAT_TRANSITION_CHANGED")


def writer_proof(manager, before, after, name):
    from . import installation as i
    proof = _PROOF.get()
    if not proof or proof[0] != manager.root.resolve() or proof[2] != i._execution_identity():
        u.error("NORMAL_COMPAT_PRIVATE_SCOPE_REQUIRED")
    card = _admission(manager, proof[1])
    _retained_card(manager, card)
    normal = normal_projection(card)
    u.assert_retired(manager, before, normal)
    u.source_history(manager, normal)
    from . import candidate_store_maintenance as maintenance
    observed = maintenance.observe_store(before["guard"]["production"]["path"])
    if (observed["sha256"] != card["store_transition"]["after_sha256"]
            or observed["physical_class"] != maintenance.PURE_LEGACY):
        u.error("NORMAL_COMPAT_STORE_TRANSITION_NOT_PROVEN")
    target, generation, tunnel = u.target_plan(manager, normal)
    if after != image(before, card, target, generation):
        u.error("NORMAL_COMPAT_TARGET_CHANGED")


def lab_bind(manager, card):
    """Retire the exact old cohort, then invoke the one authorized control writer."""
    from . import installation as i
    card = _admission(manager, card)
    normal = normal_projection(card)
    with manager.locked(timeout=10):
        before = _reservation(manager, card)
        _retained_card(manager, card)
        if not u.bridge(before, normal):
            u.error("NORMAL_COMPAT_RESERVATION_CHANGED")
        for expected in card["normal_source"]["roles"].values():
            actual = manager.scheduler.observe(expected["name"])
            if expected["identity"] is None:
                if actual is not None:
                    u.error("NORMAL_UPGRADE_SOURCE_TASK_CHANGED")
            elif not actual or actual["identity"] != expected["identity"]:
                u.error("NORMAL_UPGRADE_SOURCE_TASK_CHANGED")
            else:
                manager.scheduler.enable(expected["name"], expected["identity"], False)
    with _scope(manager, card), manager.locked(timeout=10):
        before = _reservation(manager, card)
        if not u.bridge(before, normal):
            u.error("NORMAL_COMPAT_RESERVATION_CHANGED")
        manager._quiesce_successor_carriers(before)
        manager._assert_no_runtime_owner()
        u.assert_retired(manager, before, normal)
        with manager.store_exclusive(before) as store_lock:
            journal = u.WriterLock(str(i._roots(before["current"]).data_root / "canonical-main"))
            journal.acquire()
            try:
                u.source_history(manager, normal)
                target, generation, tunnel = u.target_plan(manager, normal)
                after = image(before, card, target, generation)
                from . import candidate_store_maintenance as maintenance
                path = Path(before["guard"]["production"]["path"])
                observed = maintenance.observe_store(path)
                plan = card["store_transition"]
                if observed["sha256"] == plan["before_sha256"]:
                    payload = maintenance.flatten_bytes(path.read_bytes())
                    if i.artifacts.digest_bytes(payload) != plan["after_sha256"]:
                        u.error("NORMAL_COMPAT_STORE_PLAN_CHANGED")
                    op = {"id": operation(card), "before": observed,
                          "expected_after_sha256": plan["after_sha256"],
                          "expected_physical_class": maintenance.PURE_LEGACY}
                    maintenance.replace_flattened(path, before=observed, payload=payload,
                                                  operation=op, retained_lock=store_lock)
                elif (observed["sha256"] != plan["after_sha256"]
                      or observed["physical_class"] != maintenance.PURE_LEGACY):
                    u.error("NORMAL_COMPAT_STORE_EFFECT_UNKNOWN")
                u.source_history(manager, normal)
                manager.save(after, intent=getattr(i.WriteIntent, INTENTS[0]),
                             expected_control_sha256=i.artifacts.digest_bytes(i._canonical_record_bytes(before)))
                return manager.read()
            finally:
                journal.release()


def lab_inspect(manager, card):
    """Read effects after response loss; never resume a later target operation."""
    from . import installation as i
    card = _admission(manager, card)
    _retained_card(manager, card)
    record = manager.read()
    raw = i.artifacts.digest_file(manager.root / i.RECORD)
    pending = record.get("pending") or {}
    if u.bridge(record, normal_projection(card)):
        _reservation(manager, card)
        state = "RESERVED"
    elif (pending.get("kind") == "rollout" and pending.get("id") == operation(card)
            and pending.get("before") == card["source_record"]["current"]
            and record["current"]["artifact"] == {k: card["target_artifact"][k]
                for k in ("archive_sha256", "manifest_sha256")}
            and pending.get("retirement", {}).get("execution_card") == str(_directory(manager, card) / "card.json")):
        state = "TARGET_HANDOFF_OBSERVED"
    else:
        u.error("NORMAL_COMPAT_EFFECT_UNKNOWN")
    return {"status": state, "control_sha256": raw, "operation_id": operation(card),
            "mutation_performed": False, "production_execution_authorized": False,
            "completion_verified": False}
