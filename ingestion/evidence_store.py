"""EvidenceStore：content-addressed immutable evidence retention（GOAL-EMH-3 G2）。

语义（G2 Immutable Evidence Retention）：
- 路径：{root}/evidence/{sha256}/source.bin（exact original bytes）+ meta.json
- source.bin 不可变：同 hash 已存在 -> 机械验证既有字节一致后返回既有记录，
  绝不重写（content-addressed，天然幂等）；
- snapshot 时机械验证：payload exact bytes 的 SHA-256 == envelope
  source_content_hash（不符 -> EvidenceError，拒绝入店）；
- 不是 Canonical Truth、不是 Memory Entity：只是 Provenance 可验证的
  immutable evidence carrier（provenance.content_hash -> evidence/{hash}/source.bin）。

Secret Evidence Policy（G2 Secret Evidence Policy）：
- SECRET_BLOCKED 在 pipeline 的 snapshot 调用之前早退（zero canonical append），
  evidence store 因此恒 0 secret bytes——本类不提供任何"擦除"路径，
  只保证 secret 永不进入。

UNKNOWN / REVIEW_REQUIRED：第一版策略为 not retained until approved——
snapshot 仅在 explicit approve 通过后调用，quarantine 不实现。
"""
import hashlib
import json
import os
import tempfile

from runtime.jcs import canonical_json

from .envelope import payload_to_bytes, source_bytes_sha256

EVIDENCE_SCHEMA_VERSION = "0.1"


class EvidenceError(ValueError):
    """evidence 入店/核验失败（不可自动处理）。"""


def _evidence_dir(root):
    return os.path.join(root, "evidence")


class EvidenceStore:
    """content-addressed immutable evidence store（单 root 实例）。"""

    def __init__(self, root):
        self.root = root
        self.dir = _evidence_dir(root)

    # ---- snapshot ----
    def snapshot(self, envelope):
        """envelope -> immutable evidence snapshot。

        从 envelope payload 提取 exact bytes（自包含，无需原始文件），机械验证
        SHA-256 == source_content_hash 后写入 evidence/{hash}/source.bin。
        幂等：同 hash 已存在 -> 验证字节一致，返回既有记录（不重写、不改 meta）。
        返回 record dict：{content_hash, bytes, path, stored_at, ...meta}。
        """
        content_hash = envelope["source_content_hash"]
        raw = payload_to_bytes(envelope["payload"])
        if source_bytes_sha256(raw) != content_hash:
            raise EvidenceError(
                "payload bytes SHA-256 与 envelope.source_content_hash 不一致（%s）"
                % content_hash)
        target = os.path.join(self.dir, content_hash)
        bin_path = os.path.join(target, "source.bin")
        meta_path = os.path.join(target, "meta.json")
        if os.path.isfile(bin_path):
            existing = self.load(content_hash)
            if existing != raw:
                raise EvidenceError(
                    "evidence 冲突：同 hash 既有字节不一致（immutable 违反）: %s"
                    % content_hash)
            with open(meta_path, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
            meta["path"] = bin_path  # path 为运行时派生字段，不写入 meta.json
            return meta
        os.makedirs(target, exist_ok=True)
        # 先写临时文件再原子替换，避免半写字节成为"合法 evidence"
        fd, tmp_path = tempfile.mkstemp(dir=target, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            os.replace(tmp_path, bin_path)
        except BaseException:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
        meta = {
            "evidence_schema_version": EVIDENCE_SCHEMA_VERSION,
            "content_hash": content_hash,
            "bytes": len(raw),
            "immutable": True,
            "stored_at": envelope["received_at"],
            "ingestion_id": envelope["ingestion_id"],
            "source_type": envelope["source_type"],
            "source_ref": envelope["source_ref"],
            "source_revision": envelope.get("source_revision"),
            "source_filename": envelope["payload"].get("source_filename"),
        }
        with open(meta_path, "w", encoding="utf-8") as fh:
            fh.write(canonical_json(meta))
            fh.write("\n")
        meta["path"] = bin_path  # path 为运行时派生字段，不写入 meta.json
        return dict(meta)

    # ---- 核验 / 读取 ----
    def verify(self, content_hash):
        """机械核验：stored bytes SHA-256 == content_hash（DA4）。"""
        raw = self.load(content_hash)
        if raw is None:
            return False
        return hashlib.sha256(raw).hexdigest() == content_hash

    def load(self, content_hash):
        """读取 evidence exact bytes；不存在返回 None。"""
        bin_path = os.path.join(self.dir, content_hash, "source.bin")
        if not os.path.isfile(bin_path):
            return None
        try:
            with open(bin_path, "rb") as fh:
                return fh.read()
        except OSError as exc:
            raise EvidenceError("evidence 读取失败: %s: %s" % (bin_path, exc)) from exc

    def has(self, content_hash):
        return os.path.isfile(os.path.join(self.dir, content_hash, "source.bin"))

    def entries(self):
        """全部 evidence record（content_hash 排序）。"""
        if not os.path.isdir(self.dir):
            return []
        out = []
        for name in sorted(os.listdir(self.dir)):
            meta_path = os.path.join(self.dir, name, "meta.json")
            if os.path.isfile(meta_path):
                try:
                    with open(meta_path, "r", encoding="utf-8") as fh:
                        meta = json.load(fh)
                except ValueError:
                    continue
                meta["path"] = os.path.join(self.dir, name, "source.bin")
                out.append(meta)
        return out

    def total_bytes(self):
        """evidence store 中全部 source.bin 字节数（DA7：secret 场景必须为 0）。"""
        return sum(e.get("bytes") or 0 for e in self.entries())
