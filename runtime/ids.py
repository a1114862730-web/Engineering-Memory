"""ULID / 事件与 checkpoint ID 生成与校验。

ULID：128-bit（48-bit 毫秒时间戳 + 80-bit 随机），Crockford base32，26 字符，
首字符 0-7（schema v0.1 common.ulid pattern）。ULID timestamp 仅标识生成时间，
不得推导业务时间（契约 5.4 冻结规则）。
"""
import os
import re
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

# 与 schema v0.1 common.schema.json#/$defs/ulid 一致
ULID_RE = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
EVT_ID_RE = re.compile(r"^EVT-[0-7][0-9A-HJKMNP-TV-Z]{25}$")
CHK_ID_RE = re.compile(r"^CHK-[0-7][0-9A-HJKMNP-TV-Z]{25}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


def ulid():
    """生成 Crockford ULID（26 字符，首字符 0-7）。"""
    ts = int(time.time() * 1000) & 0xFFFFFFFFFFFF
    value = (ts << 80) | int.from_bytes(os.urandom(10), "big")
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def new_event_id():
    return "EVT-" + ulid()


def new_checkpoint_id():
    return "CHK-" + ulid()
