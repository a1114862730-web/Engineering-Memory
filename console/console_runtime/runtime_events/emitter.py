"""Generic Emitter（GOAL-EMH-NATURAL-MEMORY-FORMATION-1 / Package A §11）。

职责仅限：
  输入 Runtime Event -> 本地校验 -> 交给 Collector -> 返回结构化 receipt

- 不建立 daemon / watcher / Windows Service / background monitor / terminal
  scraper；首版提供 Python function（emit/emit_event）+ 一个最小 CLI 入口；
- 本包不接真实 AI 触发器（Codex / DeepSeek / Execution Guard / PowerShell
  自动触发器均属下一包）；CLI 只接受显式送入的标准 Event Envelope；
- emitter 不创建 Candidate 时以 receipt 形式如实返回（accepted/reason）。
"""
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

# 引导（与 console/emh.py 同风格）：console/（console_runtime 包）与工作区根
# （runtime/ingestion 包）加入 sys.path。使 CLI 可从任意 cwd 直接执行：
#   python console/console_runtime/runtime_events/emitter.py emit ...
#   cd console && python -m console_runtime.runtime_events.emitter emit ...
# 作为库导入时幂等（仅插入路径）。
_CONSOLE_ROOT = str(Path(__file__).resolve().parents[2])
if _CONSOLE_ROOT not in sys.path:
    sys.path.insert(0, _CONSOLE_ROOT)
_WORKSPACE = str(Path(__file__).resolve().parents[3])
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from console_runtime.runtime_events.collector import Collector  # noqa: E402
from console_runtime.runtime_events.contract import (  # noqa: E402
    RUNTIME_EVENT_CONTRACT_ID, RUNTIME_EVENT_VERSION,
    EVENT_TYPES, SOURCE_TYPES, RuntimeEventError,
    safe_validation_diagnostic, validate_event)

# 可选字段的 CLI 开关（映射到契约 optional 字段）
_CLI_OPTIONAL_FIELDS = ("project_id", "room_id", "goal_id", "task_id",
                        "actor", "source_ref")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


class GenericEmitter:
    """最小 Generic Emitter：组装/校验事件 -> Collector -> receipt。

    Pre-B §13/§14：默认 dry-run（漏参数只能少写，不能多写）；真实写必须
    显式 dry_run=False 且 Collector 已启用 real intake。
    """

    def __init__(self, collector=None):
        self.collector = collector if collector is not None else Collector()

    def emit(self, event, *, dry_run=True):
        """直接送入完整 Runtime Event（dict）；本地校验先行（fail closed）。

        校验失败返回 accepted=False 的结构化 receipt（不抛异常、不创建
        Candidate）；业务拒绝（noise/duplicate/HUMAN_RULING 策略）同样以
        receipt.accepted=False 返回。

        dry_run 默认 True（Pre-B §13）：不带参数只观察，不写真实 Candidate。
        """
        try:
            validate_event(event)
        except RuntimeEventError as exc:
            diagnostic = safe_validation_diagnostic(exc)
            return {
                "accepted": False,
                "event_type": None,
                "source_type": None,
                "mapped_candidate_type": None,
                "noise_filtered": False,
                "duplicate": False,
                "candidate_would_be_created": False,
                "reason": "VALIDATION_FAILED:%s" %
                          diagnostic["reason_code"],
                "candidate_id": None,
                "dry_run": dry_run,
                "event_key": None,
            }
        return self.collector.process(event, dry_run=dry_run)

    def emit_event(self, *, event_type, source_type, summary, occurred_at=None,
                   project_id=None, room_id=None, goal_id=None, task_id=None,
                   actor=None, source_ref=None, evidence_refs=None,
                   metadata=None, dry_run=True):
        """按字段组装 Runtime Event 并 emit（机器调用主入口）。

        Pre-B §17/§18：真实写入（dry_run=False）必须显式提供 occurred_at
        与稳定 producer 引用（source_ref / metadata.report_id，Collector
        层强制），retry 必须重放第一次生成的原始事件；dry-run 下 occurred_at
        缺省取当前 UTC 仅供观察。
        """
        if not dry_run and occurred_at is None:
            return {
                "accepted": False,
                "event_type": event_type,
                "source_type": source_type,
                "mapped_candidate_type": None,
                "noise_filtered": False,
                "duplicate": False,
                "candidate_would_be_created": False,
                "reason": "REAL_WRITE_REJECTED: 真实写入必须显式提供 "
                           "occurred_at（retry 重放原始事件，不得重新生成）",
                "candidate_id": None,
                "dry_run": False,
                "event_key": None,
            }
        event = {
            "runtime_event_version": RUNTIME_EVENT_VERSION,
            "event_type": event_type,
            "source_type": source_type,
            "occurred_at": occurred_at if not dry_run else (occurred_at or now_iso()),
            "summary": summary,
        }
        for key, value in (
                ("project_id", project_id), ("room_id", room_id),
                ("goal_id", goal_id), ("task_id", task_id),
                ("actor", actor), ("source_ref", source_ref)):
            if value is not None:
                event[key] = value
        if evidence_refs is not None:
            event["evidence_refs"] = list(evidence_refs)
        if metadata is not None:
            event["metadata"] = dict(metadata)
        return self.emit(event, dry_run=dry_run)


