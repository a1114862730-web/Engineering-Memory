"""Explicit source-test inputs; never a production or management qualifier."""
import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path


def source_rows(source):
    source = Path(source).resolve()
    return [{"path": file.relative_to(source).as_posix(),
             "bytes": file.stat().st_size,
             "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}
            for file in sorted(source.rglob("*"))
            if file.is_file() and ".git" not in file.relative_to(source).parts
            and "__pycache__" not in file.relative_to(source).parts]


def bound_inputs():
    """Require exact loaded source and full RAW manifest, not a claimed path."""
    from console_runtime import owner_forward_permit as permits
    source = Path(__file__).resolve().parents[2]
    names = ("MCA_TEST_ROOT", "MCA_SOURCE_MANIFEST")
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise RuntimeError("SOURCE_TEST_INPUT_MISSING:" + ",".join(missing))
    manifest = Path(os.environ["MCA_SOURCE_MANIFEST"])
    raw = manifest.read_bytes()
    if json.loads(raw) != source_rows(source):
        raise RuntimeError("SOURCE_TEST_RAW_MANIFEST_MISMATCH")
    if Path(permits.__spec__.origin).resolve() != source / "console/console_runtime/owner_forward_permit.py":
        raise RuntimeError("SOURCE_TEST_LOADED_ORIGIN_MISMATCH")
    return Path(os.environ["MCA_TEST_ROOT"]), manifest, hashlib.sha256(raw).hexdigest()


@contextmanager
def source_environment(monkeypatch):
    """Own one new private short root with real OS SID; no qualification stub."""
    from console_runtime import owner_forward_permit as permits
    parent, manifest, digest = bound_inputs()
    binding = permits.create_source_lab_environment(parent, manifest, digest)
    monkeypatch.setenv("MCA_TEST_ROOT", str(binding.root))
    with binding.activate():
        yield binding


def private_case_root():
    from console_runtime import owner_forward_permit as permits
    binding = permits.source_lab_environment()
    if binding is None:
        raise RuntimeError("SOURCE_TEST_ENVIRONMENT_NOT_ACTIVE")
    return binding.root


def bind_fixture_scheduler(monkeypatch, manager):
    """Supply only the world's modeled Task service to the real CLI constructor.

    The Installation class, writer, authority and all decisions remain real.
    This is an explicit OS dependency substitute, never carrier qualification.
    An unbound CLI still has no effect Scheduler and rejects source execution.
    """
    from console_runtime import installation as installation
    from console_runtime import normal_owner_authority as owner
    from console_runtime import owner_forward_permit as permits
    binding = permits.source_lab_environment()
    if binding is None:
        raise RuntimeError("SOURCE_TEST_ENVIRONMENT_NOT_ACTIVE")
    binding.validate(manager.root, module_file=installation.__file__)
    original = installation.Installation.__init__
    def initialize(instance, root=None, *args, **kwargs):
        if (root is not None and Path(root) == manager.root
                and kwargs.get("scheduler") is owner._NO_SCHEDULER):
            binding.validate(root, module_file=installation.__file__)
            kwargs["scheduler"] = manager.scheduler
        return original(instance, root, *args, **kwargs)
    monkeypatch.setattr(installation.Installation, "__init__", initialize)
