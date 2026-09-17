"""B3 权限不变量守护：`catalog_discoverable=False` 的 room **身份**不得泄漏。

背景（本卡 11.3.4 的裁决）：`hidden_room_count` 只报告"有多少个被显式隐藏"，
**不复述** `hidden` 列表。这是"聚合可见、身份不可见"的取舍，理由是：
不报计数会让"无隐藏 room"与"有隐藏但被静默过滤"不可区分。

该裁决此前**没有任何测试守护** —— 把 `hidden` 列表接进返回值也不会被任何用例抓住。
本模块把裁决变成机器可检查的不变量：

  1. 隐藏 room 的 `room_id` 不出现在返回值的**任何位置**（含嵌套与字符串化）；
  2. 隐藏 room **不被** `rooms` / `discoverable_closed_rooms` 收录；
  3. 返回键集合就是声明的那些（防止悄悄多接一个字段）；
  4. 计数本身仍可见（否则重新引入不可区分性）。

`_scope_block` 是 RC-34 修复的**唯一**承载点（`recall.py:320`，仅被 `:148` 调用），
因此直接以最小 fake canon 驱动它即可精确锁定该不变量，无需构造完整世界。
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "console"))

from console_runtime.recall import RecallEngine  # noqa: E402

HIDDEN = "ROOM-TEST-HIDDEN-0000000000001"
VISIBLE_CLOSED = "ROOM-TEST-CLOSED-0000000000002"
SCOPED_ACTIVE = "ROOM-TEST-ACTIVE-0000000000003"
UNSCOPED_OPEN = "ROOM-TEST-OPEN-00000000000004"
FOREIGN_HIDDEN = "ROOM-TEST-FOREIGN-HIDDEN-0000005"
CALLER_PROJECT = "project:t"


class _FakeCanon:
    def __init__(self, extra=()):
        self._extra = list(extra)

    def rooms(self):
        return [
            {"room_id": SCOPED_ACTIVE, "status": "ACTIVE", "room_type": "ROOM",
             "project_id": CALLER_PROJECT, "title": "scoped active",
             "catalog_discoverable": True, "summary_readable": True},
            {"room_id": VISIBLE_CLOSED, "status": "CLOSED", "room_type": "ROOM",
             "project_id": CALLER_PROJECT, "title": "visible closed",
             "catalog_discoverable": True, "summary_readable": True},
            {"room_id": HIDDEN, "status": "CLOSED", "room_type": "ROOM",
             "project_id": CALLER_PROJECT, "title": "SECRET TITLE",
             "catalog_discoverable": False, "summary_readable": False},
            {"room_id": UNSCOPED_OPEN, "status": "ACTIVE", "room_type": "ROOM",
             "project_id": "project:other", "title": "other project",
             "catalog_discoverable": True, "summary_readable": True},
        ] + self._extra


def _foreign_hidden():
    # 另一个项目里新增一个显式不可发现的 CLOSED Room：它不属于调用方的授权范围。
    return {"room_id": FOREIGN_HIDDEN, "status": "CLOSED", "room_type": "ROOM",
            "project_id": "project:other", "title": "FOREIGN SECRET TITLE",
            "catalog_discoverable": False, "summary_readable": False}


def _block(extra=()):
    engine = RecallEngine.__new__(RecallEngine)   # 只测 _scope_block，不建世界
    req = {"budget": 8000, "include_history": False, "include_provenance": False}
    return engine._scope_block(_FakeCanon(extra), {SCOPED_ACTIVE, "ROOM-GLOBAL"},
                               req, CALLER_PROJECT)


class TestB3HiddenRoomIdentity(unittest.TestCase):

    def test_hidden_room_id_never_appears_anywhere(self):
        blob = json.dumps(_block(), ensure_ascii=False)
        self.assertNotIn(HIDDEN, blob,
                         "被显式隐藏的 room_id 不得出现在返回值的任何位置")

    def test_hidden_title_never_appears(self):
        blob = json.dumps(_block(), ensure_ascii=False)
        self.assertNotIn("SECRET TITLE", blob,
                         "被显式隐藏的 room title 不得泄漏")

    def test_hidden_room_not_listed_in_rooms_or_discoverable(self):
        block = _block()
        listed = ({r["room_id"] for r in block["rooms"]}
                  | {r["room_id"] for r in block["discoverable_closed_rooms"]})
        self.assertNotIn(HIDDEN, listed)

    def test_return_keys_are_exactly_the_declared_set(self):
        self.assertEqual(
            set(_block()),
            {"room_ids", "rooms", "discoverable_closed_rooms", "hidden_room_count",
             "budget", "include_history", "include_provenance"},
            "返回键集合是权限契约的一部分：多接一个字段就是新的泄漏面")

    def test_hidden_count_is_reported_but_not_identity(self):
        block = _block()
        self.assertEqual(block["hidden_room_count"], 1,
                         "本项目范围内的计数必须可见，否则无法区分"
                         "『无隐藏』与『被静默裁剪』")
        self.assertIsInstance(block["hidden_room_count"], int)
        self.assertNotIsInstance(block["hidden_room_count"], (list, dict, tuple))

    def test_foreign_project_hidden_room_does_not_move_the_caller_count(self):
        """IR-C1-F05：计数只在调用方本项目（含 GLOBAL）范围内成立。

        修正前 `hidden_room_count` 遍历**全体** Room，因此另一个项目新增一个
        显式不可发现的 CLOSED Room 就会让本项目响应从 0 变 1——那是跨项目聚合，
        不属于调用方的授权范围，也不符合"`canon.rooms()` 只含本项目"的错误声明。
        """
        baseline = _block()
        moved = _block(extra=[_foreign_hidden()])
        self.assertEqual(baseline["hidden_room_count"], 1)
        self.assertEqual(moved["hidden_room_count"], 1,
                         "别的项目新增隐藏 Room 不得改变本项目的计数")
        blob = json.dumps(moved, ensure_ascii=False)
        self.assertNotIn(FOREIGN_HIDDEN, blob, "跨项目隐藏 Room 的身份不得出现")
        self.assertNotIn("FOREIGN SECRET TITLE", blob, "跨项目隐藏 Room 的标题不得出现")

    def test_scoped_room_keeps_full_identity_and_visible_closed_stays_discoverable(self):
        block = _block()
        self.assertIn(SCOPED_ACTIVE, {r["room_id"] for r in block["rooms"]})
        self.assertIn(VISIBLE_CLOSED,
                      {r["room_id"] for r in block["discoverable_closed_rooms"]},
                      "Closed != Invisible：可发现的 CLOSED room 仍须可发现")

    def test_out_of_scope_open_room_is_absent_entirely(self):
        blob = json.dumps(_block(), ensure_ascii=False)
        self.assertNotIn(UNSCOPED_OPEN, blob,
                         "scope 外且非 CLOSED/ARCHIVED 的 room 连存在性都不暴露")


if __name__ == "__main__":
    unittest.main()
