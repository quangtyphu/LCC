# -*- coding: utf-8 -*-
from __future__ import annotations

import unittest
from unittest.mock import patch

from xoso66_cf import (
    cf_rate_limit_message,
    cf_rate_limit_remaining,
    is_cf_rate_limited,
    is_cloudflare_rate_limited,
    mark_cf_rate_limited,
    proxy_cooldown_key,
)


class TestCloudflareRateLimitDetection(unittest.TestCase):
    def test_detects_error_1015_html(self):
        html = "<title>Error 1015</title><p>You are being rate limited.</p>"
        self.assertTrue(is_cloudflare_rate_limited(html))

    def test_detects_429_status(self):
        self.assertTrue(is_cloudflare_rate_limited("", 429))

    def test_normal_json_not_rate_limited(self):
        self.assertFalse(is_cloudflare_rate_limited('{"code":1,"msg":"ok"}', 200))


class TestCfRateLimitCooldown(unittest.TestCase):
    def test_mark_and_check_by_proxy(self):
        px = "1.2.3.4:8080:user:pass"
        key = proxy_cooldown_key(px)
        self.assertTrue(key)

        self.assertFalse(is_cf_rate_limited(px))
        mark_cf_rate_limited(px, cooldown_sec=120)
        self.assertTrue(is_cf_rate_limited(px))
        self.assertGreater(cf_rate_limit_remaining(px), 0)
        self.assertIn("1015", cf_rate_limit_message(px))


class TestLoginBlocked(unittest.TestCase):
    def test_mark_and_remaining(self):
        from xoso66_session import (
            _clear_login_blocked,
            _login_blocked_remaining,
            _mark_login_blocked,
        )

        _clear_login_blocked("acc_test_block")
        rem = _mark_login_blocked("acc_test_block", sec=120)
        self.assertGreater(rem, 100)
        self.assertGreater(_login_blocked_remaining("acc_test_block"), 100)
        _clear_login_blocked("acc_test_block")
        self.assertEqual(_login_blocked_remaining("acc_test_block"), 0.0)

    def test_spam_msg_not_fatal_loi(self):
        from xoso66_account_errors import is_fatal_system_error_msg

        self.assertFalse(
            is_fatal_system_error_msg(
                "Thao tác trên hệ thống của bạn lặp lại quá thường xuyên"
            )
        )

    def test_http_475_is_fatal_marker_and_cf_block(self):
        from xoso66_account_errors import is_fatal_system_error_msg, is_http_cf_block_msg

        self.assertTrue(is_fatal_system_error_msg("HTTP 475"))
        self.assertTrue(is_http_cf_block_msg("HTTP 475"))
        self.assertFalse(
            is_http_cf_block_msg(
                "Login HTTP 475 (Cloudflare chặn POST /user/login) — đã đánh Lỗi"
            )
        )

    @patch("xoso66_accounts_db.set_account_status")
    @patch("xoso66_accounts_db.get_account")
    def test_http_475_marks_loi(self, mock_get, mock_set):
        from xoso66_accounts_db import STATUS_LOI
        from xoso66_session import _clear_login_blocked, _mark_account_loi_http_475

        mock_get.return_value = {"id": "acc475", "username": "u475", "status": "Đang Chơi"}
        _clear_login_blocked("acc475")
        _mark_account_loi_http_475({"id": "acc475", "username": "u475"}, "acc475", status=475)
        mock_set.assert_called()
        args = mock_set.call_args[0]
        self.assertEqual(args[0], "acc475")
        self.assertEqual(args[1], STATUS_LOI)

    @patch("xoso66_account_errors.try_recover_http_475_chrome_ui", return_value=True)
    @patch("xoso66_accounts_db.set_account_status")
    @patch("xoso66_accounts_db.get_account")
    def test_maybe_mark_475_recovers_no_loi(self, mock_get, mock_set, _mock_recover):
        from xoso66_account_errors import maybe_mark_account_loi

        mock_get.return_value = {
            "id": "acc475b",
            "username": "u475b",
            "status": "Đủ ngày",
        }
        self.assertFalse(
            maybe_mark_account_loi("acc475b", "HTTP 475", source="mission/reward")
        )
        mock_set.assert_not_called()

    @patch("xoso66_account_errors.try_recover_http_475_chrome_ui", return_value=False)
    @patch("xoso66_accounts_db.set_account_status")
    @patch("xoso66_accounts_db.get_account")
    def test_maybe_mark_475_fail_marks_loi(self, mock_get, mock_set, _mock_recover):
        from xoso66_accounts_db import STATUS_LOI
        from xoso66_account_errors import maybe_mark_account_loi

        mock_get.return_value = {
            "id": "acc475c",
            "username": "u475c",
            "status": "Đủ ngày",
        }
        self.assertTrue(
            maybe_mark_account_loi("acc475c", "HTTP 475", source="mission/reward")
        )
        mock_set.assert_called()
        self.assertEqual(mock_set.call_args[0][1], STATUS_LOI)


