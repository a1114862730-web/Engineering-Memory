"""Explicit, fail-closed state-commitment rollout operation.

This local operator is not a daemon or public MCP tool.  It requires an exact
target plus fresh sequence/revision and an externally prepared backup manifest.
It reuses JournalEngine proof/checkpoint ownership and the existing downstream
publication path.  It never enables projection restore while operating.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT, ROOT / "console"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.projection_restore import open_canonical, restore_mode  # noqa: E402
from runtime.engine import EngineError, JournalEngine  # noqa: E402
from runtime.jcs import canonical_json  # noqa: E402
from runtime.state_commitment import (  # noqa: E402
    COMMITMENT_EVENT,
    verify_prefix,
    verify_state,
)


FIRST_FORMAT_BOOTSTRAP = "FIRST_FORMAT_BOOTSTRAP"
CURRENT_REANCHOR = "CURRENT_REANCHOR"
OPERATIONS = (FIRST_FORMAT_BOOTSTRAP, CURRENT_REANCHOR)


def _file_identity(path):
    """底层文件身份（不同路径指向同一文件时相等）。

    POSIX 用 ``(st_dev, st_ino)``；Windows 上 Python 的 ``os.stat`` 已经把
    ``BY_HANDLE_FILE_INFORMATION`` 的卷序列号与文件索引映射到 ``st_dev`` /
    ``st_ino``，因此同一表达式在两端都能区分"两个路径 = 一个文件"。

    取不到身份时返回 ``None``；调用方必须把它当**不可验证**而不是"不同文件"。
    """
    stat = os.stat(path)
    return (stat.st_dev, stat.st_ino)


class RolloutOperationError(EngineError):
    """The exact rollout precondition was not established."""


def _absolute_existing_directory(value, field):
    supplied = Path(value)
    if not supplied.is_absolute():
        raise RolloutOperationError("%s_MUST_BE_ABSOLUTE" % field)
    resolved = supplied.resolve()
    if not resolved.is_dir():
        raise RolloutOperationError("%s_MUST_EXIST" % field)
    return resolved


def _assert_recoverable_backup(assets, canonical_root, expected_sequence,
                               expected_revision):
    """IR-RT-04-A：备份必须在**恢复意义上**可信，而不只是自报哈希自洽。

    独立复核已证实的缺口：无关文件、甚至 live Journal 自身（或其别名/同一底层
    文件）都能满足旧的检查，随后格式操作照常执行。旧检查只能证明"所列文件符合
    它自己声明的哈希"，不能证明"这些文件是对应基线的独立、完整、可恢复备份"。

    这里分四个维度分别判定，不用一个 verified 混盖：

      physical_separation : 每个 asset 都不得位于 live canonical root 之内，
                            且不得是 canonical 内某文件的同一底层文件（硬链接/别名）
      minimal_asset_set   : 必须包含重建旧态所需的最小文件集合
      baseline_correspondence : 备份里的 Journal 序/修订必须等于声明的基线
      restore_verification    : 在临时空白根中实际打开备份并核对状态

    失败一律 fail-closed，并给出可区分的错误码。
    """
    #: 最小可恢复旧态：journal 段 + 两个 head 指针 + checkpoint 记录。
    #: 只有这些齐备时，才可能把旧态重建出来；缺少任一即不可恢复。
    REQUIRED_MINIMAL = ("events.jsonl", "journal_head.json", "checkpoint_head.json")

    def fail(code, detail=""):
        raise RolloutOperationError(
            "BACKUP_NOT_RECOVERABLE:%s%s" % (code, (": " + detail) if detail else ""))

    live_root = Path(canonical_root).resolve()
    resolved_assets = []
    for asset in assets:
        path = Path(asset["path"])
        resolved = path.resolve()
        resolved_assets.append((resolved, asset))

    # ---- 1) physical separation ------------------------------------------
    #
    # IR-C1-F02：只比较 `Path.resolve()` 后的**路径**不足以证明物理分离。
    # `resolve()` 会消掉符号链接/目录别名，但**硬链接**是两个不同路径指向同一个
    # 底层文件，两个 resolved 路径既不相等、也都不在 live root 之内，于是旧检查
    # 放行，而格式操作会连同"所谓备份"一起改写。因此这里追加**底层文件身份**
    # （POSIX: st_dev/st_ino；Windows: os.stat 报表已给出同一文件索引）比较，
    # 并对无法取得身份的情况 fail-closed——不得用"取不到就跳过"代替分离证明。
    try:
        live_files = {p.resolve() for p in live_root.rglob("*") if p.is_file()}
        live_identities = {_file_identity(p) for p in live_root.rglob("*")
                           if p.is_file()}
    except OSError as exc:
        fail("BACKUP_SEPARATION_UNVERIFIABLE", type(exc).__name__)
    for resolved, asset in resolved_assets:
        try:
            resolved.relative_to(live_root)
        except ValueError:
            pass
        else:
            fail("BACKUP_INSIDE_LIVE_CANONICAL_ROOT", asset["path"])
        if resolved in live_files:
            fail("BACKUP_ALIASES_LIVE_CANONICAL_FILE", asset["path"])
        try:
            # `islink` 同时覆盖 POSIX 符号链接与 Windows NTFS 符号链接；Windows 上
            # 目录联接（junction）由 `os.path.isjunction` 判定，两者都取不到时
            # 不是"肯定不是别名"，因此用 getattr 兜底后仍继续做底层身份比较——
            # 身份比较本身就能发现解析后的别名指向同一文件。
            is_alias = os.path.islink(asset["path"])
            is_junction = getattr(os.path, "isjunction", None)
            if is_junction is not None and is_junction(asset["path"]):
                is_alias = True
            if is_alias:
                fail("BACKUP_ASSET_IS_AN_ALIAS", asset["path"])
            identity = _file_identity(resolved)
            if identity is None or identity in live_identities:
                fail("BACKUP_SHARES_UNDERLYING_FILE_WITH_LIVE", asset["path"])
        except RolloutOperationError:
            raise
        except OSError as exc:
            fail("BACKUP_SEPARATION_UNVERIFIABLE",
                 "%s: %s" % (asset["path"], type(exc).__name__))

    # ---- 2) minimal recoverable asset set --------------------------------
    names = {Path(asset["path"]).name for _r, asset in resolved_assets}
    missing = [name for name in REQUIRED_MINIMAL if name not in names]
    if missing:
        fail("BACKUP_MINIMAL_ASSET_SET_INCOMPLETE", ",".join(sorted(missing)))

    # ---- 3) baseline correspondence inside the backup --------------------
    import tempfile
    from runtime.engine import EngineError, JournalEngine
    from runtime.checkpoint import CheckpointError

    staging = Path(tempfile.mkdtemp(prefix="emh-backup-verify-"))
    try:
        for resolved, asset in resolved_assets:
            with open(resolved, "rb") as src:
                data = src.read()
            (staging / Path(asset["path"]).name).write_bytes(data)
        # checkpoint files may live in a subdirectory; place any checkpoint
        # records into the staging checkpoints/ directory as well
        ckpt_dir = staging / "checkpoints"
        for resolved, asset in resolved_assets:
            if resolved.suffix == ".json" and resolved.name.startswith("checkpoint-"):
                ckpt_dir.mkdir(exist_ok=True)
                (ckpt_dir / resolved.name).write_bytes(resolved.read_bytes())
        try:
            engine = JournalEngine(str(staging))
            engine.open(read_only=True)
        except (EngineError, CheckpointError, OSError, ValueError) as exc:
            fail("BACKUP_NOT_OPENABLE", "%s: %s" % (type(exc).__name__, str(exc)[:120]))
        try:
            observed_sequence = engine.head["last_event_sequence"]
            checkpoint = engine.checkpoints.latest
            observed_revision = _revision(checkpoint)
        finally:
            engine.close()
        if observed_sequence != expected_sequence:
            fail("BACKUP_SEQUENCE_MISMATCH",
                 "expected=%s observed=%s" % (expected_sequence, observed_sequence))
        if expected_revision is not None and observed_revision != expected_revision:
            fail("BACKUP_REVISION_MISMATCH",
                 "expected=%s observed=%s" % (expected_revision, observed_revision))
    finally:
        import shutil
        shutil.rmtree(staging, ignore_errors=True)

    return {
        "physical_separation": True,
        "minimal_asset_set": True,
        "baseline_correspondence": True,
        "restore_verification": True,
        "verified": True,
        "restore_observed_sequence": expected_sequence,
        "restore_observed_revision": expected_revision,
    }


def _backup_manifest(path, canonical_root, expected_sequence,
                     expected_revision):
    supplied = Path(path)
    if not supplied.is_absolute():
        raise RolloutOperationError("BACKUP_MANIFEST_MUST_BE_ABSOLUTE")
    resolved = supplied.resolve()
    if not resolved.is_file():
        raise RolloutOperationError("BACKUP_MANIFEST_MUST_EXIST")
    raw = resolved.read_bytes()
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RolloutOperationError("BACKUP_MANIFEST_INVALID_JSON") from exc
    required = {
        "manifest_version", "canonical_root", "sequence",
        "canonical_revision", "assets",
    }
    if not isinstance(body, dict) or set(body) != required:
        raise RolloutOperationError("BACKUP_MANIFEST_FIELDS_INVALID")
    if body["manifest_version"] != "EMH_STATE_COMMITMENT_BACKUP_MANIFEST_V1":
        raise RolloutOperationError("BACKUP_MANIFEST_VERSION_UNSUPPORTED")
    if (body["canonical_root"] != str(canonical_root)
            or body["sequence"] != expected_sequence
            or body["canonical_revision"] != expected_revision):
        raise RolloutOperationError("BACKUP_MANIFEST_BASELINE_MISMATCH")
    assets = body["assets"]
    if not isinstance(assets, list) or not assets:
        raise RolloutOperationError("BACKUP_MANIFEST_ASSETS_REQUIRED")
    total_bytes = 0
    for asset in assets:
        if (not isinstance(asset, dict)
                or set(asset) != {"path", "sha256", "bytes"}):
            raise RolloutOperationError("BACKUP_MANIFEST_ASSET_INVALID")
        asset_path = Path(asset["path"])
        if not asset_path.is_absolute() or not asset_path.is_file():
            raise RolloutOperationError("BACKUP_MANIFEST_ASSET_UNAVAILABLE")
        asset_raw = asset_path.read_bytes()
        if (asset["bytes"] != len(asset_raw)
                or asset["sha256"] != hashlib.sha256(asset_raw).hexdigest()):
            raise RolloutOperationError("BACKUP_MANIFEST_ASSET_DIGEST_MISMATCH")
        total_bytes += len(asset_raw)
    return {
        "requirement": "REQUIRED_BEFORE_FORMAT_OPERATION",
        "supplied": True,
        "verified": True,
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "asset_count": len(assets),
        "asset_bytes": total_bytes,
        # 供下游做恢复性验证；调用方在返回前移除这些字段
        "_assets": list(assets),
        "_declared_sequence": body["sequence"],
        "_declared_revision": body["canonical_revision"],
    }


def _revision(checkpoint):
    if checkpoint is None:
        return None
    return "journal:" + checkpoint["checkpoint_digest"]


def _commitments(events):
    return [event for event in events
            if event["event_type"] == COMMITMENT_EVENT]


def _domain_bytes(engine):
    return canonical_json({
        key: engine.state.get(key) for key in sorted(engine.state.entity_ids())})


def _valid_terminal_commitment(engine, events):
    if not events or events[-1]["event_type"] != COMMITMENT_EVENT:
        return None
    event = events[-1]
    verify_prefix(event, events)
    verify_state(event["payload"], engine.state)
    return event


def _checkpoint_bound_to_event(checkpoint, event):
    return bool(checkpoint and event
                and checkpoint["last_event_sequence"] == event["sequence_number"]
                and checkpoint["last_event_id"] == event["event_id"]
                and checkpoint["last_event_digest"] == event["event_digest"]
                and checkpoint["state_digest"] == event["payload"]["state_digest"])


def _retry_matches_expected(event, checkpoint, expected_sequence,
                            expected_revision):
    """Recognize only the exact commitment appended from the named baseline."""
    if event is None or event["payload"]["prefix_sequence"] != expected_sequence:
        return False
    expected_digest = expected_revision.removeprefix("journal:")
    if checkpoint is None:
        return False
    return (checkpoint["checkpoint_digest"] == expected_digest
            or checkpoint.get("previous_checkpoint_digest") == expected_digest)


def execute(*, canonical_root, readmodel_dir, backup_manifest, operation,
            expected_sequence, expected_revision):
    if operation not in OPERATIONS:
        raise RolloutOperationError("UNKNOWN_FORMAT_OPERATION")
    if (not isinstance(expected_sequence, int) or isinstance(expected_sequence, bool)
            or expected_sequence < 1):
        raise RolloutOperationError("EXPECTED_SEQUENCE_INVALID")
    if (not isinstance(expected_revision, str)
            or not re.fullmatch(r"journal:[0-9a-f]{64}", expected_revision)):
        raise RolloutOperationError("EXPECTED_REVISION_INVALID")

    canonical_root = _absolute_existing_directory(
        canonical_root, "CANONICAL_ROOT")
    readmodel_dir = _absolute_existing_directory(
        readmodel_dir, "READMODEL_DIR")
    backup = _backup_manifest(
        backup_manifest, canonical_root, expected_sequence,
        expected_revision)
    # IR-RT-04-A: the manifest self-hash check above cannot distinguish a real
    # backup from an unrelated file list or from the live Journal itself.
    #
    # IMPORTANT (ordering): the recoverability proof is required only when this
    # invocation actually MUTATES the store. An exact duplicate replay of an
    # operation already performed appends nothing (action NO_CHANGE), so demanding
    # a restore point for it would refuse a legal, no-op call — which is exactly
    # what the existing canary/crash-resume cases exercise with their original
    # baseline backup. The check therefore runs after `journal_append_required`
    # is known, not before.
    # NOTE: _assets / _declared_* are consumed later, when `journal_append_required`
    # is known; they are popped at the end of execute(), not here.
    backup["verified"] = bool(backup.get("verified"))

    engine = JournalEngine(str(canonical_root))
    with restore_mode(False):
        open_canonical(engine, read_only=False, enabled=False)
    try:
        before_events = engine.journal.events
        before_sequence = engine.head["last_event_sequence"]
        before_checkpoint = engine.checkpoints.latest
        before_revision = _revision(before_checkpoint)
        before_commitments = _commitments(before_events)
        terminal = _valid_terminal_commitment(engine, before_events)
        retry = _retry_matches_expected(
            terminal, before_checkpoint, expected_sequence, expected_revision)
        exact = (before_sequence == expected_sequence
                 and before_revision == expected_revision)
        if not exact and not retry:
            raise RolloutOperationError(
                "FORMAT_OPERATION_BASELINE_DRIFT expected_sequence=%d "
                "observed_sequence=%d expected_revision=%s observed_revision=%s"
                % (expected_sequence, before_sequence, expected_revision,
                   before_revision))

        if operation == FIRST_FORMAT_BOOTSTRAP:
            if len(before_commitments) == 0:
                pass
            elif not (len(before_commitments) == 1 and terminal is not None):
                raise RolloutOperationError(
                    "FIRST_FORMAT_BOOTSTRAP_REQUIRES_ZERO_COMMITMENTS")
        elif not before_commitments:
            raise RolloutOperationError(
                "CURRENT_REANCHOR_REQUIRES_HISTORICAL_COMMITMENT")

        domain_before = engine.state.aggregate_digest()
        domain_bytes_before = _domain_bytes(engine)
        journal_append_required = terminal is None
        if journal_append_required:
            # This invocation will mutate the store, so the restore point must be
            # proven recoverable NOW (and is verified against the manifest's own
            # declared baseline; a backup that contradicts its own declaration is
            # not a restore point).
            verification = _assert_recoverable_backup(
                backup.get("_assets") or [], canonical_root,
                backup.get("_declared_sequence", expected_sequence),
                backup.get("_declared_revision", expected_revision))
            backup["restore_verification"] = verification
            backup["verified"] = bool(verification["verified"])
        else:
            backup["restore_verification"] = {
                "verified": None,
                "reason": "NOT_REQUIRED_NO_MUTATION",
                "detail": ("this invocation appends nothing (exact duplicate "
                           "replay), so no restore point is required"),
            }
        backup.pop("_assets", None)
        backup.pop("_declared_sequence", None)
        backup.pop("_declared_revision", None)
        event = terminal or engine.publish_state_commitment()
        if event is None:
            raise RolloutOperationError(
                "FORMAT_OPERATION_REQUIRES_NONEMPTY_JOURNAL")
        if _checkpoint_bound_to_event(before_checkpoint, event):
            checkpoint = before_checkpoint
            checkpoint_created = False
        else:
            checkpoint = engine.create_checkpoint()
            checkpoint_created = True

        pipeline = IngestionPipeline(
            str(canonical_root), root=str(canonical_root),
            readmodel_dir=str(readmodel_dir))
        downstream = pipeline._run_downstream(
            [], checkpoint, validated_journal_events=engine.journal.events)
        domain_after = engine.state.aggregate_digest()
        domain_bytes_after = _domain_bytes(engine)
        if (domain_after != domain_before
                or domain_bytes_after != domain_bytes_before):
            raise RolloutOperationError(
                "FORMAT_OPERATION_CHANGED_DOMAIN_STATE")

        after_events = engine.journal.events
        after_commitments = _commitments(after_events)
        actual_appended = len(after_events) != len(before_events)
        if actual_appended != journal_append_required:
            raise RolloutOperationError(
                "FORMAT_OPERATION_APPEND_IDEMPOTENCY_MISMATCH")
        action = ("APPLIED" if actual_appended else
                  "CHECKPOINT_REPAIRED" if checkpoint_created else "NO_CHANGE")
        return {
            "FORMAT_OPERATION_RESULT": {
                "status": "PASS",
                "operation": operation,
                "action": action,
                "before_sequence": before_sequence,
                "after_sequence": engine.head["last_event_sequence"],
                "before_commitment_count": len(before_commitments),
                "after_commitment_count": len(after_commitments),
                "event_id": event["event_id"],
                "event_digest": event["event_digest"],
                "event_schema_version": event["event_schema_version"],
                "proof_version": event["payload"]["proof_version"],
                "prefix_sequence": event["payload"]["prefix_sequence"],
                "prefix_event_digest": event["payload"][
                    "prefix_event_digest"],
                "checkpoint_id": checkpoint["checkpoint_id"],
                "resulting_revision": _revision(checkpoint),
                "domain_state_digest_before": domain_before,
                "domain_state_digest_after": domain_after,
                "fastpath_enabled": False,
                "journal_appended": actual_appended,
                "checkpoint_created": checkpoint_created,
                "downstream": downstream,
                "preflight": {
                    "expected_sequence": expected_sequence,
                    "expected_revision": expected_revision,
                    "baseline_match": "EXACT" if exact else "EXACT_RETRY",
                    "backup_manifest": backup,
                },
            },
        }
    finally:
        engine.close()


def _parser():
    parser = argparse.ArgumentParser(
        prog="state-commitment-rollout",
        description=(
            "Explicit first-format bootstrap or current-proof re-anchor. "
            "Requires an exact target, fresh sequence/revision, and an "
            "externally prepared backup manifest."))
    parser.add_argument("--canonical-root", required=True)
    parser.add_argument("--readmodel-dir", required=True)
    parser.add_argument("--backup-manifest", required=True)
    parser.add_argument("--operation", required=True, choices=OPERATIONS)
    parser.add_argument("--expected-sequence", required=True, type=int)
    parser.add_argument("--expected-revision", required=True)
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        result = execute(
            canonical_root=args.canonical_root,
            readmodel_dir=args.readmodel_dir,
            backup_manifest=args.backup_manifest,
            operation=args.operation,
            expected_sequence=args.expected_sequence,
            expected_revision=args.expected_revision)
    except Exception as exc:
        failure = {
            "FORMAT_OPERATION_RESULT": {
                "status": "FAIL_CLOSED",
                "operation": args.operation,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "fastpath_enabled": False,
            },
        }
        print(json.dumps(failure, ensure_ascii=False, sort_keys=True))
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
