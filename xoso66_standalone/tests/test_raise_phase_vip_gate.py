# -*- coding: utf-8 -*-

from unittest.mock import patch

from xoso66_ws_pool import (
    RAISE_PHASE_MIN_VIP_LEVEL,
    request_ws_open,
    row_daily_bet_cap_vnd,
    row_meets_raise_phase_min_vip,
    vip_level_number,
)


def _cfg(*, cap: int) -> dict:
    return {
        "daily_bet_cap_reset": {"value_vnd": 895_000},
        "auto_bet": {
            "daily_bet_cap_vnd": cap,
            "bet_step_vnd": 10_000,
            "daily_bet_cap_deposit_raise_enabled": True,
            "daily_bet_cap_deposit_raise_vnd": 1_005_000,
            "daily_bet_cap_deposit_raise_min_deposit_vnd": 0,
            "daily_bet_cap_raise_vnd": 2_695_000,
            "min_jackpot_vnd": 1,
        },
    }


def test_vip_level_number_parses_common_labels():
    assert vip_level_number({"vip_level": "VIP4"}) == 4
    assert vip_level_number({"vip_level": "vip 12"}) == 12
    assert vip_level_number({"vip_level": "3"}) == 3
    assert vip_level_number({"vip_level": ""}) == 0
    assert vip_level_number({}) == 0


def test_phase_1005_allows_all_vip_gate_2695_requires_vip4():
    assert RAISE_PHASE_MIN_VIP_LEVEL == 4
    assert row_meets_raise_phase_min_vip({"vip_level": "VIP3"}, _cfg(cap=1_005_000)) is True
    assert row_meets_raise_phase_min_vip({"vip_level": "VIP4"}, _cfg(cap=1_005_000)) is True
    assert row_meets_raise_phase_min_vip({"vip_level": "VIP3"}, _cfg(cap=2_695_000)) is False
    assert row_meets_raise_phase_min_vip({"vip_level": "VIP4"}, _cfg(cap=2_695_000)) is True
    assert row_meets_raise_phase_min_vip({"vip_level": "VIP1"}, _cfg(cap=895_000)) is True


def test_request_ws_open_allows_below_vip4_in_phase_1005():
    cfg = _cfg(cap=1_005_000)
    row = {
        "id": "a1",
        "status": "Đang Chơi",
        "vip_level": "VIP2",
        "proxy": "1.2.3.4:8080",
    }
    with (
        patch("xoso66_jackpot_picker.jackpot_meets_min", return_value=True),
        patch("xoso66_ws_pool.get_account", return_value=row),
        patch("xoso66_ws_pool.is_ws_listener", return_value=False),
        patch("xoso66_ws_pool._reconcile_set_action", return_value=True),
        patch("xoso66_ws_pool.mark_pending_ws_slots") as mark,
    ):
        out = request_ws_open(["a1"], cfg=cfg, ensure_dang_choi=False, quiet=True)
    assert out == ["a1"]
    mark.assert_called_once_with(["a1"])


def test_request_ws_open_blocks_below_vip4_in_phase_2695():
    cfg = _cfg(cap=2_695_000)
    row = {
        "id": "a1",
        "status": "Đang Chơi",
        "vip_level": "VIP2",
        "proxy": "1.2.3.4:8080",
    }
    with (
        patch("xoso66_jackpot_picker.jackpot_meets_min", return_value=True),
        patch("xoso66_ws_pool.get_account", return_value=row),
        patch("xoso66_ws_pool.is_ws_listener", return_value=False),
        patch("xoso66_ws_pool._reconcile_set_action", return_value=True),
        patch("xoso66_ws_pool.mark_pending_ws_slots") as mark,
    ):
        out = request_ws_open(["a1"], cfg=cfg, ensure_dang_choi=False, quiet=True)
    assert out == []
    mark.assert_not_called()


def test_request_ws_open_allows_vip4_in_raise_phase():
    cfg = _cfg(cap=2_695_000)
    row = {
        "id": "a1",
        "status": "Đang Chơi",
        "vip_level": "VIP4",
        "proxy": "1.2.3.4:8080",
    }
    with (
        patch("xoso66_jackpot_picker.jackpot_meets_min", return_value=True),
        patch("xoso66_ws_pool.get_account", return_value=row),
        patch("xoso66_ws_pool.is_ws_listener", return_value=False),
        patch("xoso66_ws_pool._reconcile_set_action", return_value=True),
        patch("xoso66_ws_pool.mark_pending_ws_slots") as mark,
    ):
        out = request_ws_open(["a1"], cfg=cfg, ensure_dang_choi=False, quiet=True)
    assert out == ["a1"]
    mark.assert_called_once_with(["a1"])


def test_row_daily_bet_cap_vip_below_4_hard_milestone_after_raise():
    cfg = _cfg(cap=1_005_000)
    with patch(
        "xoso66_payment_history_db.deposit_today_vnd",
        return_value=300_000.0,
    ):
        assert (
            row_daily_bet_cap_vnd({"id": "a1", "vip_level": "VIP3"}, cfg) == 895_000
        )
        assert (
            row_daily_bet_cap_vnd({"id": "a2", "vip_level": "VIP4"}, cfg) == 1_005_000
        )


def test_first_milestone_guards_when_reset_value_equals_deposit_raise():
    """reset.value_vnd nhầm = 1005k → vẫn coi mốc điểm danh = 895k."""
    from xoso66_ws_pool import first_milestone_daily_bet_vnd

    cfg = _cfg(cap=1_005_000)
    cfg["daily_bet_cap_reset"] = {"value_vnd": 1_005_000}
    assert first_milestone_daily_bet_vnd(cfg) == 895_000
    assert (
        row_daily_bet_cap_vnd({"id": "a1", "vip_level": "VIP2"}, cfg) == 895_000
    )
