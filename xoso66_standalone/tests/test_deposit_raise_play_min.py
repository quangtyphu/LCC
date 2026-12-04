# -*- coding: utf-8 -*-

from unittest.mock import patch

from xoso66_ws_pool import (
    deposit_amount_for_ws_account,
    row_needs_deposit_raise_play_topup,
)


def _cfg(
    *,
    cap: int = 1_005_000,
    min_dep: int = 200_000,
    play_min: int = 300_000,
) -> dict:
    return {
        "daily_bet_cap_reset": {"value_vnd": 895_000},
        "auto_bet": {
            "daily_bet_cap_vnd": cap,
            "bet_step_vnd": 10_000,
            "daily_bet_cap_deposit_raise_enabled": True,
            "daily_bet_cap_deposit_raise_vnd": 1_005_000,
            "daily_bet_cap_deposit_raise_min_deposit_vnd": min_dep,
            "daily_bet_cap_deposit_raise_play_min_deposit_vnd": play_min,
        },
    }


def test_play_topup_needed_when_between_min_and_play_min():
    cfg = _cfg()
    row = {"id": "a1"}
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=200_000.0):
        assert row_needs_deposit_raise_play_topup(row, cfg) is True


def test_no_play_topup_when_already_at_play_min():
    cfg = _cfg()
    row = {"id": "a1"}
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=300_000.0):
        assert row_needs_deposit_raise_play_topup(row, cfg) is False


def test_min_deposit_zero_is_kept_and_zero_deposit_needs_topup():
    """0 phải giữ 0. Phase 1005: nạp 0đ vẫn < play_min → nạp bù."""
    from xoso66_ws_pool import _daily_bet_cap_deposit_raise_min_deposit_vnd

    cfg = _cfg(min_dep=0, play_min=300_000)
    assert _daily_bet_cap_deposit_raise_min_deposit_vnd(cfg) == 0
    row = {"id": "a1"}
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=0.0):
        assert row_needs_deposit_raise_play_topup(row, cfg) is True


def test_no_play_topup_when_below_qualify_min():
    cfg = _cfg()
    row = {"id": "a1"}
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=150_000.0):
        assert row_needs_deposit_raise_play_topup(row, cfg) is False


def test_deposit_amount_tops_up_shortfall_to_play_min():
    cfg = _cfg()
    with (
        patch(
            "xoso66_auto_deposit.default_amount",
            return_value=100_000,
        ),
        patch(
            "xoso66_payment_history_db.deposit_today_vnd",
            return_value=200_000.0,
        ),
    ):
        assert deposit_amount_for_ws_account("a1", cfg) == 100_000


def test_deposit_amount_default_when_not_qualified():
    cfg = _cfg()
    with (
        patch(
            "xoso66_auto_deposit.default_amount",
            return_value=100_000,
        ),
        patch(
            "xoso66_payment_history_db.deposit_today_vnd",
            return_value=100_000.0,
        ),
    ):
        assert deposit_amount_for_ws_account("a1", cfg) == 100_000


def test_deposit_today_vnd_prefers_local_auto_orders_over_stale_history():
    """Sau nạp play_min xong, payment_orders còn 100k nhưng local đã 300k → không nạp lại."""
    from xoso66_payment_history_db import deposit_today_vnd

    with (
        patch(
            "xoso66_payment_history_db.deposit_today_by_account",
            return_value={"a1": 100_000.0},
        ),
        patch(
            "xoso66_deposit_orders_db.local_auto_deposit_today_vnd",
            return_value=300_000.0,
        ),
    ):
        assert deposit_today_vnd("a1") == 300_000.0


def test_play_topup_false_when_local_orders_already_cover_play_min():
    cfg = _cfg(cap=2_695_000)
    row = {"id": "a1"}
    with (
        patch(
            "xoso66_payment_history_db.deposit_today_by_account",
            return_value={"a1": 100_000.0},
        ),
        patch(
            "xoso66_deposit_orders_db.local_auto_deposit_today_vnd",
            return_value=300_000.0,
        ),
        patch(
            "xoso66_ws_pool.daily_bet_today_vnd",
            return_value=400_000.0,
        ),
    ):
        assert row_needs_deposit_raise_play_topup(row, cfg) is False


def test_filter_skips_dang_choi_funded_even_if_stale_play_topup():
    from xoso66_ws_pool import _filter_ids_for_ws_deposit_schedule

    cfg = _cfg(cap=2_695_000)
    cfg["game_worker"] = {"min_balance_vnd": 10_000}
    with (
        patch(
            "xoso66_ws_pool.account_deposit_in_flight",
            return_value=False,
        ),
        patch(
            "xoso66_ws_pool.get_account",
            return_value={"id": "a1", "status": "Đang Chơi", "balance": 500_000},
        ),
        patch(
            "xoso66_ws_pool.account_needs_deposit_raise_play_topup",
            return_value=True,
        ),
        patch(
            "xoso66_ws_pool.min_balance_for_ws",
            return_value=10_000,
        ),
        patch(
            "xoso66_bet_assign.consolidate_skips_underfunded_ws",
            return_value=False,
        ),
        patch("xoso66_bet_assign._auto_bet_cfg", return_value={}),
    ):
        assert _filter_ids_for_ws_deposit_schedule(cfg, ["a1"]) == []