def main(argv=None):
    """最小 CLI：emitter.py emit ...（也可 python -m 方式运行）。"""
    import json
    parser = argparse.ArgumentParser(
        prog="emh-runtime-event-emitter",
        description="EMH Runtime Event Emitter（%s）" % RUNTIME_EVENT_CONTRACT_ID)
    sub = parser.add_subparsers(dest="command", required=True)
    emit_p = sub.add_parser("emit", help="送入一个 Runtime Event")
    emit_p.add_argument("--event-type", required=True,
                        choices=EVENT_TYPES, help="domain event type 白名单")
    emit_p.add_argument("--source-type", required=True,
                        choices=SOURCE_TYPES,
                        help="Source Classification（4 类）")
    emit_p.add_argument("--summary", required=True, help="事件摘要（非空）")
    emit_p.add_argument("--occurred-at", default=None,
                        help="ISO-8601 时间戳（缺省取当前 UTC；真实写必须显式提供）")
    mode = emit_p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="只做校验/预测，零写入（默认）")
    mode.add_argument("--commit", action="store_true",
                      help="显式真实 intake（与 --dry-run 互斥；要求 Collector "
                           "enable_real_intake）")
    for field in _CLI_OPTIONAL_FIELDS:
        emit_p.add_argument("--" + field.replace("_", "-"), default=None)
    emit_p.add_argument("--metadata-json", default=None,
                        help="metadata 对象（JSON 字符串）")
    args = parser.parse_args(argv)

    metadata = None
    if args.metadata_json:
        try:
            metadata = json.loads(args.metadata_json)
        except json.JSONDecodeError as exc:
            print("metadata-json 不是合法 JSON: %s" % exc, file=sys.stderr)
            return 2
        if not isinstance(metadata, dict):
            print("metadata-json 必须为 JSON 对象", file=sys.stderr)
            return 2
    # Pre-B §14：默认 dry-run；--commit 才允许真实 intake；
    # --commit 与 --dry-run 由 argparse 互斥组强制互斥。
    real_commit = args.commit
    collector = Collector(enable_real_intake=real_commit)
    emitter = GenericEmitter(collector=collector)
    try:
        receipt = emitter.emit_event(
            event_type=args.event_type, source_type=args.source_type,
            summary=args.summary, occurred_at=args.occurred_at,
            project_id=args.project_id, room_id=args.room_id,
            goal_id=args.goal_id, task_id=args.task_id, actor=args.actor,
            source_ref=args.source_ref, metadata=metadata,
            dry_run=not real_commit)
    except Exception as exc:
        print("EMIT_FAILED: %r" % (exc,), file=sys.stderr)
        return 1
    # 结构化 receipt 以 JSON 输出（机器可解析；非 dry-run 错误同样 JSON）
    print(json.dumps(receipt, ensure_ascii=False))
    return 0 if receipt["accepted"] else 1


if __name__ == "__main__":
    sys.exit(main())
