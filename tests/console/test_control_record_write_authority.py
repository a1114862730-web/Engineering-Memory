"""P6-B0 C2A: negative security evidence for the control-record write authority.

Frozen C2A scope (docs/reviews/P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_CORRECTION_1.md
§5/§10) requires the *runtime* bypass attacks for the lowest-level control-record
write authority, not merely the positive path:

* direct `atomic_record(...)` on the authoritative record,
* alias / equal-but-distinct capability forgery,
* `getattr(..., "__call__")` and `functools.partial` evasion,
* writing without owning the installation lock,
* unchanged behaviour for every non-control record file.

Every test here drives the REAL product surface: a real `Installation.locked()`
region, the real `Installation.save()` compare-and-swap and read-back, and the
real `atomic_record` guard. Nothing is monkeypatched inside the mechanism under
test, no capability is exposed to tests, and no ownership assertion is bypassed.
"""
import contextlib
import copy
import functools
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import threading

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))
from console_runtime import installation as install  # noqa: E402


def digest(path):
    try:
        return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def canonical(body):
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8") + b"\n"


def selection(root, data, run, artifact):
    return {
        "selection_id": "b" * 32,
        "artifact": {"archive_sha256": "a" * 64, "manifest_sha256": "c" * 64},
        "layout": "legacy",
        "roots": {"install_root": str(artifact), "resource_root": str(artifact),
                  "data_root": str(data), "runtime_root": str(run),
                  "config_root": str(run)},
        "task_name": "ISOLATED-C2A", "task_identity": "d" * 64, "port": 19191,
        "delegation_mode": "MANUAL", "projection_restore": False,
        "release_order": 1, "locator_path": str(root / "locator.json")}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Synthetic control root. Only the host ACL guard is neutralised, because a
    pytest tmp path is legitimately cross-user writable; every mechanism under
    test is the real one."""
    monkeypatch.setattr(install.windows, "current_sid", lambda: "synthetic-owner")
    monkeypatch.setattr(install.windows, "path_guard", lambda path: contextlib.nullcontext())
    control = tmp_path / "control"
    control.mkdir()
    data = tmp_path / "data"
    run = data / "console" / "run"
    run.mkdir(parents=True)
    artifact = control / "artifacts" / ("a" * 64)
    artifact.mkdir(parents=True)
    body = {"version": install.VERSION, "owner_sid": "synthetic-owner",
            "current": selection(tmp_path, data, run, artifact),
            "pending": None, "release_floor": 1}
    manager = install.Installation(control, scheduler=object())
    return manager, control / install.RECORD, body


@contextlib.contextmanager
def refused(code):
    """The exact reason code must be raised; any other outcome fails the test."""
    with pytest.raises(install.InstallationError) as failure:
        yield
    assert failure.value.code == code


# --------------------------------------------------------------------------
# lock ownership
# --------------------------------------------------------------------------

def test_save_without_owning_the_lock_is_refused_and_writes_nothing(world):
    manager, record, body = world
    assert digest(record) is None
    with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert digest(record) is None


def test_save_after_the_lock_region_closes_is_refused(world):
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    before = record.read_bytes()
    with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert record.read_bytes() == before


def test_ownership_does_not_survive_an_exception_in_the_lock_region(world):
    manager, record, body = world
    with pytest.raises(RuntimeError):
        with manager.locked():
            raise RuntimeError("synthetic in-region failure")
    with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)


def test_a_sibling_thread_is_not_the_lock_owner(world):
    manager, record, body = world
    observed = {}

    def sibling():
        try:
            manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
        except install.InstallationError as exc:
            observed["code"] = exc.code
        else:
            observed["code"] = None

    with manager.locked():
        worker = threading.Thread(target=sibling)
        worker.start()
        worker.join(30)
    assert observed["code"] == "CONTROL_RECORD_WRITE_WITHOUT_LOCK"


def test_another_thread_holding_the_lock_does_not_authorize_this_context(world):
    manager, record, body = world
    held, release = threading.Event(), threading.Event()

    def holder():
        with manager.locked():
            held.set()
            release.wait(30)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(30)
        assert install.windows.writer_lock_active(manager.root / "writer.lock")
        with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
            manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    finally:
        release.set()
        thread.join(30)


def test_another_process_holding_the_lock_does_not_authorize_this_context(world):
    manager, record, body = world
    script = ("import sys;sys.path.insert(0,sys.argv[1]);"
              "from runtime.writer_lock import WriterLock;"
              "lock=WriterLock(sys.argv[2]);lock.acquire();"
              "print('HELD',flush=True);sys.stdin.readline();lock.release()")
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(ROOT), str(manager.root)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, cwd=str(ROOT),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        assert child.stdout.readline().strip() == "HELD", child.stderr.read()
        with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
            manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
        with pytest.raises(install.WriterAlreadyActiveError):
            with manager.locked():
                pytest.fail("a foreign owner must not be preempted")
        assert install.windows.writer_lock_active(manager.root / "writer.lock")
    finally:
        try:
            child.stdin.write("go\n")
            child.stdin.flush()
        except OSError:
            pass
        child.wait(timeout=30)


def test_the_lock_is_not_reentrant_so_save_must_never_reacquire(world):
    manager, _, _ = world
    with manager.locked():
        with pytest.raises(install.WriterAlreadyActiveError):
            with manager.locked():
                pytest.fail("nested locked() must fail: save() asserts, never reacquires")


def second_world(tmp_path, name="control-b"):
    """A second, independent control root inside the same process."""
    control = tmp_path / name
    control.mkdir()
    data = tmp_path / (name + "-data")
    run = data / "console" / "run"
    run.mkdir(parents=True)
    artifact = control / "artifacts" / ("a" * 64)
    artifact.mkdir(parents=True)
    body = {"version": install.VERSION, "owner_sid": "synthetic-owner",
            "current": selection(tmp_path, data, run, artifact),
            "pending": None, "release_floor": 1}
    manager = install.Installation(control, scheduler=object())
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    return manager, control / install.RECORD, body


def test_a_lock_on_a_different_root_does_not_authorize_this_record(world):
    """Holding root A's lock must say nothing about root B.

    A ContextVar marker that only answers "did this context enter SOME locked()
    region" admits this; binding the marker to the lock object and comparing that
    lock's root against the target root refuses it.
    """
    manager_a, _, _ = world
    manager_b, record_b, _ = second_world(world[0].root.parent)
    before_b = record_b.read_bytes()
    forged_b = {"version": install.VERSION, "owner_sid": "synthetic-owner",
                "current": None, "pending": None, "release_floor": 9}
    with manager_a.locked():
        with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
            manager_b.save(forged_b, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert record_b.read_bytes() == before_b
    assert not install.windows.writer_lock_active(manager_b.root / "writer.lock")


def test_a_replayed_context_from_a_spent_lease_does_not_authorize_a_write(world):
    """`contextvars.copy_context()` inside the region outlives the lease.

    The marker it carries still points at the lock object, but that lock reports
    `held == False` once released, so the write is refused.  A boolean marker
    would still say True here.
    """
    import contextvars
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    before = record.read_bytes()
    with manager.locked():
        copied = contextvars.copy_context()
    with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
        # C2B CASE_A (measured on the frozen tree): the copied context carries NO
        # ownership marker, because `locked()` resets it before the region returns, so
        # the refusal observed here is the frozen LOCK check -- not a C2B policy refusal.
        # The mutated release_floor is deliberate: it guarantees the write would not be a
        # trivial no-op if the lock check let it through, so this asserts authority rather
        # than content.  `copied.run` cannot pass a keyword, so the intent is bound here.
        copied.run(
            lambda value: manager.save(
                value, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH),
            {**body, "release_floor": 7})
    assert record.read_bytes() == before
    assert manager.read() == body


def test_an_asyncio_task_created_inside_the_region_cannot_write_after_release(world):
    import asyncio
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    before = record.read_bytes()
    captured = {}

    async def write_later():
        await asyncio.sleep(0)
        try:
            manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
        except install.InstallationError as exc:
            captured["code"] = exc.code
        else:
            captured["code"] = None

    async def scenario():
        with manager.locked():
            task = asyncio.get_running_loop().create_task(write_later())
        await task

    asyncio.run(scenario())
    assert captured["code"] == "CONTROL_RECORD_WRITE_WITHOUT_LOCK"
    assert record.read_bytes() == before


# --------------------------------------------------------------------------
# lowest-level RECORD write authority
# --------------------------------------------------------------------------

def test_direct_atomic_record_on_the_control_record_is_refused(world):
    _, record, _ = world
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(record, {"version": install.VERSION, "forged": True})
    assert digest(record) is None


@pytest.mark.parametrize("forgery", ["fresh-object", "deepcopy", "same-type", "repr", "bool"])
def test_equal_but_distinct_capabilities_are_refused(world, forgery):
    _, record, body = world
    forged = {
        "fresh-object": object(),
        "deepcopy": copy.deepcopy(object()),
        "same-type": type(object())(),
        "repr": repr(object()),
        "bool": True,
    }[forgery]
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(record, body, control_write_capability=forged)
    assert digest(record) is None


def test_an_eq_truthy_object_cannot_forge_the_capability(world):
    """The capability comparison must be IDENTITY, never equality.

    Every other forgery in this file has identity-based `__eq__`, so an
    `is not` -> `!=` mutation would be invisible to them.  This object reports
    `== sentinel` as True and `!= sentinel` as False, so that mutation admits it
    and this test turns RED.  It is the regression test for the mutation that
    survived the previous round (M4).
    """
    _, record, body = world

    class AlwaysEqual:
        def __eq__(self, other):
            return True

        def __ne__(self, other):
            return False

    forgery = AlwaysEqual()
    assert forgery == object() and not (forgery != object())  # the forgery is real
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(record, body, control_write_capability=forgery)
    assert digest(record) is None


@pytest.mark.parametrize("evasion", ["dunder-call", "double-getattr", "partial", "alias"])
def test_getattr_and_partial_evasions_are_refused_at_runtime(world, evasion):
    _, record, body = world
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        if evasion == "dunder-call":
            getattr(install.atomic_record, "__call__")(record, body)
        elif evasion == "double-getattr":
            getattr(getattr(install, "atomic_record"), "__call__")(record, body)
        elif evasion == "partial":
            functools.partial(install.atomic_record, record)(body)
        else:
            alias = install.atomic_record
            alias(record, body)
    assert digest(record) is None


@pytest.mark.parametrize("name", [install.RUNTIME_RECORD, install.RUNTIME_RECORD_V2,
                                  install.LAUNCH_INTENT, install.TUNNEL_RUNTIME_ATTESTATION])
def test_non_control_record_files_still_persist_without_a_capability(world, name):
    manager, _, _ = world
    target = manager.root / name
    body = {"version": install.VERSION, "probe": name}
    install.atomic_record(target, body)
    assert target.read_bytes() == canonical(body)


def test_record_file_names_stay_disjoint_from_every_other_record():
    names = {install.RECORD, install.RUNTIME_RECORD, install.RUNTIME_RECORD_V2,
             install.LAUNCH_INTENT, install.TUNNEL_RUNTIME_ATTESTATION}
    assert len(names) == 5
    assert install.RECORD == "selection.json"


def test_the_capability_guard_leaves_the_authoritative_bytes_unchanged(world):
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    before = record.read_bytes()
    attacks = [
        lambda: manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH),
        lambda: install.atomic_record(record, {"forged": True}),
        lambda: install.atomic_record(record, {"forged": True},
                                      control_write_capability=object()),
        lambda: getattr(install.atomic_record, "__call__")(record, {"forged": True}),
        lambda: functools.partial(install.atomic_record, record)({"forged": True}),
        lambda: manager.save(body, expected_control_sha256='0' * 64, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH),
    ]
    for attack in attacks:
        with pytest.raises(install.InstallationError):
            attack()
        assert record.read_bytes() == before
    assert manager.read() == body


# --------------------------------------------------------------------------
# the record is identified by FILE IDENTITY, not by a name string
# --------------------------------------------------------------------------

@pytest.mark.parametrize("alias", ["SELECTION.JSON", "Selection.Json",
                                   "selection.json.", "selection.json ",
                                   "selection.json. "])
def test_windows_name_variants_of_the_control_record_are_refused(world, alias):
    """On Windows each of these names the SAME file as `selection.json`.

    A case-sensitive basename compare (`path.name == RECORD`) admits every one of
    them and lets it REPLACE the authoritative record with no capability and no
    lock; `windows.path_key()` normalizes case and the trailing dots/spaces the
    Win32 layer discards, so the guard fires.
    """
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    before = record.read_bytes()
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(record.parent / alias, {"variant": alias})
    assert record.read_bytes() == before
    assert manager.read() == body


def test_the_short_8_3_alias_of_the_control_record_is_refused(world):
    """An 8.3 short name is not a spelling variant the path key can normalize;
    it is caught by real file identity."""
    win32api = pytest.importorskip("win32api")
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    short = pathlib.Path(win32api.GetShortPathName(str(record)))
    if install.windows.path_key(short) == install.windows.path_key(record):
        pytest.skip("PLATFORM_8_3_SHORT_NAMES_UNAVAILABLE")
    assert install.windows.same_file_identity(short, record) is True
    before = record.read_bytes()
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(short, {"variant": "8.3-short-alias"})
    assert record.read_bytes() == before
    assert manager.read() == body


def test_identity_that_cannot_be_proven_denies(world, monkeypatch):
    """Fail closed: when file identity cannot be established, the path is treated
    as the control record and the write is refused.

    The name must NOT be one the path key can normalize (otherwise the identity
    probe is never reached and this test proves nothing).
    """
    _, record, body = world
    target = record.parent / "not-the-record.json"
    assert install.windows.path_key(target) != install.windows.path_key(record)

    def unprovable(*args, **kwargs):
        raise install.windows.WindowsInstallationError("AMBIGUOUS_PRODUCTION_PATH")

    monkeypatch.setattr(install.windows, "same_file_identity", unprovable)
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(target, body)
    assert not target.exists()


# --------------------------------------------------------------------------
# the ABSENT-record state must not fail open (review ground G1)
# --------------------------------------------------------------------------

def pristine_root(tmp_path, name="pristine"):
    """A control root where `selection.json` does NOT exist."""
    root = tmp_path / name
    root.mkdir()
    return root, root / install.RECORD


@pytest.mark.parametrize("alias", ["selection.json", "SELECTION.JSON", "Selection.Json",
                                   "selection.json.", "selection.json ",
                                   "selection.json. "])
def test_record_spellings_are_refused_while_the_record_does_not_exist(tmp_path, alias):
    """The discriminator must not depend on filesystem state.

    `same_file_identity` answers None when the record is absent, and
    `None is True` is False -- so a discriminator that leans on identity alone
    answers "not the record" for exactly the spellings that ARE the record.  All
    six must be refused and must leave no record behind.
    """
    root, record = pristine_root(tmp_path)
    assert not record.exists()
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(root / alias, {"forged": alias})
    assert not record.exists()


@pytest.mark.parametrize("alias", ["SELECT~1.JSO", "select~2.jso", "SELECT~9.JSO"])
def test_the_8_3_alias_family_is_refused_while_the_record_does_not_exist(tmp_path, alias):
    """The 8.3 short name of `selection.json` is `SELECT~n.JSO`.

    With the record present, file identity catches it.  With the record ABSENT
    there is no identity to compare, which is precisely the fail-open the
    re-review measured: the write was ADMITTED and created a literal
    `SELECT~1.JSO` in the control root.
    """
    root, record = pristine_root(tmp_path)
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(root / alias, {"forged": alias})
    assert not record.exists()
    assert not (root / alias).exists()


def test_the_8_3_alias_family_is_a_spelling_rule_not_a_state_rule(tmp_path):
    """The refusal must survive even when nothing can be stat'ed at all."""
    root, record = pristine_root(tmp_path)
    for alias in ("SELECT~3.JSO", "SELECT~8.JSO"):
        with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
            install.atomic_record(root / alias, {"forged": alias})
    assert sorted(p.name for p in root.iterdir()) == []