class TestLoginCfBlocked(unittest.TestCase):
    def test_detects_475_and_403(self):
        from xoso66_session import is_login_cf_blocked

        self.assertTrue(is_login_cf_blocked(475))
        self.assertTrue(is_login_cf_blocked(403))
        self.assertFalse(is_login_cf_blocked(200))
        self.assertFalse(is_login_cf_blocked(None))


class TestEnsureSessionTtlProbe(unittest.TestCase):
    @patch("xoso66_session.persist_session")
    @patch("xoso66_session.get_user_balance")
    @patch("xoso66_session.load_sessions")
    @patch("xoso66_proxy.ensure_proxy")
    def test_ttl_expired_but_balance_ok_skips_login(
        self, _ensure_proxy, mock_load, mock_bal, mock_persist
    ):
        session = {
            "id": "acc1",
            "proxy": "1.2.3.4:1:a:b",
            "form_token": "ft",
            "cookies": {"PHPSESSID": "abc"},
            "headers": {"cf-auth-token": "tok"},
            "session_login_at": 1.0,
        }
        mock_load.return_value = {"acc1": session}
        mock_bal.return_value = {"ok": True, "balance": 99}

        with patch("xoso66_session.login_account") as mock_login:
            from xoso66_session import ensure_session

            out = ensure_session("acc1")
            self.assertEqual(out["form_token"], "ft")
            mock_login.assert_not_called()
            mock_persist.assert_called()
            self.assertGreater(float(out.get("session_login_at") or 0), 1.0)


class TestEnsureSessionLightProbe(unittest.TestCase):
    @patch("xoso66_session.persist_session")
    @patch("xoso66_session.get_user_balance")
    @patch("xoso66_session.load_sessions")
    @patch("xoso66_proxy.ensure_proxy")
    def test_skips_refresh_when_balance_ok_without_clearance(
        self, _ensure_proxy, mock_load, mock_bal, mock_persist
    ):
        import time

        session = {
            "id": "acc1",
            "proxy": "1.2.3.4:1:a:b",
            "form_token": "ft",
            "cookies": {"PHPSESSID": "abc"},
            "headers": {},
            "session_login_at": time.time(),  # còn TTL — không force login
        }
        mock_load.return_value = {"acc1": session}
        mock_bal.return_value = {"ok": True, "balance": 50}

        with patch("xoso66_session.refresh_cloudflare") as mock_refresh:
            from xoso66_session import ensure_session

            out = ensure_session("acc1")
            self.assertEqual(out["cookies"]["PHPSESSID"], "abc")
            mock_refresh.assert_not_called()
            mock_persist.assert_called()


