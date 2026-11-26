# -*- coding: utf-8 -*-
"""
Lỗi site nghiêm trọng → đổi status acc sang «Lỗi» và dừng auto-mission.

«Thao tác … lặp lại quá thường xuyên» = tạm thời (spam) —
xử lý bằng login backoff trong xoso66_session, KHÔNG đánh STATUS_LỖI.

HTTP 475 (CF) → thử login lại qua xoso66_chrome_manual_login / Chrome UI;
chỉ đánh STATUS_LỖI nếu login Chrome thất bại.

«Mã xác nhận không chính xác» (captcha) cũng không fatal —
login/register tự giải Capsolver và retry.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

# Lỗi login/phiên không tự hết — đánh Lỗi ngay (không chờ hết poll).
# HTTP 475: vẫn vào maybe_mark_account_loi nhưng ưu tiên Chrome UI trước khi Lỗi.
_FATAL_SESSION_MARKERS: tuple[str, ...] = (
    "login thất bại",
    "login that bai",
    "sessioninvaliderror",
    "http 475",
    "cloudflare chặn post /user/login",
    "đã đánh lỗi",
)

# Poll auto-mission: cooldown/backoff — thử lại; hết poll mà vẫn vậy → Lỗi.
_TRANSIENT_SESSION_MARKERS: tuple[str, ...] = (
    "login cooldown",
    "login backoff",
    "sau login + refresh cf vẫn không getbalance",
    "getbalance vẫn fail",
    "getbalance thất bại",
    "giải mã response",
    "incorrect padding",
    "decrypt",
)

# Chỉ lỗi thật sự cần gỡ acc khỏi pool. Rate-limit tạm không nằm đây.
_FATAL_MSG_MARKERS: tuple[str, ...] = ()

# Tránh mở Chrome nhiều lần khi cùng 1 acc gặp 475 liên tiếp (claim + finish).
_CF475_CHROME_COOLDOWN_SEC = int(
    os.environ.get("XOSO66_CF475_API_CHROME_COOLDOWN_SEC", "300")
)
_CF475_CHROME_TIMEOUT_SEC = int(
    os.environ.get("XOSO66_CF475_CHROME_UI_TIMEOUT_SEC", "180")
)
_CF475_LAST: dict[str, tuple[float, bool]] = {}
_CF475_LOCK = threading.Lock()


def is_fatal_system_error_msg(msg: str) -> bool:
    m = str(msg or "").strip().lower()
    if not m:
        return False
    if any(marker in m for marker in _FATAL_SESSION_MARKERS):
        return True
    if not _FATAL_MSG_MARKERS:
        return False
    return any(marker in m for marker in _FATAL_MSG_MARKERS)


def is_http_cf_block_msg(msg: str) -> bool:
    """True nếu msg là HTTP 475 (Cloudflare) — có thể cứu bằng Chrome UI login."""
    m = str(msg or "").strip().lower()
    if not m:
        return False
    # Login path đã thử Chrome UI và đánh Lỗi — không mở Chrome lại.
    if "đã đánh lỗi" in m or "da danh loi" in m:
        return False
    return "http 475" in m


def is_transient_session_error(msg: str) -> bool:
    m = str(msg or "").strip().lower()
    if not m:
        return False
    return any(marker in m for marker in _TRANSIENT_SESSION_MARKERS)


def is_session_recovery_error(msg: str) -> bool:
    """Phiên/getBalance/login — auto-mission poll; hết poll mà vẫn lỗi → Lỗi."""
    m = str(msg or "").strip().lower()
    if not m:
        return False
    if is_fatal_system_error_msg(m) or is_transient_session_error(m):
        return True
    needles = (
        "thông tin phiên không hợp lệ",
        "thong tin phien khong hop le",
        "phiên không hợp lệ",
        "phien khong hop le",
        "session/login",
        "chưa đăng nhập",
        "chua dang nhap",
    )
    return any(x in m for x in needles)


def _cf475_cooldown_remaining(account_id: str) -> float:
    key = str(account_id or "").strip()
    if not key:
        return 0.0
    with _CF475_LOCK:
        last = _CF475_LAST.get(key)
    if not last:
        return 0.0
    return max(0.0, _CF475_CHROME_COOLDOWN_SEC - (time.time() - last[0]))


def _cf475_last_ok(account_id: str) -> bool:
    key = str(account_id or "").strip()
    if not key:
        return False
    with _CF475_LOCK:
        last = _CF475_LAST.get(key)
    return bool(last and last[1])


def _mark_cf475_attempt(account_id: str, *, ok: bool) -> None:
    key = str(account_id or "").strip()
    if not key:
        return
    with _CF475_LOCK:
        _CF475_LAST[key] = (time.time(), bool(ok))


def try_recover_http_475_chrome_ui(
    account_id: str,
    *,
    session: dict[str, Any] | None = None,
    source: str = "",
) -> bool:
    """
    HTTP 475 → login lại qua Chrome UI (xoso66_chrome_manual_login / extension).
    True nếu login OK (session đã merge nếu truyền session).
    Tôn trọng cooldown để claim + finish không mở Chrome 2 lần.
    """
    aid = _resolve_account_id(account_id, session)
    if not aid:
        return False

    from xoso66_accounts_db import get_account, username_for_log

    row = get_account(aid) or {}
    u = username_for_log(aid, row or session or {})
    src = f"{source}: " if source else ""

    cool = _cf475_cooldown_remaining(aid)
    if cool > 0:
        if _cf475_last_ok(aid):
            print(
                f"[ACCOUNT] {u}: {src}HTTP 475 — dùng session Chrome UI gần đây "
                f"(cooldown ~{int(cool)}s)",
                flush=True,
            )
            if session is not None:
                _merge_fresh_session(aid, session)
            return True
        print(
            f"[ACCOUNT] {u}: {src}HTTP 475 — bỏ Chrome UI "
            f"(đã thử fail, cooldown ~{int(cool)}s)",
            flush=True,
        )
        return False

    enabled = os.environ.get("XOSO66_CF475_CHROME_UI", "1").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if not enabled:
        print(
            f"[ACCOUNT] {u}: {src}HTTP 475 — Chrome UI tắt (XOSO66_CF475_CHROME_UI=0)",
            flush=True,
        )
        return False

    print(
        f"[ACCOUNT] {u}: {src}HTTP 475 — login lại qua Chrome UI "
        f"(xoso66_chrome_manual_login, timeout={_CF475_CHROME_TIMEOUT_SEC}s)…",
        flush=True,
    )
    try:
        from xoso66_session import _run_chrome_ui_login

        sess = session if isinstance(session, dict) else {"id": aid}
        if not sess.get("id"):
            sess["id"] = aid
        recovered = _run_chrome_ui_login(
            sess,
            aid,
            reason=f"{src}HTTP 475 CF (API)".strip(),
            timeout_sec=_CF475_CHROME_TIMEOUT_SEC,
        )
    except Exception as exc:
        print(f"[ACCOUNT] {u}: Chrome UI login exception — {exc}", flush=True)
        _mark_cf475_attempt(aid, ok=False)
        return False

    ok = recovered is not None
    _mark_cf475_attempt(aid, ok=ok)
    if ok:
        if session is not None and session is not sess:
            _merge_fresh_session(aid, session)
        print(f"[ACCOUNT] {u}: HTTP 475 — Chrome UI login OK, tiếp tục", flush=True)
        return True
    print(f"[ACCOUNT] {u}: HTTP 475 — Chrome UI login thất bại → sẽ đánh Lỗi", flush=True)
    return False


def _merge_fresh_session(account_id: str, session: dict[str, Any]) -> None:
    try:
        from xoso66_session import apply_session_merge
        from xoso66_sessions_io import load_sessions

        fresh = load_sessions().get(account_id) or {}
        if fresh:
            apply_session_merge(session, fresh)
    except Exception:
        pass


def account_loi_for_unresolved_session(
    account_id: str,
    msg: str,
    *,
    source: str = "",
) -> bool:
    """
    Hết poll / không cứu được phiên → status «Lỗi», xóa hàng đợi auto-mission.
    HTTP 475: thử Chrome UI trước.
    """
    if not is_session_recovery_error(msg):
        return False
    if is_http_cf_block_msg(msg) and try_recover_http_475_chrome_ui(
        account_id, source=source or "hết poll"
    ):
        return False

    from xoso66_accounts_db import (
        STATUS_LOI,
        get_account,
        set_account_status,
        username_for_log,
    )

    aid = _resolve_account_id(account_id)
    if not aid:
        return False
    row = get_account(aid) or {}
    u = username_for_log(aid, row)
    short_msg = str(msg).strip()[:320]
    reason = f"{source}: {short_msg}" if source else short_msg
    if str(row.get("status") or "").strip() != STATUS_LOI:
        set_account_status(aid, STATUS_LOI, reason=reason)
    else:
        print(
            f"[ACCOUNT] {u}: phiên/login (đã Lỗi) — {short_msg}",
            flush=True,
        )
    _cancel_mission_queue(aid)
    print(
        f"[AUTO-MISSION] {u}: hết poll / không login được — → Lỗi ({short_msg})",
        flush=True,
    )
    return True


def _resolve_account_id(account_id: str = "", session: dict[str, Any] | None = None) -> str:
    aid = str(account_id or "").strip()
    if aid:
        return aid
    if not session:
        return ""
    aid = str(session.get("id") or session.get("_balance_log_account_id") or "").strip()
    if aid:
        return aid
    u = str(session.get("username") or "").strip()
    if not u:
        return ""
    from xoso66_accounts_db import get_account_by_username

    row = get_account_by_username(u)
    if not row:
        return ""
    return str(row.get("id") or "").strip()


def _cancel_mission_queue(aid: str) -> None:
    try:
        from xoso66_auto_mission_reward import cancel_mission_claim_queue

        cancel_mission_claim_queue(aid)
    except Exception:
        pass


def maybe_mark_account_loi(
    account_id: str,
    msg: str,
    *,
    source: str = "",
    session: dict[str, Any] | None = None,
) -> bool:
    """
    Nếu msg là lỗi hệ thống nghiêm trọng → status «Lỗi», xóa hàng đợi auto-mission.
    HTTP 475 → thử Chrome UI login trước; OK thì không đánh Lỗi (trả False).
    Trả True nếu đã xử lý (kể cả acc đã là Lỗi trước đó).
    """
    if not is_fatal_system_error_msg(msg):
        return False

    aid = _resolve_account_id(account_id, session)
    if not aid:
        return False

    if is_http_cf_block_msg(msg) and try_recover_http_475_chrome_ui(
        aid, session=session, source=source
    ):
        return False

    from xoso66_accounts_db import (
        STATUS_LOI,
        get_account,
        set_account_status,
        username_for_log,
    )

    row = get_account(aid) or {}
    u = username_for_log(aid, row)
    short_msg = str(msg).strip()[:320]
    reason = f"{source}: {short_msg}" if source else short_msg

    if str(row.get("status") or "").strip() != STATUS_LOI:
        set_account_status(aid, STATUS_LOI, reason=reason)
    else:
        print(
            f"[ACCOUNT] {u}: lỗi hệ thống (đã Lỗi) — {short_msg}",
            flush=True,
        )

    _cancel_mission_queue(aid)
    return True


def maybe_mark_account_loi_from_session(
    session: dict[str, Any],
    msg: str,
    *,
    source: str = "",
    account_id: str = "",
) -> bool:
    return maybe_mark_account_loi(
        account_id,
        msg,
        source=source,
        session=session,
    )


def maybe_mark_account_loi_from_api(
    session: dict[str, Any],
    body: Any,
    *,
    source: str = "",
    account_id: str = "",
) -> bool:
    """Kiểm tra body JSON API (code != 1) — trả True nếu đã đánh Lỗi."""
    if not isinstance(body, dict):
        return False
    if body.get("code") == 1:
        return False
    msg = str(body.get("msg") or body.get("message") or "")
    if not msg:
        return False
    return maybe_mark_account_loi(
        account_id,
        msg,
        source=source,
        session=session,
    )
