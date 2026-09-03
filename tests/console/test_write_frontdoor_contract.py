from console.console_runtime.write_frontdoor_contract import (
    build_write_frontdoor_contract,
)


def test_full_contract_exposes_mainline_navigation_and_lane_state():
    contract = build_write_frontdoor_contract("FULL")
    semantics = contract["receipt_first"]["receipt_semantics"]
    profile = semantics["mapping"]["MAINLINE_NAVIGATION"]
    navigation = semantics["current_context_navigation"]

    assert profile["current_context_effect"] == \
        "EXPLICIT_PRIMARY_MAINLINE"
    assert profile["required_resulting_state_fields"] == [
        "active_goal", "lane_state", "current_phase", "latest_decision",
        "next_action", "blockers",
    ]
    assert navigation["lane_state"]["allowed_values"] == [
        "ACTIONABLE", "EXTERNAL_WAIT", "INTERNAL_BLOCKED",
    ]
    assert navigation["lane_state"]["explicit_only"] is True
    assert navigation["legacy_direct_goal_id_fallback"] == {
        "allowed_when_no_explicit_mainline_anchor": True,
        "allowed_to_override_explicit_anchor": False,
    }


def test_receipt_first_section_exposes_projection_keys_and_no_scheduler():
    contract = build_write_frontdoor_contract("RECEIPT_FIRST")
    semantics = contract["receipt_first"]["receipt_semantics"]
    navigation = semantics["current_context_navigation"]

    assert "MAINLINE_NAVIGATION" in semantics["known_receipt_types"]
    assert navigation["projection_readable_fields"] == [
        "active_goal", "current_phase", "latest_decision", "next_action",
        "blockers", "parallel_lanes",
    ]
    assert navigation["ordinary_receipt_effect"] == \
        "ENGINEERING_FACT_ONLY_NO_EXPLICIT_MAINLINE_OVERRIDE"
    assert navigation["historical_lane_backfill"] is False
    assert navigation["scheduler_or_priority_semantics"] is False


def test_resulting_state_field_semantics_reject_invented_projection_keys():
    contract = build_write_frontdoor_contract("RECEIPT_FIRST")
    resulting_state = contract["receipt_first"]["field_semantics"][
        "outcome.resulting_state"]

    assert resulting_state["current_context_readable_keys"] == [
        "active_goal", "current_phase", "latest_decision", "next_action",
        "blockers", "lane_state",
    ]
    assert resulting_state["unknown_keys_change_current_context"] is False