def test_a_relative_spelling_is_anchored_through_the_normalized_path_key(tmp_path, monkeypatch):
    """A relative path resolves against the process CWD, so the anchor must
    normalize before comparing.

    The anchor must be the DECLARED record root: with the anchor defaulting to the
    path's own parent, the directory comparison would be against itself and would
    prove nothing about normalization.  File identity is neutralised so that only
    the path key can decide.
    """
    root, record = pristine_root(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setattr(install.windows, "same_file_identity", lambda *args, **kwargs: None)
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(pathlib.Path("SELECTION.JSON"), {"forged": "relative"},
                              record_root=root)
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(pathlib.Path(".") / "SELECTION.JSON", {"forged": "dotted"},
                              record_root=root)
    assert not record.exists()


def test_the_extended_length_prefix_cannot_be_used_to_respell_the_record(tmp_path):
    root, record = pristine_root(tmp_path)
    extended = pathlib.Path("\\\\?\\" + str(root / install.RECORD))
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(extended, {"forged": "extended-prefix"})
    assert not record.exists()


def test_the_8_3_family_is_anchored_on_the_declared_record_root(tmp_path):
    """With an EXPLICIT anchor, a short name in an unrelated directory is not the
    record of that anchor.  Without this confinement the spelling rule would
    refuse every directory's own `SELECT~n.JSO`."""
    root, record = pristine_root(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    body = {"ordinary": True}
    install.atomic_record(elsewhere / "SELECT~1.JSO", body, record_root=root)
    assert (elsewhere / "SELECT~1.JSO").read_bytes() == canonical(body)
    assert not record.exists()


def test_every_directory_is_treated_as_a_potential_record_root(tmp_path):
    """With no explicit anchor, `atomic_record` cannot know which directory is an
    installation root, so a record-shaped spelling is refused in ANY directory.

    This is the pre-existing contract for `selection.json` itself; the 8.3 family
    inherits it rather than being special-cased.
    """
    root, record = pristine_root(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for alias in ("selection.json", "SELECT~1.JSO"):
        with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
            install.atomic_record(elsewhere / alias, {"forged": alias})
    assert sorted(p.name for p in elsewhere.iterdir()) == []
    assert not record.exists()


def test_the_directory_anchor_is_key_based_even_when_identity_cannot_help(tmp_path, monkeypatch):
    """The key comparison must stand on its own.

    With file identity neutralised, only the normalized path key can resolve a
    relative spelling against the process CWD, so this pins that mechanism
    independently of the identity fallback used for directory aliases.
    """
    root, record = pristine_root(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setattr(install.windows, "same_file_identity", lambda *args, **kwargs: None)
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(pathlib.Path("SELECTION.JSON"), {"forged": "relative"})
    assert not record.exists()


# --------------------------------------------------------------------------
# aliasing into the record root, and aliasing out of it
# --------------------------------------------------------------------------

def _directory_alias(target, link):
    """A junction (preferred) or a directory symlink to `target`, else None."""
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        return "junction"
    except Exception:  # noqa: BLE001
        pass
    try:
        link.symlink_to(target, target_is_directory=True)
        return "symlink"
    except OSError:
        return None


def test_a_directory_alias_of_the_record_root_is_classified_as_the_record(world, tmp_path):
    """`alias/selection.json` where `alias` is a junction to the control root.

    The path key differs from the canonical one, so only the root's own identity
    can decide this -- and it must decide DENY even though the record is absent.
    """
    manager, record, _ = world
    alias = tmp_path / "root-alias"
    kind = _directory_alias(manager.root, alias)
    if kind is None:
        pytest.skip("PLATFORM_DIRECTORY_ALIAS_UNAVAILABLE")
    assert not record.exists()
    with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
        install.atomic_record(alias / install.RECORD, {"forged": "junction-alias"})
    assert not record.exists()


def test_an_alias_inside_the_record_root_is_classified_as_the_record(world):
    """A hard link (or symlink) with an ARBITRARY name, placed INSIDE the control
    root, resolves to the record and must require capability + the same-root lock."""
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    for name in ("alias-hardlink.json", "alias-symlink.json"):
        link = manager.root / name
        try:
            if name.startswith("alias-hardlink"):
                os.link(record, link)
            else:
                link.symlink_to(record)
        except OSError:
            continue
        assert install.windows.same_file_identity(link, record) is True
        before = record.read_bytes()
        with refused("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED"):
            install.atomic_record(link, {"forged": name})
        assert record.read_bytes() == before
        assert manager.read() == body


def test_an_external_hard_link_write_leaves_the_authoritative_record_untouched(world, tmp_path):
    """An alias in a FOREIGN directory is an ordinary non-record write.

    `MoveFileEx(REPLACE_EXISTING)` replaces the directory entry it is given, so
    the authoritative record's bytes, identity and path are unaffected.  The
    invariant here is NOT "refuse every alias that ever shared an inode" -- it is
    "no unauthorized write may change the authoritative record".
    """
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    link = foreign / "linked-record.json"
    try:
        os.link(record, link)
    except OSError:
        pytest.skip("PLATFORM_HARD_LINK_UNAVAILABLE")
    assert install.windows.same_file_identity(link, record) is True
    before_bytes = record.read_bytes()
    before_stat = record.stat()
    before_reader = manager.read()
    try:
        install.atomic_record(link, {"forged": "external-hard-link"})
    except install.InstallationError:
        pass  # refusing is also acceptable; the assertion below is the invariant
    after_stat = record.stat()
    assert record.read_bytes() == before_bytes
    assert (after_stat.st_ino, after_stat.st_dev) == (before_stat.st_ino, before_stat.st_dev)
    assert manager.read() == before_reader == body


def test_the_root_binding_compares_normalized_path_keys(tmp_path, world):
    """Two spellings of the same root are the SAME installation on Windows.

    A raw `str()` compare between the lock's data directory and the installation
    root would refuse a legitimate write here.
    """
    manager, record, body = world
    other_spelling = type(manager.root)(str(manager.root).swapcase())
    assert str(other_spelling) != str(manager.root)
    if install.windows.path_key(other_spelling) != install.windows.path_key(manager.root):
        pytest.skip("PLATFORM_CASE_INSENSITIVE_PATHS_UNAVAILABLE")
    twin = install.Installation(other_spelling, scheduler=object())
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
        twin.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)          # same installation: the lock authorizes both
    assert manager.read() == body
    with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
        twin.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)


# --------------------------------------------------------------------------
# lock lease release (review ground G4 / C5)
# --------------------------------------------------------------------------

def test_finalising_the_lock_region_from_a_foreign_context_raises_nothing(world):
    """`reset(token)` cannot run in a context that did not create the token.

    That is contextvar bookkeeping: it must not surface as a spurious ValueError
    to a caller whose own cleanup succeeded, and it must not delay the physical
    release.
    """
    manager, _, body = world
    state = {}
    entered = threading.Event()

    def enter_elsewhere():
        region = manager.locked()
        region.__enter__()
        state["region"] = region
        state["lock"] = install._CONTROL_LOCK_OWNED.get()
        entered.set()

    worker = threading.Thread(target=enter_elsewhere)
    worker.start()
    entered.wait(30)
    worker.join(30)
    lock = state["lock"]
    assert lock.held
    state["region"].__exit__(None, None, None)      # finalised from THIS context
    assert not lock.held
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert manager.read() == body


# --------------------------------------------------------------------------
# the capability alone is not enough: an owned, root-bound lock is required too
# --------------------------------------------------------------------------

def test_the_private_capability_alone_cannot_write_without_an_owned_lock(world):
    """DISCLOSED PRIVATE COUPLING -- the ONLY test site that reads the
    module-private sentinel, and it does so to assert a REFUSAL.

    Reading it cannot manufacture green: if `atomic_record` ever stopped
    requiring an owned lock, this test FAILS.  It is the regression test for the
    lock-free-write gap found in review (possessing the capability used to be
    enough to replace the authoritative record with no lock held at all).
    """
    _, record, body = world
    capability = install._CONTROL_RECORD_WRITE_CAPABILITY  # disclosed above
    with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
        install.atomic_record(record, body, control_write_capability=capability)
    assert digest(record) is None
    manager = install.Installation(record.parent, scheduler=object())
    with manager.locked():
        install.atomic_record(record, body, control_write_capability=capability)
    assert record.read_bytes() == canonical(body)
    assert manager.read() == body


def test_only_one_test_site_couples_to_the_private_capability():
    """CHANGE DETECTOR ONLY: the single disclosed coupling above must not grow.

    Every additional test that reaches into product internals to obtain green has
    stopped testing the product boundary.
    """
    hits = []
    needle = "_CONTROL_RECORD_WRITE" + "_CAPABILITY"  # split so this line is not a hit
    for path in (ROOT / "tests").rglob("*.py"):
        for number, line in enumerate(path.read_text("utf-8").splitlines(), 1):
            if needle in line:
                hits.append("%s:%d" % (path.relative_to(ROOT).as_posix(), number))
    assert len(hits) == 1 and hits[0].startswith(
        "tests/console/test_control_record_write_authority.py:"), hits


# --------------------------------------------------------------------------
# the sanctioned writer itself
# --------------------------------------------------------------------------

def test_the_sanctioned_writer_returns_the_exact_bytes_it_persisted(world):
    manager, record, body = world
    with manager.locked():
        written = manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert written == canonical(body)
    assert record.read_bytes() == written
    assert hashlib.sha256(written).hexdigest() == digest(record)


def test_save_is_a_compare_and_swap_on_raw_record_bytes(world):
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    before = digest(record)
    with manager.locked():
        with refused("CONTROL_DIGEST_CONFLICT"):
            manager.save(body, expected_control_sha256='0' * 64, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
        with refused("CONTROL_DIGEST_CONFLICT"):
            manager.save(body, expected_control_sha256='not-a-digest', intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
        manager.save(body, expected_control_sha256=before, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert digest(record) == before


def test_save_binding_goes_through_the_sanctioned_writer(world):
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    before = digest(record)
    with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
        manager.save_binding(body, expected_control_sha256=before, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    # ... and it inherits the raw-byte compare-and-swap: a direct write that
    # skipped save() would silently accept the stale digest here.
    with manager.locked():
        with refused("CONTROL_DIGEST_CONFLICT"):
            manager.save_binding(body, expected_control_sha256='0' * 64, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
        manager.save_binding(body, expected_control_sha256=before, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert digest(record) == before


def test_authority_is_checked_before_content(world):
    """A caller without the lock must be refused for THAT reason even when its
    CAS digest is also stale: authority outranks content."""
    manager, record, body = world
    with manager.locked():
        manager.save(body, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    before = record.read_bytes()
    with refused("CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
        manager.save(body, expected_control_sha256='0' * 64, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert record.read_bytes() == before


# --------------------------------------------------------------------------
# AST is a CHANGE DETECTOR, never a security boundary
# --------------------------------------------------------------------------

#: Frozen multiset of `atomic_record(...)` target expressions in the product.
#: Any change here means a new persistence site appeared and must be reviewed.
PRODUCTION_ATOMIC_RECORD_TARGETS = [
    "path",
    "_roots(pending['before']).runtime_root / 'gateway-stop.request'",
    "roots.runtime_root / 'gateway-stop.request'",
    "manager.root / LAUNCH_INTENT",
    "manager.root / LAUNCH_INTENT",
    "manager.root / RUNTIME_RECORD",
    "manager.root / RUNTIME_RECORD_V2",
    "_roots(application).runtime_root / 'gateway-stop.request'",
    "installation.root / RUNTIME_RECORD",
]


def test_ast_change_detector_for_production_persistence_sites():
    """CHANGE DETECTOR ONLY.

    This is explicitly not a security boundary: the runtime capability guard is
    what refuses an unauthorized control-record write, and it does so even for a
    call the AST pass cannot see. This test only makes an unexpected new
    persistence site loud instead of silent.
    """
    import ast
    source = (ROOT / "console" / "console_runtime" / "installation.py").read_text("utf-8")
    tree = ast.parse(source)
    targets = []
    capability_presenting = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("atomic_record"):
            targets.append(ast.unparse(node.args[0]) if node.args else "")
            if any(keyword.arg == "control_write_capability" for keyword in node.keywords):
                capability_presenting.append(ast.unparse(node))
    assert sorted(targets) == sorted(PRODUCTION_ATOMIC_RECORD_TARGETS)
    assert len(capability_presenting) == 1, (
        "exactly one production call site may present the control-record write "
        "capability: %r" % (capability_presenting,))
    assert "CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED" in source


#: Frozen census of `self.save` / `self.save_binding` sites that are NOT
#: lexically inside a `locked()` region.  Each one is reachable only from a
#: locked caller; the runtime ownership assertion is what actually protects it.
TRANSITIVELY_LOCKED_SAVE_SCOPES = {
    "_prepare_rollback_rollout": 3,
    "_publish_writer_suppression": 1,
    "_rollback_rollout": 4,
    "_writer_checkpoint": 1,
    "save_binding": 1,
}
HISTORICAL_LEXICALLY_LOCKED_SAVE_SITES = 25
SETUP_LOCKED_SAVE_SCOPES = {
    "initialize_setup_writes": "V1_SETUP_WRITE_ESTABLISH",
    "promote_setup_writes": "V2_SETUP_WRITE_PROMOTE_FULL",
    "prepare_setup_full": "V2_SETUP_FORWARD_PREPARE",
}
FORWARD_ADVANCE_SAVE_SITES = 2  # intent-before and observation-after, both exact CAS
# Preserve the historical census; name each approved local subtype edge.
LOCAL_LIFECYCLE_LOCKED_SAVES = {
    "_request_setup_lifecycle": {"V2_TRANSFER_REQUEST": "raw"},
    "_resume_setup_lifecycle": {
        "V2_TRANSFER_STOP": "artifacts.digest_file(self.root / RECORD)",
        "V2_TRANSFER_RESUME": "handoff_sha"},
}
LEXICALLY_LOCKED_SAVE_SITES = (HISTORICAL_LEXICALLY_LOCKED_SAVE_SITES
    + len(SETUP_LOCKED_SAVE_SCOPES) + FORWARD_ADVANCE_SAVE_SITES
    + sum(map(len, LOCAL_LIFECYCLE_LOCKED_SAVES.values())))


def test_production_save_census_includes_both_locked_migration_edges():
    """CHANGE DETECTOR ONLY.

    The safety property is the runtime assertion, proved by
    `test_save_after_the_lock_region_closes_is_refused`.  This census exists so
    that a NEW unlocked save site becomes loud instead of silent.
    """
    import ast
    source = (ROOT / "console" / "console_runtime" / "installation.py").read_text("utf-8")
    tree = ast.parse(source)
    regions = [(node.lineno, node.end_lineno) for node in ast.walk(tree)
               if isinstance(node, ast.With)
               for item in node.items
               if isinstance(item.context_expr, ast.Call)
               and ast.unparse(item.context_expr.func).endswith("locked")]

    def scope(lineno):
        best = None
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.lineno <= lineno <= (node.end_lineno or node.lineno):
                if best is None or node.lineno > best[0]:
                    best = (node.lineno, node.name)
        return best[1] if best else "<module>"

    inside, outside = [], {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in (
                "self.save", "self.save_binding"):
            if any(start <= node.lineno <= (end or start) for start, end in regions):
                inside.append(node.lineno)
            else:
                name = scope(node.lineno)
                outside[name] = outside.get(name, 0) + 1
    local_lines = []
    for method, expected in LOCAL_LIFECYCLE_LOCKED_SAVES.items():
        sites = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and ast.unparse(n.func) == "self.save" and scope(n.lineno) == method]
        assert len(sites) == len(expected)
        observed = {}
        for site in sites:
            assert site.lineno in inside
            kwargs = {k.arg: ast.unparse(k.value) for k in site.keywords}
            intent = kwargs["intent"].removeprefix("WriteIntent.")
            assert intent not in observed
            observed[intent] = kwargs["expected_control_sha256"]
            local_lines.append(site.lineno)
        assert observed == expected
    assert len(inside) - len(local_lines) == (HISTORICAL_LEXICALLY_LOCKED_SAVE_SITES
        + len(SETUP_LOCKED_SAVE_SCOPES) + FORWARD_ADVANCE_SAVE_SITES)
    assert len(inside) == LEXICALLY_LOCKED_SAVE_SITES, sorted(inside)
    for method, intent in SETUP_LOCKED_SAVE_SCOPES.items():
        sites = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and ast.unparse(n.func) == "self.save" and scope(n.lineno) == method]
        assert len(sites) == 1 and sites[0].lineno in inside
        kwargs = {k.arg: ast.unparse(k.value) for k in sites[0].keywords}
        assert kwargs["intent"] == "WriteIntent." + intent
        assert kwargs["expected_control_sha256"] == "expected_control_sha256"
    advances = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                and ast.unparse(n.func) == "self.save" and scope(n.lineno) == "advance_setup_full"]
    assert len(advances) == FORWARD_ADVANCE_SAVE_SITES
    assert {ast.unparse(next(k.value for k in n.keywords if k.arg == "intent"))
            for n in advances} == {"WriteIntent.V2_SETUP_FORWARD_ADVANCE"}
    assert {ast.unparse(next(k.value for k in n.keywords if k.arg == "expected_control_sha256"))
            for n in advances} == {"expected_control_sha256", "digest"}
    assert all(n.lineno in inside for n in advances)
    assert sum(scope(line) in ("migrate_v3_state", "recover_v3_migration")
               for line in inside) == 2
    assert outside == TRANSITIVELY_LOCKED_SAVE_SCOPES, outside
