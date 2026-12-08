"""Ingestion Receipt：每次 ingestion 的如实审计记录（GOAL-EMH-3 §12/§31）。

存储：{root}/ingestion/receipts/{ingestion_id}.json（canonical JSON 单文件）。
receipt 内容由 pipeline 构造并随状态机推进更新；PARTIALLY_COMMITTED 时如实
记录已提交事件（无 multi-event transaction，不掩盖部分失败）。

完整 envelope 单独持久化到 {root}/ingestion/envelopes/{ingestion_id}.json，
replay / 审计无需原始文件仍可核验字节 identity。
"""
import json
import os
import tempfile

from runtime.atomic_files import sync_directory
from runtime.jcs import canonical_json

RECEIPT_SCHEMA_VERSION = "0.1"


class ReceiptError(ValueError):
    """receipt 读写失败。"""


def _receipt_dir(root):
    return os.path.join(root, "ingestion", "receipts")


def _envelope_dir(root):
    return os.path.join(root, "ingestion", "envelopes")


def write_receipt(root, ingestion_id, payload):
    """持久化 receipt（canonical JSON 单文件，覆盖写——receipt 是当前状态快照，
    历史状态在 registry.jsonl 中 append-only 留痕）。返回绝对路径。"""
    if "ingestion_id" not in payload or payload["ingestion_id"] != ingestion_id:
        raise ReceiptError("receipt payload.ingestion_id 与路径不一致")
    path = os.path.join(_receipt_dir(root), ingestion_id + ".json")
    _atomic_write_json(path, payload)
    return path


def load_receipt(root, ingestion_id):
    """读取 receipt；不存在返回 None。"""
    path = os.path.join(_receipt_dir(root), ingestion_id + ".json")
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        try:
            return json.load(fh)
        except ValueError as exc:
            raise ReceiptError("receipt JSON 损坏: %s: %s" % (path, exc)) from exc


def save_envelope(root, envelope):
    """完整 envelope 持久化（canonical JSON；用于 replay 与字节级核验）。"""
    path = os.path.join(_envelope_dir(root), envelope["ingestion_id"] + ".json")
    _atomic_write_json(path, envelope)
    return path


def _atomic_write_json(path, payload):
    """Write one canonical JSON snapshot via same-filesystem fsync + replace."""
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=".%s." % os.path.basename(path), suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write((canonical_json(payload) + "\n").encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
        sync_directory(parent)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def load_envelope(root, ingestion_id):
    """读取已持久化 envelope；不存在返回 None。"""
    path = os.path.join(_envelope_dir(root), ingestion_id + ".json")
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        try:
            return json.load(fh)
        except ValueError as exc:
            raise ReceiptError("envelope JSON 损坏: %s: %s" % (path, exc)) from exc
