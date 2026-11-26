# -*- coding: utf-8 -*-
"""Đủ ngày ép được khi ∈ C; Hết Tiền vẫn HOLD khi chờ KQ."""

from unittest.mock import patch

from xoso66_accounts_db import STATUS_DANG_CHOI, STATUS_DU_NGAY, STATUS_HET_TIEN
from xoso66_ws_pool import apply_account_status_intent, mark_daily_cap_status


def test_du_ngay_allowed_while_pending_kq():
    with (
        patch("xoso66_ws_pool.list_C_pending_kq_ids", return_value={"a1"}),
        patch(
            "xoso66_ws_pool.set_account_status", return_value=True
        ) as set_st,
    ):
        assert (
            apply_account_status_intent(
                "a1", STATUS_DU_NGAY, reason="đủ cap cược ngày"
            )
            is True
        )
        set_st.assert_called_once_with(
            "a1", STATUS_DU_NGAY, reason="đủ cap cược ngày", quiet=False
        )


def test_het_tien_blocked_while_pending_kq():
    with (
        patch("xoso66_ws_pool.list_C_pending_kq_ids", return_value={"a1"}),
        patch(
            "xoso66_ws_pool.set_account_status", return_value=True
        ) as set_st,
    ):
        assert (
            apply_account_status_intent(
                "a1", STATUS_HET_TIEN, reason="DB < min"
            )
            is False
        )
        set_st.assert_not_called()


def test_het_tien_allowed_when_not_pending_kq():
    with (
        patch("xoso66_ws_pool.list_C_pending_kq_ids", return_value=set()),
        patch(
            "xoso66_ws_pool.set_account_status", return_value=True
        ) as set_st,
    ):
        assert (
            apply_account_status_intent(
                "a1", STATUS_HET_TIEN, reason="DB < min"
            )
            is True
        )
        set_st.assert_called_once()


def test_mark_daily_cap_status_sets_du_ngay_while_c_skips_close():
    cfg: dict = {"auto_bet": {}}
    with (
        patch("xoso66_ws_pool.list_C_pending_kq_ids", return_value={"a1"}),
        patch(
            "xoso66_ws_pool.set_account_status", return_value=True
        ) as set_st,
        patch("xoso66_ws_pool.request_ws_close", return_value=[]) as close,
    ):
        done = mark_daily_cap_status(["a1"], cfg)
        assert done == ["a1"]
        set_st.assert_called_once_with(
            "a1", STATUS_DU_NGAY, reason="đủ cap cược ngày", quiet=False
        )
        close.assert_called_once()


def test_dang_choi_allowed_while_pending_kq():
    with (
        patch("xoso66_ws_pool.list_C_pending_kq_ids", return_value={"a1"}),
        patch(
            "xoso66_ws_pool.set_account_status", return_value=True
        ) as set_st,
    ):
        assert (
            apply_account_status_intent("a1", STATUS_DANG_CHOI, reason="mở WS")
            is True
        )
        set_st.assert_called_once()
