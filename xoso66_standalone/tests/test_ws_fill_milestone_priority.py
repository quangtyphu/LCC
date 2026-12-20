# -*- coding: utf-8 -*-

from unittest.mock import patch

from xoso66_time_util import today_vn_str
from xoso66_ws_pool import (
    _row_fill_candidate,
    deposit_amount_for_ws_account,
    row_needs_deposit_raise_play_topup,
    sort_rows_ws_fill_priority,
)


def _cfg(*, cap_vnd: int, ws_fill_priority: int = 2) -> dict:
    if cap_vnd <= 895_000:
        force_a = 0
    elif cap_vnd <= 1_005_000:
        force_a = 300_000
    else:
        force_a = 500_000
    return {
        "daily_bet_cap_reset": {"value_vnd": 895_000},
        "auto_bet": {
            "daily_bet_cap_vnd": cap_vnd,
            "bet_step_vnd": 10_000,
            "daily_bet_cap_raise_1005k": 1_005_000,
            "daily_bet_cap_raise_2695k": 2_695_000,
            "daily_bet_cap_raise_6895k": 6_895_000,
            "tong_nap_hien_tai": force_a,
            "tong_nap_moc_1005k": 300_000,
            "tong_nap_moc_2695k": 500_000,
            "tong_nap_moc_6895k": 500_000,
        },
        "game_worker": {"ws_fill_priority": ws_fill_priority},
    }


def _row(aid: str, daily: float, balance: float = 0, *, vip_level: str = "VIP4") -> dict:
    return {
        "id": aid,
        "username": aid,
        "daily_bet_day": today_vn_str(),
        "daily_bet_total": daily,
        "balance": balance,
        "status": "Hết Tiền",
        "proxy": "1.2.3.4:8080",
        "vip_level": vip_level,
    }


def test_ws_fill_phase_2695_tier1_bet_above_1005_first():
    cfg = _cfg(cap_vnd=2_695_000)
    rows = [_row("low_dep", 400_000), _row("climber", 2_000_000)]

    def _dep(r):
        return {"climber": 300_000.0, "low_dep": 100_000.0}[str(r.get("id"))]

    with patch("xoso66_ws_pool.row_deposit_today_vnd", side_effect=_dep):
        ordered = sort_rows_ws_fill_priority(rows, cfg)
    assert [r["id"] for r in ordered] == ["climber", "low_dep"]


def test_ws_fill_phase_above_1005_rest_sorted_by_daily_then_dep():
    """Chưa >1005: cược↓ rồi nạp↓."""
    cfg = _cfg(cap_vnd=2_695_000)
    rows = [_row("zero", 940_000), _row("hundred", 400_000)]

    def _dep(r):
        return {"zero": 0.0, "hundred": 100_000.0}[str(r.get("id"))]

    with patch("xoso66_ws_pool.row_deposit_today_vnd", side_effect=_dep):
        ordered = sort_rows_ws_fill_priority(rows, cfg)
    assert [r["id"] for r in ordered] == ["zero", "hundred"]


def test_ws_fill_phase_above_1005_climber_before_rest():
    cfg = _cfg(cap_vnd=2_695_000)
    rows = [
        _row("parked", 1_000_000),
        _row("zero", 940_000),
        _row("climber", 2_000_000),
    ]

    def _dep(r):
        return {
            "parked": 300_000.0,
            "zero": 0.0,
            "climber": 300_000.0,
        }[str(r.get("id"))]

    with patch("xoso66_ws_pool.row_deposit_today_vnd", side_effect=_dep):
        ordered = sort_rows_ws_fill_priority(rows, cfg)
    assert [r["id"] for r in ordered] == ["climber", "parked", "zero"]


def test_ws_fill_priority2_at_895k_cap_unchanged_high_daily_first():
    cfg = _cfg(cap_vnd=895_000, ws_fill_priority=2)
    rows = [_row("high", 2_000_000), _row("low", 400_000)]
    ordered = sort_rows_ws_fill_priority(rows, cfg)
    assert [r["id"] for r in ordered] == ["high", "low"]


def test_phase_2695_past_1005_still_fill_candidate_when_room_left():
    cfg = _cfg(cap_vnd=2_695_000)
    row = _row("climber", 2_000_000, balance=0)

    with (
        patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=300_000.0),
        patch("xoso66_proxy.is_proxy_dead", return_value=False),
        patch("xoso66_jackpot_picker.jackpot_meets_min", return_value=True),
        patch("xoso66_ws_pool.account_ws_deposit_busy", return_value=False),
        patch(
            "xoso66_bet_assign.consolidate_skips_underfunded_ws",
            return_value=False,
        ),
        patch("xoso66_bet_assign._auto_bet_cfg", return_value={}),
    ):
        cand = _row_fill_candidate(row, cfg, exclude=set())

    assert cand == ("climber", "deposit")


def test_phase_2695_exhausted_2695_not_fill_candidate():
    cfg = _cfg(cap_vnd=2_695_000)
    row = _row("done", 2_690_000, balance=0)

    with (
        patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=300_000.0),
        patch("xoso66_proxy.is_proxy_dead", return_value=False),
        patch("xoso66_jackpot_picker.jackpot_meets_min", return_value=True),
    ):
        cand = _row_fill_candidate(row, cfg, exclude=set())

    assert cand is None


