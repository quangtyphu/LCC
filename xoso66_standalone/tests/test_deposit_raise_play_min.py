# -*- coding: utf-8 -*-

from unittest.mock import patch

from xoso66_ws_pool import (
    deposit_amount_for_ws_account,
    tong_nap_hien_tai_target_for_cap,
    play_min_deposit_required_vnd,
    row_needs_deposit_raise_play_topup,
    sync_tong_nap_hien_tai_after_cap_change,
)


def _cfg(
    *,
    cap: int = 1_005_000,
    force_a: int | None = None,
    moc_1005: int = 300_000,
    moc_2695: int = 500_000,
    moc_6895: int = 500_000,
) -> dict:
    """force_a=None → giả lập đã sync theo cap."""
    if force_a is None:
        if cap <= 895_000:
            force_a = 0
        elif cap <= 1_005_000:
            force_a = moc_1005
        elif cap <= 2_695_000:
            force_a = moc_2695
        else:
            force_a = moc_6895
    return {
        "daily_bet_cap_reset": {"value_vnd": 895_000},
        "auto_bet": {
            "daily_bet_cap_vnd": cap,
            "bet_step_vnd": 10_000,
            "daily_bet_cap_raise_1005k": 1_005_000,
            "daily_bet_cap_raise_2695k": 2_695_000,
            "daily_bet_cap_raise_6895k": 6_895_000,
            "tong_nap_hien_tai": force_a,
            "tong_nap_moc_1005k": moc_1005,
            "tong_nap_moc_2695k": moc_2695,
            "tong_nap_moc_6895k": moc_6895,
        },
    }


def _vip4_row(aid: str = "a1") -> dict:
    return {"id": aid, "vip_level": "VIP4"}


def _vip3_row(aid: str = "a1") -> dict:
    return {"id": aid, "vip_level": "VIP3"}


def test_play_force_target_for_cap_three_bands():
    cfg = _cfg(
        cap=1_005_000, moc_1005=300_000, moc_2695=500_000, moc_6895=700_000
    )
    assert tong_nap_hien_tai_target_for_cap(cfg, 800_000) is None
    assert tong_nap_hien_tai_target_for_cap(cfg, 895_000) is None
    assert tong_nap_hien_tai_target_for_cap(cfg, 896_000) == 300_000
    assert tong_nap_hien_tai_target_for_cap(cfg, 1_005_000) == 300_000
    assert tong_nap_hien_tai_target_for_cap(cfg, 1_005_001) == 500_000
    assert tong_nap_hien_tai_target_for_cap(cfg, 2_695_000) == 500_000
    assert tong_nap_hien_tai_target_for_cap(cfg, 2_695_001) == 700_000
    assert tong_nap_hien_tai_target_for_cap(cfg, 6_895_000) == 700_000


def test_runtime_reads_only_sticky_not_cap():
    """Đổi play_force tay (500k) khi cap vẫn 1005k → ép theo sticky."""
    cfg = _cfg(cap=1_005_000, force_a=500_000, moc_1005=300_000)
    assert play_min_deposit_required_vnd(cfg) == 500_000
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=300_000.0):
        assert row_needs_deposit_raise_play_topup(_vip4_row(), cfg) is True


def test_sync_after_cap_change_writes_from_tong_nap_moc():
    cfg = _cfg(
        cap=895_000,
        force_a=400_000,
        moc_1005=300_000,
        moc_2695=500_000,
        moc_6895=700_000,
    )
    ab = cfg["auto_bet"]
    with patch("xoso66_config_util.save_user_config_value", return_value=True) as save0:
        assert sync_tong_nap_hien_tai_after_cap_change(ab, cfg, 895_000) is None
    save0.assert_not_called()
    assert ab["tong_nap_hien_tai"] == 400_000

    with patch(
        "xoso66_config_util.save_user_config_value", return_value=True
    ) as save:
        note = sync_tong_nap_hien_tai_after_cap_change(ab, cfg, 1_005_000)
    assert note == "tong_nap_hien_tai 400,000 → 300,000"
    assert ab["tong_nap_hien_tai"] == 300_000
    save.assert_called_with(("auto_bet", "tong_nap_hien_tai"), 300_000)

    with patch(
        "xoso66_config_util.save_user_config_value", return_value=True
    ) as save2:
        note2 = sync_tong_nap_hien_tai_after_cap_change(ab, cfg, 2_695_000)
    assert note2 == "tong_nap_hien_tai 300,000 → 500,000"
    assert ab["tong_nap_hien_tai"] == 500_000
    save2.assert_called_with(("auto_bet", "tong_nap_hien_tai"), 500_000)

    with patch(
        "xoso66_config_util.save_user_config_value", return_value=True
    ) as save3:
        note3 = sync_tong_nap_hien_tai_after_cap_change(ab, cfg, 6_895_000)
    assert note3 == "tong_nap_hien_tai 500,000 → 700,000"
    assert ab["tong_nap_hien_tai"] == 700_000
    save3.assert_called_with(("auto_bet", "tong_nap_hien_tai"), 700_000)


