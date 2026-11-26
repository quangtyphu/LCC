# -*- coding: utf-8 -*-
"""Khớp deposit_orders không serial với lệnh site Hoàn tất."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from xoso66_deposit_tracking import match_deposit_order_to_site_item


def _item(
    serial: str,
    *,
    amount: int = 100_000,
    status: int = 1,
    create_time: str = "02/11/2026 12:07:20",
) -> dict:
    return {
        "serial_no": serial,
        "type": 1,
        "status": status,
        "status_formatted": "Hoàn tất" if status == 1 else "Chờ xử lý",
        "amount": amount,
        "true_amount": amount,
        "create_time": create_time,
    }


class TestMatchDepositOrderToSiteItem(unittest.TestCase):
    def test_match_by_serial(self) -> None:
        row = {
            "id": 1,
            "account_id": "acc1",
            "amount": 100_000,
            "serial_no": "S1",
            "order_placed_at_ms": 1_793_596_039_583,
        }
        items = [_item("S1"), _item("S2")]
        with patch(
            "xoso66_deposit_tracking._serials_on_deposit_orders", return_value={}
        ):
            got = match_deposit_order_to_site_item(row, items, used_serials=set())
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got["serial_no"], "S1")

    def test_match_empty_serial_by_amount_time(self) -> None:
        # order_placed ~ 12:07:19 VN → ms 1793596039583
        row = {
            "id": 28680,
            "account_id": "acc17958",
            "amount": 100_000,
            "serial_no": "",
            "order_placed_at_ms": 1_793_596_039_583,
        }
        items = [
            _item("OLD", create_time="01/11/2026 12:00:00"),
            _item(
                "1793596040483001128680",
                create_time="02/11/2026 12:07:20",
            ),
            _item("OTHER", amount=200_000, create_time="02/11/2026 12:07:21"),
        ]
        with patch(
            "xoso66_deposit_tracking._serials_on_deposit_orders", return_value={}
        ):
            got = match_deposit_order_to_site_item(row, items, used_serials=set())
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got["serial_no"], "1793596040483001128680")

    def test_skip_used_serial(self) -> None:
        row = {
            "id": 2,
            "account_id": "acc1",
            "amount": 100_000,
            "serial_no": "",
            "order_placed_at_ms": 1_793_596_039_583,
        }
        items = [
            _item("S_USED", create_time="02/11/2026 12:07:20"),
        ]
        with patch(
            "xoso66_deposit_tracking._serials_on_deposit_orders", return_value={}
        ):
            got = match_deposit_order_to_site_item(
                row, items, used_serials={"S_USED"}
            )
        self.assertIsNone(got)


if __name__ == "__main__":
    unittest.main()