def test_phase_1005_allows_below_vip4_fill_candidate_cap_895():
    """VIP3 phase 1005: mở được; đủ số dư → connect (không ép play_min)."""
    cfg = _cfg(cap_vnd=1_005_000)
    row = _row("lowvip", 100_000, balance=100_000, vip_level="VIP3")

    with (
        patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=0.0),
        patch("xoso66_proxy.is_proxy_dead", return_value=False),
        patch("xoso66_jackpot_picker.jackpot_meets_min", return_value=True),
        patch("xoso66_ws_pool.account_ws_deposit_busy", return_value=False),
    ):
        assert _row_fill_candidate(row, cfg, exclude=set()) == ("lowvip", "connect")


def test_phase_1005_sort_deposit_desc_then_bet_asc_balance_desc():
    """Nạp↓; cùng nạp → cược↑; cùng nạp+cược → số dư↓."""
    cfg = _cfg(cap_vnd=1_005_000)
    rows = [
        _row("same_dep_high_bet", 200_000, balance=5_000),
        _row("same_dep_low_bet_high_bal", 50_000, balance=80_000),
        _row("same_dep_low_bet_low_bal", 50_000, balance=10_000),
        _row("higher_dep", 10_000, balance=1_000),
    ]

    def _dep(r):
        return {
            "same_dep_high_bet": 100_000.0,
            "same_dep_low_bet_high_bal": 100_000.0,
            "same_dep_low_bet_low_bal": 100_000.0,
            "higher_dep": 200_000.0,
        }[str(r.get("id"))]

    with patch("xoso66_ws_pool.row_deposit_today_vnd", side_effect=_dep):
        ordered = sort_rows_ws_fill_priority(rows, cfg)
    assert [r["id"] for r in ordered] == [
        "higher_dep",
        "same_dep_low_bet_high_bal",
        "same_dep_low_bet_low_bal",
        "same_dep_high_bet",
    ]


def test_phase_2695_skips_below_vip4_fill_candidate():
    cfg = _cfg(cap_vnd=2_695_000)
    row = _row("lowvip", 2_000_000, balance=100_000, vip_level="VIP2")

    with (
        patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=300_000.0),
        patch("xoso66_proxy.is_proxy_dead", return_value=False),
        patch("xoso66_jackpot_picker.jackpot_meets_min", return_value=True),
        patch("xoso66_ws_pool.account_ws_deposit_busy", return_value=False),
    ):
        assert _row_fill_candidate(row, cfg, exclude=set()) is None


def test_phase_895_allows_below_vip4_fill_candidate():
    cfg = _cfg(cap_vnd=895_000)
    row = _row("lowvip", 100_000, balance=100_000, vip_level="VIP1")

    with (
        patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=0.0),
        patch("xoso66_proxy.is_proxy_dead", return_value=False),
        patch("xoso66_jackpot_picker.jackpot_meets_min", return_value=True),
        patch("xoso66_ws_pool.account_ws_deposit_busy", return_value=False),
    ):
        assert _row_fill_candidate(row, cfg, exclude=set()) == ("lowvip", "connect")


def test_phase_2695_play_min_500k_for_all_vip4_below():
    """Cap >1005k: VIP≥4 thiếu 500k đều bị ép (không còn lọc theo cược/min_deposit)."""
    cfg = _cfg(cap_vnd=2_695_000)
    climber = _row("climber", 1_200_000)
    low_dep = _row("low", 940_000)
    parked = _row("parked", 1_000_000)
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=0.0):
        assert row_needs_deposit_raise_play_topup(climber, cfg) is True
        assert row_needs_deposit_raise_play_topup(low_dep, cfg) is True
        assert row_needs_deposit_raise_play_topup(parked, cfg) is True
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=300_000.0):
        assert row_needs_deposit_raise_play_topup(parked, cfg) is True
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=500_000.0):
        assert row_needs_deposit_raise_play_topup(parked, cfg) is False


def test_phase_2695_deposit_amount_tops_up_to_500k():
    cfg = _cfg(cap_vnd=2_695_000)
    vip4 = {"vip_level": "VIP4"}
    with (
        patch("xoso66_auto_deposit.default_amount", return_value=100_000),
        patch(
            "xoso66_payment_history_db.deposit_today_vnd",
            return_value=0.0,
        ),
        patch("xoso66_ws_pool.get_account", return_value=vip4),
    ):
        assert deposit_amount_for_ws_account("climber", cfg) == 500_000

    with (
        patch("xoso66_auto_deposit.default_amount", return_value=100_000),
        patch(
            "xoso66_payment_history_db.deposit_today_vnd",
            return_value=100_000.0,
        ),
        patch("xoso66_ws_pool.get_account", return_value=vip4),
    ):
        assert deposit_amount_for_ws_account("hundred", cfg) == 400_000

    with (
        patch("xoso66_auto_deposit.default_amount", return_value=100_000),
        patch(
            "xoso66_payment_history_db.deposit_today_vnd",
            return_value=300_000.0,
        ),
        patch("xoso66_ws_pool.get_account", return_value=vip4),
    ):
        assert deposit_amount_for_ws_account("parked", cfg) == 200_000


def test_phase_2695_deposit_amount_100k_when_already_500k():
    cfg = _cfg(cap_vnd=2_695_000)
    with (
        patch("xoso66_auto_deposit.default_amount", return_value=100_000),
        patch(
            "xoso66_payment_history_db.deposit_today_vnd",
            return_value=500_000.0,
        ),
        patch(
            "xoso66_ws_pool.get_account",
            return_value={"vip_level": "VIP4"},
        ),
    ):
        assert deposit_amount_for_ws_account("climber", cfg) == 100_000


def test_cap_895_no_play_force_even_vip4_zero_deposit():
    cfg = _cfg(cap_vnd=895_000)
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=0.0):
        assert row_needs_deposit_raise_play_topup(_row("a", 0), cfg) is False
