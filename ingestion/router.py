"""RoomAdmission：requested_room_id -> canonical ROOM 实体准入判定（GOAL-EMH-3 §8）。

Canonical-backed admission policy：
- 只接受 canonical state 中明确存在的 ACTIVE PROJECT Room；
- 项目身份与 room 生命周期由 canonical 决定，不维护第二份项目 allowlist；
- 该 policy 是运行期判定事实，不是 Canonical Truth（Room 创建/状态变更
  仍以 canonical Journal 为准）；
- GLOBAL（room_type=GLOBAL / status=ALWAYS）-> DENIED（GLOBAL promotion 禁用，
  摄取不得直接进入全局空间）；
- CLOSED / ARCHIVED Room -> DENIED（detail 已退出默认检索）；
- unknown room（canonical state 中不存在）-> DENIED。

判定事实源 = canonical state（Journal 重放重建的 ROOM 实体），与 Journal 同链；
不引入任何独立 room 名单。admit 是纯函数（只读 state，不修改）。
"""


class RoomAdmissionError(ValueError):
    """准入拒绝（DENIED）；message 即 reason。"""


DECISION_ADMITTED = "ADMITTED"
DECISION_DENIED = "DENIED"

REASON_OK = "OK"
REASON_ROOM_NOT_FOUND = "ROOM_NOT_FOUND"
REASON_ROOM_NOT_ACTIVE = "ROOM_NOT_ACTIVE"
REASON_ROOM_GLOBAL_FORBIDDEN = "ROOM_GLOBAL_FORBIDDEN"
REASON_ROOM_OUT_OF_SCOPE = "ROOM_OUT_OF_SCOPE"


def admit(state, requested_room_id):
    """准入判定：返回 (decision, reason, room_entity_or_None)。

    state: runtime.state.CanonicalState（read-only 查询）。
    DENIED 时 room 为 None；ADMITTED 时 room 为 canonical ROOM 实体 dict。
    """
    entry = state.get(requested_room_id)
    if entry is None:
        return DECISION_DENIED, REASON_ROOM_NOT_FOUND, None
    room_type, room = entry
    if room_type != "ROOM":
        return DECISION_DENIED, REASON_ROOM_NOT_FOUND, None
    status = room.get("status")
    if status == "ALWAYS" or room.get("room_type") == "GLOBAL":
        return DECISION_DENIED, REASON_ROOM_GLOBAL_FORBIDDEN, room
    if status != "ACTIVE":
        return DECISION_DENIED, REASON_ROOM_NOT_ACTIVE, room
    if (room.get("room_type") != "PROJECT"
            or not isinstance(room.get("project_id"), str)
            or not room.get("project_id")):
        return DECISION_DENIED, REASON_ROOM_OUT_OF_SCOPE, room
    return DECISION_ADMITTED, REASON_OK, room


def assert_admitted(state, requested_room_id):
    """DENIED -> 抛 RoomAdmissionError（pipeline 写入前 REJECT 用）。"""
    decision, reason, room = admit(state, requested_room_id)
    if decision != DECISION_ADMITTED:
        raise RoomAdmissionError(
            "ROOM_ADMISSION_DENIED %s: %s（仅接受 canonical 中明确存在的 "
            "ACTIVE PROJECT Room）" % (requested_room_id, reason))
    return room