class TestSyncChromeRateLimit(unittest.TestCase):
    @patch("xoso66_session._mark_sync_chrome")
    @patch("xoso66_cf.is_cf_rate_limited")
    @patch("xoso66_cms_chrome.resolve_cms_chrome_by_device")
    @patch("xoso66_accounts_db.get_account")
    @patch("xoso66_session.load_sessions")
    def test_sync_aborts_when_rate_limited(
        self, mock_load, mock_get_account, mock_resolve, mock_rl, _mark
    ):
        from pathlib import Path
        import tempfile

        mock_rl.return_value = True
        with tempfile.TemporaryDirectory() as td:
            profile = Path(td)
            session = {"id": "acc1", "proxy": "1.2.3.4:1:a:b", "cookies": {}}
            mock_load.return_value = {"acc1": session}
            mock_get_account.return_value = {"id": "acc1", "device": "XMSB76"}
            mock_resolve.return_value = {
                "device": "XMSB76",
                "proxy": "1.2.3.4:1:a:b",
                "profile_dir": str(profile),
            }

            from xoso66_session import sync_session_from_chrome

            out = sync_session_from_chrome("acc1", device="XMSB76")
            self.assertFalse(out.get("ok"))
            self.assertTrue(out.get("rate_limited"))


class TestDeadSessionChromeUiRecover(unittest.TestCase):
    @patch("xoso66_session.persist_session")
    @patch("xoso66_session._try_recover_dead_session_via_chrome_ui")
    @patch("xoso66_session.get_user_balance")
    @patch("xoso66_session.load_sessions")
    @patch("xoso66_proxy.ensure_proxy")
    def test_cooldown_balance_fail_calls_chrome_ui(
        self, _ensure_proxy, mock_load, mock_bal, mock_chrome, mock_persist
    ):
        import time

        import xoso66_session as sess

        session = {
            "id": "acc17952",
            "proxy": "1.2.3.4:1:a:b",
            "form_token": "ft",
            "cookies": {"PHPSESSID": "dead"},
            "headers": {"cf-auth-token": "tok"},
            "session_login_at": time.time(),
        }
        mock_load.return_value = {"acc17952": session}

        def _bal_side(_session, **_kwargs):
            # Trước Chrome: fail; sau khi recover: OK (session_is_valid).
            if mock_chrome.called:
                return {"ok": True, "balance": 100}
            return {"ok": False, "reason": "session dead"}

        mock_bal.side_effect = _bal_side
        mock_chrome.return_value = True
        with sess._LOGIN_ATTEMPT_LOCK:
            sess._LOGIN_ATTEMPT_LAST["acc17952"] = time.time()
            sess._LOGIN_BLOCKED_UNTIL.pop("acc17952", None)

        with patch("xoso66_session.bootstrap_prelogin"):
            out = sess.ensure_session("acc17952")
        self.assertIs(out, session)
        mock_chrome.assert_called()
        reason = str(mock_chrome.call_args.kwargs.get("reason") or "")
        self.assertIn("getBalance fail", reason)
        mock_persist.assert_called()

    @patch("xoso66_session._run_chrome_ui_login")
    def test_chrome_ui_respects_dead_cooldown(self, mock_run):
        import time

        import xoso66_session as sess

        aid = "acc_chrome_cool"
        with sess._LOGIN_ATTEMPT_LOCK:
            sess._CHROME_UI_DEAD_LAST[aid] = time.time()
        self.assertGreater(sess._chrome_ui_dead_cooldown_remaining(aid), 0)
        with patch("xoso66_accounts_db.username_for_log", return_value=aid):
            self.assertFalse(
                sess._try_recover_dead_session_via_chrome_ui(
                    {"id": aid}, aid, reason="probe"
                )
            )
        mock_run.assert_not_called()