def test_cap_895k_ignores_a_no_force():
    """≤895k: dù A=500k vẫn không ép — hết tiền nạp thường, có tiền chơi."""
    cfg = _cfg(cap=895_000, force_a=500_000)
    assert play_min_deposit_required_vnd(cfg) == 0
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=0.0):
        assert row_needs_deposit_raise_play_topup(_vip4_row(), cfg) is False
    with (
        patch("xoso66_auto_deposit.default_amount", return_value=100_000),
        patch("xoso66_payment_history_db.deposit_today_vnd", return_value=0.0),
        patch(
            "xoso66_ws_pool.get_account",
            return_value={"id": "a1", "vip_level": "VIP4"},
        ),
    ):
        assert deposit_amount_for_ws_account("a1", cfg) == 100_000


def test_play_topup_needed_when_vip4_below_a_at_1005():
    cfg = _cfg(cap=1_005_000)  # A=300k
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=200_000.0):
        assert row_needs_deposit_raise_play_topup(_vip4_row(), cfg) is True


def test_no_play_topup_when_already_at_a():
    cfg = _cfg(cap=1_005_000)
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=300_000.0):
        assert row_needs_deposit_raise_play_topup(_vip4_row(), cfg) is False


def test_cap_2695_vip4_below_a_500k_needs_topup():
    cfg = _cfg(cap=2_695_000)  # A=500k
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=300_000.0):
        assert row_needs_deposit_raise_play_topup(_vip4_row(), cfg) is True
    with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=500_000.0):
        assert row_needs_deposit_raise_play_topup(_vip4_row(), cfg) is False


def test_vip3_never_needs_play_topup():
    for cap in (895_000, 1_005_000, 2_695_000):
        cfg = _cfg(cap=cap)
        with patch("xoso66_ws_pool.row_deposit_today_vnd", return_value=0.0):
            assert row_needs_deposit_raise_play_topup(_vip3_row(), cfg) is False


def test_deposit_amount_tops_up_shortfall_to_a():
    cfg = _cfg(cap=1_005_000)  # A=300k
    with (
        patch("xoso66_auto_deposit.default_amount", return_value=100_000),
        patch(
            "xoso66_payment_history_db.deposit_today_vnd",
            return_value=100_000.0,
        ),
        patch(
            "xoso66_ws_pool.get_account",
            return_value={"id": "a1", "vip_level": "VIP4"},
        ),
    ):
        assert deposit_amount_for_ws_account("a1", cfg) == 200_000


def test_deposit_amount_vip4_300k_tops_up_to_500k_when_a_is_500k():
    cfg = _cfg(cap=2_695_000)
    with (
        patch("xoso66_auto_deposit.default_amount", return_value=100_000),
        patch(
            "xoso66_payment_history_db.deposit_today_vnd",
            return_value=300_000.0,
        ),
        patch(
            "xoso66_ws_pool.get_account",
            return_value={"id": "a1", "vip_level": "VIP4"},
        ),
    ):
        assert deposit_amount_for_ws_account("a1", cfg) == 200_000


def test_deposit_amount_vip3_stays_default_amount():
    cfg = _cfg(cap=1_005_000)
    with (
        patch("xoso66_auto_deposit.default_amount", return_value=100_000),
        patch(
            "xoso66_payment_history_db.deposit_today_vnd",
            return_value=0.0,
        ),
        patch(
            "xoso66_ws_pool.get_account",
            return_value={"id": "a1", "vip_level": "VIP3"},
        ),
    ):
        assert deposit_amount_for_ws_account("a1", cfg) == 100_000


def test_filter_keeps_dang_choi_when_still_needs_play_topup():
    from xoso66_ws_pool import _filter_ids_for_ws_deposit_schedule

    cfg = _cfg(cap=2_695_000)
    cfg["game_worker"] = {"min_balance_vnd": 10_000}
    with (
        patch("xoso66_ws_pool.account_deposit_in_flight", return_value=False),
        patch(
            "xoso66_ws_pool.get_account",
            return_value={"id": "a1", "status": "Đang Chơi", "balance": 500_000},
        ),
        patch(
            "xoso66_ws_pool.account_needs_deposit_raise_play_topup",
            return_value=True,
        ),
        patch("xoso66_ws_pool.min_balance_for_ws", return_value=10_000),
        patch(
            "xoso66_bet_assign.consolidate_skips_underfunded_ws",
            return_value=False,
        ),
        patch("xoso66_bet_assign._auto_bet_cfg", return_value={}),
    ):
        assert _filter_ids_for_ws_deposit_schedule(cfg, ["a1"]) == ["a1"]
