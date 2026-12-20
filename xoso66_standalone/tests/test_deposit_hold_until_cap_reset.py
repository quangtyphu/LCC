# -*- coding: utf-8 -*-

from unittest.mock import patch

from xoso66_auto_deposit import can_create_deposit_order, deposit_order_block_reason
from xoso66_daily_bet_cap_reset import auto_deposit_waiting_daily_cap_reset
from xoso66_ws_pool import _filter_ids_for_ws_deposit_schedule


def test_hold_when_reset_enabled_and_not_ran_today():
    with (
        patch("xoso66_daily_bet_cap_reset.daily_bet_cap_reset_enabled", return_value=True),
        patch("xoso66_daily_bet_cap_reset.reset_ran_today_vn", return_value=False),
    ):
        assert auto_deposit_waiting_daily_cap_reset() is True


def test_no_hold_after_reset_ran_today():
    with (
        patch("xoso66_daily_bet_cap_reset.daily_bet_cap_reset_enabled", return_value=True),
        patch("xoso66_daily_bet_cap_reset.reset_ran_today_vn", return_value=True),
    ):
        assert auto_deposit_waiting_daily_cap_reset() is False


def test_no_hold_when_reset_disabled():
    with (
        patch("xoso66_daily_bet_cap_reset.daily_bet_cap_reset_enabled", return_value=False),
        patch("xoso66_daily_bet_cap_reset.reset_ran_today_vn", return_value=False),
    ):
        assert auto_deposit_waiting_daily_cap_reset() is False


def test_can_create_blocked_while_waiting_reset():
    with (
        patch(
            "xoso66_daily_bet_cap_reset.auto_deposit_waiting_daily_cap_reset",
            return_value=True,
        ),
        patch("xoso66_bet_assign.consolidate_blocks_deposit", return_value=False),
    ):
        assert can_create_deposit_order("a1") is False
        assert (
            deposit_order_block_reason("a1")
            == "chờ daily_bet_cap_reset đổi cap ngày mới"
        )


def test_ws_filter_skips_all_while_waiting_reset():
    with patch(
        "xoso66_daily_bet_cap_reset.auto_deposit_waiting_daily_cap_reset",
        return_value=True,
    ):
        assert _filter_ids_for_ws_deposit_schedule({}, ["a1", "a2"]) == []
