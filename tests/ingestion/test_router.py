"""GOAL-EMH-3 Room Admission 矩阵（R1-R4）。

  R1  project:sandbox-alpha 的 ACTIVE PROJECT Room -> ADMITTED
  R2  GLOBAL（GLOBAL/ALWAYS 或 GLOBAL/ACTIVE）-> DENIED（ROOM_GLOBAL_FORBIDDEN）
  R3  CLOSED Room -> DENIED（ROOM_NOT_ACTIVE）；unknown room -> DENIED
      （ROOM_NOT_FOUND）
  R4  非 scope project（project:sandbox-beta 等）-> DENIED（ROOM_OUT_OF_SCOPE）
  R5  project:quant-research-workbench 的 ACTIVE PROJECT Room -> ADMITTED
      （GOAL-EMH-5 §6 显式 bounded admission policy 扩展）

运行：python -m unittest tests.ingestion.test_router
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.ids import ulid
from runtime.state import CanonicalState

from ingestion.router import (ALLOWED_PROJECT_IDS, DECISION_ADMITTED,
                              DECISION_DENIED, REASON_OK,
                              REASON_ROOM_GLOBAL_FORBIDDEN, REASON_ROOM_NOT_ACTIVE,
                              REASON_ROOM_NOT_FOUND, REASON_ROOM_OUT_OF_SCOPE,
                              admit, assert_admitted, RoomAdmissionError)


def _room(room_id=None, room_type="PROJECT", status="ACTIVE",
          project_id="project:sandbox-alpha"):
    return {
        "room_id": room_id or ("ROOM-" + ulid()),
        "room_type": room_type, "status": status, "project_id": project_id,
    }


def _state_with(room):
    st = CanonicalState()
    st.restore_entity(room["room_id"], "ROOM", room)
    return st


class TestRoomAdmissionMatrix(unittest.TestCase):

    # ---- R1: sandbox-alpha ACTIVE admit ----
    def test_r1_active_sandbox_alpha_admitted(self):
        room = _room()
        decision, reason, returned = admit(_state_with(room), room["room_id"])
        self.assertEqual(decision, DECISION_ADMITTED)
        self.assertEqual(reason, REASON_OK)
        self.assertEqual(returned["room_id"], room["room_id"])
        # assert_admitted 返回 room 实体
        self.assertEqual(assert_admitted(_state_with(room), room["room_id"])["room_id"],
                         room["room_id"])

    # ---- R2: GLOBAL deny ----
    def test_r2_global_always_denied(self):
        room = _room(room_type="GLOBAL", status="ALWAYS", project_id=None)
        decision, reason, _ = admit(_state_with(room), room["room_id"])
        self.assertEqual(decision, DECISION_DENIED)
        self.assertEqual(reason, REASON_ROOM_GLOBAL_FORBIDDEN)

    def test_r2_global_active_denied(self):
        room = _room(room_type="GLOBAL", status="ACTIVE", project_id=None)
        decision, reason, _ = admit(_state_with(room), room["room_id"])
        self.assertEqual(decision, DECISION_DENIED)
        self.assertEqual(reason, REASON_ROOM_GLOBAL_FORBIDDEN)

    # ---- R3: CLOSED / unknown deny ----
    def test_r3_closed_denied(self):
        room = _room(status="CLOSED")
        decision, reason, _ = admit(_state_with(room), room["room_id"])
        self.assertEqual(decision, DECISION_DENIED)
        self.assertEqual(reason, REASON_ROOM_NOT_ACTIVE)

    def test_r3_unknown_room_denied(self):
        decision, reason, room = admit(_state_with(_room()), "ROOM-" + ulid())
        self.assertEqual(decision, DECISION_DENIED)
        self.assertEqual(reason, REASON_ROOM_NOT_FOUND)
        self.assertIsNone(room)

    # ---- R4: 非 scope project deny ----
    def test_r4_other_project_denied(self):
        room = _room(project_id="project:sandbox-beta")
        decision, reason, _ = admit(_state_with(room), room["room_id"])
        self.assertEqual(decision, DECISION_DENIED)
        self.assertEqual(reason, REASON_ROOM_OUT_OF_SCOPE)

    def test_r4_assert_admitted_raises(self):
        room = _room(status="CLOSED")
        with self.assertRaises(RoomAdmissionError):
            assert_admitted(_state_with(room), room["room_id"])

    # ---- R5: quant-research-workbench ACTIVE admit（GOAL-EMH-5 §6） ----
    def test_r5_quant_project_admitted(self):
        room = _room(project_id="project:quant-research-workbench")
        decision, reason, returned = admit(_state_with(room), room["room_id"])
        self.assertEqual(decision, DECISION_ADMITTED)
        self.assertEqual(reason, REASON_OK)
        self.assertEqual(returned["project_id"], "project:quant-research-workbench")

    def test_r5_allowed_set_is_explicit_and_bounded(self):
        # §6：显式 bounded policy——不是"所有 ACTIVE Room 自动允许"
        self.assertEqual(ALLOWED_PROJECT_IDS,
                         frozenset({"project:sandbox-alpha",
                                    "project:quant-research-workbench"}))


if __name__ == "__main__":
    unittest.main()