class TestCfClearanceWithoutHeaders(unittest.TestCase):
    def setUp(self) -> None:
        import xoso66_session as sess

        self.sess = sess
        self.aid = "acc_cf_hdr"
        with sess._LOGIN_ATTEMPT_LOCK:
            sess._CF_HEADER_GAP_UNTIL.pop(self.aid, None)
            sess._CF_HEADER_GAP_REPORT.pop(self.aid, None)
            sess._CHROME_UI_DEAD_LAST.pop(self.aid, None)
            sess._LOGIN_BLOCKED_UNTIL.pop(self.aid, None)

    def _report(self) -> dict:
        return {
            "ok": False,
            "steps": [
                {
                    "ok": False,
                    "method": "playwright",
                    "has_clearance": True,
                    "has_cf_headers": False,
                    "captured_headers": [],
                }
            ],
        }

    def test_detects_clearance_without_headers(self) -> None:
        self.assertTrue(self.sess._playwright_clearance_without_headers(self._report()))
        self.assertFalse(
            self.sess._playwright_clearance_without_headers(
                {
                    "ok": False,
                    "steps": [
                        {
                            "ok": False,
                            "method": "playwright",
                            "error": "pip install playwright && playwright install chromium",
                        }
                    ],
                }
            )
        )

    @patch("xoso66_session._run_chrome_ui_login")
    @patch("xoso66_cf.is_cf_rate_limited", return_value=False)
    @patch("xoso66_cf.session_cf_ready", return_value=False)
    @patch("xoso66_session.refresh_cloudflare")
    def test_login_falls_back_to_chrome_ui(
        self, mock_refresh, _ready, _limited, mock_chrome
    ) -> None:
        mock_refresh.return_value = self._report()
        mock_chrome.return_value = {
            "cookies": {"PHPSESSID": "php"},
            "headers": {"cf-auth-token": "tok"},
            "form_token": "ft",
            "user_info": {},
        }
        session = {
            "id": self.aid,
            "username": "chungman12",
            "password": "secret",
            "cookies": {},
            "headers": {},
        }
        out = self.sess.login_account(session)
        mock_chrome.assert_called_once()
        reason = str(mock_chrome.call_args.kwargs.get("reason") or "")
        self.assertIn("xoso66_chrome_manual_login", reason)
        self.assertEqual(out["headers"]["cf-auth-token"], "tok")
        self.assertEqual(self.sess._cf_header_gap_remaining(self.aid), 0.0)

    @patch("xoso66_session._run_chrome_ui_login")
    @patch("xoso66_cf.is_cf_rate_limited", return_value=False)
    @patch("xoso66_cf.session_cf_ready", return_value=False)
    @patch("xoso66_session.refresh_cloudflare")
    def test_gap_cooldown_skips_playwright_and_chrome(
        self, mock_refresh, _ready, _limited, mock_chrome
    ) -> None:
        self.sess._mark_cf_header_gap(self.aid)
        session = {
            "id": self.aid,
            "username": "chungman12",
            "password": "secret",
            "cookies": {"cf_clearance": "c"},
            "headers": {},
        }
        with self.assertRaises(ValueError) as ctx:
            self.sess.login_account(session)
        self.assertIn("thiếu cf-auth-token", str(ctx.exception))
        self.assertIn("cooldown", str(ctx.exception))
        mock_refresh.assert_not_called()
        mock_chrome.assert_not_called()

    @patch("xoso66_session._run_chrome_ui_login")
    @patch("xoso66_cf.is_cf_rate_limited", return_value=False)
    @patch("xoso66_cf.session_cf_ready", return_value=False)
    @patch("xoso66_session.refresh_cloudflare")
    def test_other_cf_fail_keeps_playwright_hint(
        self, mock_refresh, _ready, _limited, mock_chrome
    ) -> None:
        mock_refresh.return_value = {
            "ok": False,
            "steps": [{"ok": False, "method": "curl_cffi", "has_clearance": False}],
        }
        session = {
            "id": self.aid,
            "username": "chungman12",
            "password": "secret",
            "cookies": {},
            "headers": {},
        }
        with self.assertRaises(ValueError) as ctx:
            self.sess.login_account(session)
        self.assertIn("pip install playwright", str(ctx.exception))
        mock_chrome.assert_not_called()


if __name__ == "__main__":
    unittest.main()
