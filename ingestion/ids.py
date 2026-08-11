"""Ingestion 层 ID：ingestion_id 生成 / 确定性 candidate entity ID。

- ingestion_id = "ING-" + ULID（ULID timestamp 仅标识生成时间，不得推导业务时间，
  与 runtime/ids.py 同一规则）。
- candidate entity ID 必须是 canonical entityId（前缀 + ULID 26 字符，首字符 0-7），
  且要求 **确定性派生**：dry-run 重复执行产生相同 candidate ID（D4 review packet
  deterministic），同时使 dedup 能按 candidate identity 机械检测。
  确定性派生：seed = SHA-256( JCS({source_content_hash, entity_type, index}) )
  -> 取前 16 字节 -> 清除最高 3 bit（保证首字符 0-7）-> Crockford base32 编码。

同一 source_content_hash 的同一实体槽位永远生成同一 ID；不同 source（不同 hash）
必然生成不同 ID（即使 claim 文本相同），保证「new source with same claim」不会
与既有实体 ID 碰撞。
"""
import hashlib
import os
import re
import time

from runtime.ids import ULID_RE  # 复用 runtime ULID 校验（Crockford，首字符 0-7）

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

ING_ID_RE = re.compile(r"^ING-[0-7][0-9A-HJKMNP-TV-Z]{25}$")


def ulid():
    """生成 Crockford ULID（26 字符，首字符 0-7）。"""
    ts = int(time.time() * 1000) & 0xFFFFFFFFFFFF
    value = (ts << 80) | int.from_bytes(os.urandom(10), "big")
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def new_ingestion_id():
    return "ING-" + ulid()


def deterministic_ulid_from(seed_bytes):
    """从 seed bytes 派生确定性 ULID（26 字符，首字符 0-7，满足 ULID_RE）。

    seed 必须来自稳定的 canonical 输入（如 source_content_hash）；
    相同 seed -> 相同 ULID；不同 seed -> 不同 ULID（哈希碰撞概率可忽略）。
    """
    digest = hashlib.sha256(seed_bytes).digest()
    value = int.from_bytes(digest[:16], "big") & 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    out = "".join(reversed(chars))
    if not ULID_RE.match(out):
        raise AssertionError("确定性 ULID 派生失败（不满足 ULID_RE）: %r" % out)
    return out


def deterministic_entity_id(prefix, seed_text):
    """确定性 canonical entity ID = prefix + deterministic ULID。

    seed_text 必须稳定（normalizer 构造：source_content_hash + entity_type + index）。
    """
    return prefix + deterministic_ulid_from(seed_text.encode("utf-8"))
