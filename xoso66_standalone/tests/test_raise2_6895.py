# -*- coding: utf-8 -*-

from unittest.mock import patch

from xoso66_time_util import today_vn_str
from xoso66_ws_pool import (
    _assign_strategy_phase_label,
    _daily_bet_cap_raise_6895k_vnd,
    _maybe_auto_raise_daily_bet_cap_on_exhausted,
    full_cap_raise_phase_ws_limit_vnd,
    play_min_deposit_required_vnd,
    row_finished_full_cap_raise_phase,
    row_meets_raise_phase_min_vip,
    row_needs_deposit_raise_play_topup,
)


def _cfg(*, cap: int, raise2: int = 6_895_000, force_a: int = 500_000) -> dict:
    return {
        "daily_bet_cap_reset": {"value_vnd": 895_000},
        "auto_bet": {
            "daily_bet_cap_vnd": cap,
            "bet_step_vnd": 10_000,
            "assign_strategy": 1,
            "daily_bet_cap_raise_enabled": True,
            "daily_bet_cap_raise_2695k": 2_695_000,
            "daily_bet_cap_raise_6895k": raise2,
            "daily_bet_cap_raise_1005k": 1_005_000,
            "tong_nap_hien_tai": force_a,
            "tong_nap_moc_1005k": 300_000,
            "tong_nap_moc_2695k": 500_000,
            "tong_nap_moc_6895k": 500_000,
            "min_jackpot_vnd": 4_000_000_000,
            "jackpot_side_step_vnd": 400_000_000,
            "side_total_low_vnd": 100_000,
        },
    }


def _bet_row(daily: float) -> dict:
    return {
        "id": "a",
        "daily_bet_day": today_vn_str(),
        "daily_bet_total": daily,
    }


def test_raise2_target_default_and_disable():
    assert _daily_bet_cap_raise_6895k_vnd(_cfg(cap=2_695_000)) == 6_895_000
    assert _daily_bet_cap_raise_6895k_vnd(_cfg(cap=2_695_000, raise2=0)) == 0


def test_full_cap_phase_ws_limit_and_finished_row():
    cfg = _cfg(cap=2_695_000)
    assert full_cap_raise_phase_ws_limit_vnd(cfg) == 2_685_000
    assert row_finished_full_cap_raise_phase(_bet_row(2_685_000), cfg)
    assert not row_finished_full_cap_raise_phase(_bet_row(2_684_999), cfg)


def test_phase_label_6895_and_vip_play_min():
    cfg = _cfg(cap=6_895_000)
    assert _assign_strategy_phase_label(cfg) == "phase 6895k"
    assert play_min_deposit_required_vnd(cfg) == 500_000
    assert row_meets_raise_phase_min_vip({"id": "a", "vip_level": "VIP4"}, cfg)
    assert not row_meets_raise_phase_min_vip({"id": "a", "vip_level": "VIP3"}, cfg)
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=200_000.0):
        assert (
            row_needs_deposit_raise_play_topup(
                {"id": "a1", "vip_level": "VIP4"}, cfg
            )
            is True
        )


def test_raise_2695_to_6895_forces_cohort_no_jackpot_rewrite():
    cfg = _cfg(cap=2_695_000, force_a=500_000)
    ab = cfg["auto_bet"]
    saved: list[tuple] = []

    def _save(path, value):
        saved.append((path, value))
        if path == ("auto_bet", "daily_bet_cap_vnd"):
            ab["daily_bet_cap_vnd"] = value
        elif path == ("auto_bet", "assign_strategy"):
            ab["assign_strategy"] = value
        return True

    with (
        patch("xoso66_ws_pool._ws_fill_blocked_all_daily_cap", return_value=True),
        patch(
            "xoso66_ws_pool._deposit_raise_qualified_room_exhausted",
            return_value=True,
        ),
        patch(
            "xoso66_ws_pool.force_du_ngay_finished_full_cap_raise_cohort",
            return_value=["x1", "x2"],
        ) as force,
        patch(
            "xoso66_ws_pool._apply_full_cap_raise_side_effects",
            return_value=["should-not-run"],
        ) as jackpot,
        patch("xoso66_config_util.save_user_config_value", side_effect=_save),
        patch("xoso66_ws_pool.is_deposit_raise_phase", return_value=False),
    ):
        ok = _maybe_auto_raise_daily_bet_cap_on_exhausted(cfg, task_n=0)

    assert ok is True
    force.assert_called_once()
    jackpot.assert_not_called()
    assert ab["daily_bet_cap_vnd"] == 6_895_000
    assert (("auto_bet", "daily_bet_cap_vnd"), 6_895_000) in saved
    assert not any(p[0][-1] == "tong_nap_hien_tai" for p in saved)


def test_raise2_disabled_does_not_raise_past_2695():
    cfg = _cfg(cap=2_695_000, raise2=0)
    ab = cfg["auto_bet"]

    with (
        patch("xoso66_ws_pool._ws_fill_blocked_all_daily_cap", return_value=True),
        patch(
            "xoso66_ws_pool._deposit_raise_qualified_room_exhausted",
            return_value=True,
        ),
        patch(
            "xoso66_ws_pool.force_du_ngay_finished_full_cap_raise_cohort"
        ) as force,
        patch("xoso66_config_util.save_user_config_value", return_value=True) as save,
        patch("xoso66_ws_pool.is_deposit_raise_phase", return_value=False),
    ):
        ok = _maybe_auto_raise_daily_bet_cap_on_exhausted(cfg, task_n=0)

    force.assert_not_called()
    assert ab["daily_bet_cap_vnd"] == 2_695_000
    assert ok is True
    assert all(
        call.args[0] != ("auto_bet", "daily_bet_cap_vnd")
        for call in save.call_args_list
    )


def test_raise_enabled_false_no_cap_raise():
    cfg = _cfg(cap=895_000)
    cfg["auto_bet"]["daily_bet_cap_raise_enabled"] = False
    ab = cfg["auto_bet"]

    with (
        patch("xoso66_ws_pool._ws_fill_blocked_all_daily_cap", return_value=True),
        patch(
            "xoso66_ws_pool._deposit_raise_qualified_room_exhausted",
            return_value=True,
        ),
        patch("xoso66_config_util.save_user_config_value", return_value=True) as save,
        patch("xoso66_ws_pool.is_deposit_raise_phase", return_value=False),
    ):
        _maybe_auto_raise_daily_bet_cap_on_exhausted(cfg, task_n=0)

    assert ab["daily_bet_cap_vnd"] == 895_000
    assert all(
        call.args[0] != ("auto_bet", "daily_bet_cap_vnd")
        for call in save.call_args_list
    )


def test_at_6895_no_further_cap_raise():
    cfg = _cfg(cap=6_895_000)
    ab = cfg["auto_bet"]

    with (
        patch("xoso66_ws_pool._ws_fill_blocked_all_daily_cap", return_value=True),
        patch(
            "xoso66_ws_pool._deposit_raise_qualified_room_exhausted",
            return_value=True,
        ),
        patch(
            "xoso66_ws_pool.force_du_ngay_finished_full_cap_raise_cohort"
        ) as force,
        patch("xoso66_config_util.save_user_config_value", return_value=True) as save,
        patch("xoso66_ws_pool.is_deposit_raise_phase", return_value=False),
    ):
        _maybe_auto_raise_daily_bet_cap_on_exhausted(cfg, task_n=0)

    force.assert_not_called()
    assert ab["daily_bet_cap_vnd"] == 6_895_000
    assert all(
        call.args[0] != ("auto_bet", "daily_bet_cap_vnd")
        for call in save.call_args_list
    )
