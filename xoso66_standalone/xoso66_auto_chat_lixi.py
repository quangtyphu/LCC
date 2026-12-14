# -*- coding: utf-8 -*-
"""
Auto nhận lì xì phòng chat. Mỗi giờ phát 1 bao, không cố định phút.

Chỉ chạy trong ``hours_start``..``hours_end`` VN (mặc định 11–21).
Ngoài khung giờ: worker bỏ qua, không discover/grab.

Bật: auto_chat_lixi.enabled=true. Song song parallel (mặc định 5).

Eligible (1 lần/ngày VN, cache file — các khung giờ chỉ lôi ra dùng):
- Nạp hôm qua ≥ ``min_deposit_yesterday_vnd`` (mặc định 300k)
- Cược hôm qua ≥ ``min_bet_yesterday_vnd`` (mặc định 1tr)

Discover: **1 nick** random (session sẵn) + getChatLog.red_notify.
- Phút ``minute`` → ``retry_through_minute`` (mặc định :02–:04): mỗi ``worker_tick_sec`` (mặc định 10s).
- Các phút còn lại trong giờ: mỗi ``slow_check_sec`` (mặc định 30s).
- Không thấy bao: im lặng, không in log, không ghi DB — check tiếp.
- Đã grab trong giờ đó (``ran``): nghỉ đến giờ sau.
Grab: thứ tự nick random, song song ``parallel``.
Vòng 1: nhận hết eligible (không retry code 1054/1030/476 và lỗi proxy curl 97 tại chỗ).
Nick lỗi cần retry → vòng 2 ngay sau vòng 1, chỉ những nick đó (có retry 1054/1030/476/proxy).

Empty response / HTTP 475 (mất session hoặc CF chặn) → **không** chen vào vòng retry
chính: đẩy sang luồng riêng (login lại → grab), tránh login chậm/475 làm chậm nhận lì xì.
``max_fail_streak``: số lần fail liên tiếp (bỏ qua skip_session) rồi dừng — ``0`` = không giới hạn.
"""

from __future__ import annotations

import json
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Empty, Queue
from typing import Any

from xoso66_chat_lixi_store import (
    init_chat_lixi_table,
    insert_claim,
    vn_hour_key,
)
from xoso66_config_util import load_config
from xoso66_paths import cms_game_data_dir
from xoso66_shutdown import stopping
from xoso66_time_util import now_vn, today_vn, today_vn_str

_RUN_LOCK = threading.Lock()
_STATE_FILE = Path(cms_game_data_dir()) / "chat_lixi_hourly_run_state.json"
_ELIGIBLE_FILE = Path(cms_game_data_dir()) / "chat_lixi_eligible_day.json"

# 1054 «Máy chủ đang bận, vui lòng thử lại sau» — gọi lại thêm tối đa 3 lần.
_BUSY_CODE = 1054
_BUSY_RETRY_MAX = 3
_BUSY_RETRY_DELAY_SEC = 1.0

# 1030 «Nhận lì xì không thành công, vui lòng thử lại» — retry chậm hơn.
_TRY_AGAIN_CODE = 1030
_TRY_AGAIN_RETRY_MAX = 3
_TRY_AGAIN_RETRY_DELAY_SEC = 15.0

# 476 «Thất bại» — retry như 1054/1030 (vòng 1 defer, vòng 2 tại chỗ).
_FAIL_CODE = 476
_FAIL_RETRY_MAX = 3
_FAIL_RETRY_DELAY_SEC = 1.0

# Proxy đóng giữa chừng (curl 97) — cùng nhịp 1054/476, không ghi error rồi bỏ.
_PROXY_RETRY_MAX = 3
_PROXY_RETRY_DELAY_SEC = 1.0

# Empty / CF 475 → luồng riêng: login rồi grab (không chặn batch nhận lì xì).
_CF_BLOCK_HTTP = frozenset({475, 403})
_SESSION_RETRY_Q: Queue[dict[str, Any]] = Queue()
_SESSION_RETRY_LOCK = threading.Lock()
_SESSION_RETRY_INFLIGHT: set[tuple[str, int]] = set()
_SESSION_RETRY_THREAD: threading.Thread | None = None
_SESSION_RETRY_THREAD_LOCK = threading.Lock()


def _cfg() -> dict[str, Any]:
    raw = load_config().get("auto_chat_lixi")
    return raw if isinstance(raw, dict) else {}


def auto_chat_lixi_enabled() -> bool:
    return bool(_cfg().get("enabled", False))


def _schedule_minute() -> int:
    return max(0, min(59, int(_cfg().get("minute", 2))))


def _retry_through_minute() -> int:
    """Phút cuối của cửa sổ check dày (gồm cả phút này). Sau đó chuyển sang slow_check_sec."""
    start = _schedule_minute()
    end = int(_cfg().get("retry_through_minute", start + 2))
    return max(start, min(59, end))


def _discover_minutes() -> tuple[int, ...]:
    start = _schedule_minute()
    end = _retry_through_minute()
    return tuple(range(start, end + 1))


def _slow_check_sec() -> float:
    """Nhịp check sau cửa sổ dày, đến hết giờ. Config ``slow_check_sec``, mặc định 30."""
    try:
        return max(1.0, float(_cfg().get("slow_check_sec", 30)))
    except (TypeError, ValueError):
        return 30.0


def _in_fast_discover_window(minute: int) -> bool:
    return _schedule_minute() <= int(minute) <= _retry_through_minute()


def _poll_interval_sec(minute: int) -> float:
    if _in_fast_discover_window(minute):
        return _worker_tick_sec()
    return _slow_check_sec()


def _parallel() -> int:
    return max(1, int(_cfg().get("parallel", 5)))


def _max_fail_streak() -> int:
    """0 = không giới hạn; >0 = dừng grab sau N lần không thành công liên tiếp."""
    try:
        return max(0, int(_cfg().get("max_fail_streak", 5)))
    except (TypeError, ValueError):
        return 5


def _worker_tick_sec() -> float:
    return float(_cfg().get("worker_tick_sec", 10))


def _profile() -> str:
    return str(_cfg().get("profile") or "android_app").strip() or "android_app"


def _try_again_retry_max() -> int:
    try:
        return max(0, int(_cfg().get("code_1030_retry_max", _TRY_AGAIN_RETRY_MAX)))
    except (TypeError, ValueError):
        return _TRY_AGAIN_RETRY_MAX


def _try_again_retry_delay_sec() -> float:
    try:
        return max(0.0, float(_cfg().get("code_1030_retry_delay_sec", _TRY_AGAIN_RETRY_DELAY_SEC)))
    except (TypeError, ValueError):
        return _TRY_AGAIN_RETRY_DELAY_SEC


def _min_deposit_yesterday_vnd() -> float:
    try:
        return max(0.0, float(_cfg().get("min_deposit_yesterday_vnd", 300_000)))
    except (TypeError, ValueError):
        return 300_000.0


def _min_bet_yesterday_vnd() -> float:
    try:
        return max(0.0, float(_cfg().get("min_bet_yesterday_vnd", 1_000_000)))
    except (TypeError, ValueError):
        return 1_000_000.0


def _hours_start() -> int:
    """Giờ VN đầu tiên còn nhận lì xì chat (inclusive). Mặc định 11."""
    try:
        return max(0, min(23, int(_cfg().get("hours_start", 11))))
    except (TypeError, ValueError):
        return 11


def _hours_end() -> int:
    """Giờ VN cuối cùng còn nhận lì xì chat (inclusive). Mặc định 21."""
    try:
        return max(0, min(23, int(_cfg().get("hours_end", 21))))
    except (TypeError, ValueError):
        return 21


def _in_chat_lixi_hours(now: datetime | None = None) -> bool:
    """True khi giờ VN nằm trong [hours_start, hours_end] (mặc định 11–21)."""
    dt = now if now is not None else now_vn()
    h = int(dt.hour)
    start = _hours_start()
    end = _hours_end()
    if start <= end:
        return start <= h <= end
    # wrap qua nửa đêm (không dùng mặc định; vẫn hỗ trợ nếu config đảo)
    return h >= start or h <= end


def _yesterday_vn_str() -> str:
    return (today_vn() - timedelta(days=1)).isoformat()


def _grab_code(result: dict[str, Any]) -> int | None:
    try:
        if result.get("code") is None:
            return None
        return int(result.get("code"))
    except (TypeError, ValueError):
        return None


def _is_server_busy_1054(result: dict[str, Any]) -> bool:
    return _grab_code(result) == _BUSY_CODE


def _is_try_again_1030(result: dict[str, Any]) -> bool:
    return _grab_code(result) == _TRY_AGAIN_CODE


def _is_fail_476(result: dict[str, Any]) -> bool:
    return _grab_code(result) == _FAIL_CODE


def _is_empty_grab_response(result: dict[str, Any]) -> bool:
    """
    Grab không trả code (body rỗng / parse fail / HTTP lỗi không JSON).
    VD: status=fail, code=null, msg="" — thường mất session hoặc CF 475.
    """
    if bool(result.get("ok")):
        return False
    return _grab_code(result) is None


def _grab_http_status(result: dict[str, Any]) -> int | None:
    try:
        raw = result.get("http_status")
        if raw is None:
            return None
        return int(raw)
    except (TypeError, ValueError):
        return None


def _is_proxy_closed_exc(exc: BaseException) -> bool:
    """ProxyError / curl 97 «connection to proxy closed» — lỗi đường truyền, không phải hết bao."""
    name = type(exc).__name__.lower()
    msg = str(exc or "").lower()
    if "proxyerror" in name or "proxyerror" in msg:
        return True
    if "connection to proxy closed" in msg or "curl: (97" in msg:
        return True
    try:
        from xoso66_proxy import is_proxy_transport_error

        if is_proxy_transport_error(exc):
            return True
    except Exception:
        pass
    return False


def _is_proxy_retry(result: dict[str, Any]) -> bool:
    if result.get("proxy_error"):
        return True
    msg = str(result.get("msg") or "").lower()
    return (
        "proxyerror" in msg
        or "connection to proxy closed" in msg
        or "curl: (97" in msg
    )


def _proxy_grab_result(exc: BaseException, red_id: int) -> dict[str, Any]:
    return {
        "ok": False,
        "code": None,
        "msg": f"{type(exc).__name__}: {exc}",
        "proxy_error": True,
        "red_id": int(red_id),
    }


def _grab_chat_red_retryable(
    session: dict,
    red_id: int,
    *,
    client_profile: str,
    join_chat: bool = True,
) -> dict[str, Any]:
    """Grab; ProxyError thành kết quả retry được, exception khác vẫn ném ra."""
    from xoso66_chat_red_packet import grab_chat_red

    try:
        return grab_chat_red(
            session,
            red_id,
            client_profile=client_profile,
            join_chat=join_chat,
        )
    except Exception as e:
        if _is_proxy_closed_exc(e):
            return _proxy_grab_result(e, int(red_id))
        raise


def _is_session_lost_grab(result: dict[str, Any]) -> bool:
    """Empty body hoặc CF HTTP 475/403 — cần login lại trên luồng riêng."""
    if bool(result.get("ok")):
        return False
    # Proxy đóng không phải mất session — đi vòng retry 1054/476, không login lại.
    if _is_proxy_retry(result):
        return False
    http = _grab_http_status(result)
    if http is not None and http in _CF_BLOCK_HTTP:
        return True
    return _is_empty_grab_response(result)


def _session_lost_label(result: dict[str, Any]) -> str:
    http = _grab_http_status(result)
    if http is not None and http in _CF_BLOCK_HTTP:
        return f"http_{http}"
    return "empty"


def _retry_plan(result: dict[str, Any]) -> tuple[int, float, bool, str] | None:
    """
    Trả (max_retry, delay_sec, join_chat_on_retry, label) nếu nên retry; None = dừng.
    Empty/475 không nằm đây — đi luồng session-retry riêng.
    Proxy curl 97 đi cùng 1054/476: vòng 1 hoãn, vòng 2 thử lại tại chỗ.
    """
    if _is_server_busy_1054(result):
        return (_BUSY_RETRY_MAX, _BUSY_RETRY_DELAY_SEC, False, "1054")
    if _is_try_again_1030(result):
        return (
            _try_again_retry_max(),
            _try_again_retry_delay_sec(),
            True,
            "1030",
        )
    if _is_fail_476(result):
        return (_FAIL_RETRY_MAX, _FAIL_RETRY_DELAY_SEC, False, "476")
    if _is_proxy_retry(result):
        return (_PROXY_RETRY_MAX, _PROXY_RETRY_DELAY_SEC, False, "97")
    return None


def _enqueue_session_retry(
    *,
    account_id: str,
    username: str,
    red_id: int,
    vn_hour: str,
    profile: str,
    reason: str,
    http_status: int | None = None,
) -> bool:
    """Đẩy job login+grab sang worker riêng. False nếu đã có job cùng nick+red."""
    aid = str(account_id or "").strip()
    if not aid or red_id is None:
        return False
    key = (aid, int(red_id))
    with _SESSION_RETRY_LOCK:
        if key in _SESSION_RETRY_INFLIGHT:
            return False
        _SESSION_RETRY_INFLIGHT.add(key)
    _SESSION_RETRY_Q.put(
        {
            "account_id": aid,
            "username": str(username or "").strip(),
            "red_id": int(red_id),
            "vn_hour": vn_hour,
            "profile": profile,
            "reason": reason,
            "http_status": http_status,
            "enqueued_at": now_vn().strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    return True


def _release_session_retry_inflight(account_id: str, red_id: int) -> None:
    with _SESSION_RETRY_LOCK:
        _SESSION_RETRY_INFLIGHT.discard((str(account_id), int(red_id)))


def _process_session_retry_job(job: dict[str, Any]) -> dict[str, Any]:
    """
    Luồng riêng: force login → grab lại (có retry 1054/1030/476/proxy tại chỗ).
    Không chạy trong pool nhận lì xì chính.
    """
    from xoso66_session import ensure_session, persist_session

    aid = str(job.get("account_id") or "").strip()
    user = str(job.get("username") or "").strip()
    red_id = int(job["red_id"])
    vn_hour = str(job.get("vn_hour") or vn_hour_key())
    profile = str(job.get("profile") or _profile()).strip() or _profile()
    reason = str(job.get("reason") or "empty")
    out: dict[str, Any] = {
        "account_id": aid,
        "username": user,
        "red_id": red_id,
        "status": "fail",
        "ok": False,
    }
    print(
        f"[AUTO-CHAT-LIXI-SESSION] {user or aid}: {reason} — "
        f"login lại rồi grab red_id={red_id}",
        flush=True,
    )
    try:
        session = ensure_session(aid, force_login=True)
        persist_session(aid, session)
    except Exception as e:
        msg = f"relogin fail: {type(e).__name__}: {e}"
        insert_claim(
            account_id=aid,
            username=user,
            red_id=red_id,
            money=0,
            status="fail",
            msg=msg[:500],
            vn_hour=vn_hour,
        )
        print(f"[AUTO-CHAT-LIXI-SESSION] {user or aid}: {msg}", flush=True)
        out["msg"] = msg
        return out

    if stopping():
        out["status"] = "aborted"
        out["msg"] = "stopping"
        return out

    g = _grab_chat_red_retryable(
        session, red_id, client_profile=profile, join_chat=True
    )
    retry_counts: dict[str, int] = {}
    while not stopping():
        # Sau login chỉ retry 1054/1030/476/proxy; empty lần nữa → fail (không login vòng).
        if _is_session_lost_grab(g):
            break
        plan = _retry_plan(g)
        if not plan:
            break
        max_retry, delay_sec, join_again, label = plan
        if max_retry <= 0:
            break
        used = retry_counts.get(label, 0)
        if used >= max_retry:
            break
        retry_n = used + 1
        retry_counts[label] = retry_n
        print(
            f"[AUTO-CHAT-LIXI-SESSION] {user or aid}: code {label} — "
            f"thử lại {retry_n}/{max_retry} (chờ {delay_sec:g}s"
            f"{', join phòng' if join_again else ''})",
            flush=True,
        )
        slept = 0.0
        while slept < delay_sec and not stopping():
            step = min(1.0, delay_sec - slept)
            time.sleep(step)
            slept += step
        if stopping():
            break
        g = _grab_chat_red_retryable(
            session,
            red_id,
            client_profile=profile,
            join_chat=join_again,
        )

    ok = bool(g.get("ok"))
    money = int(g.get("money") or 0) if ok else 0
    status = "success" if ok else "fail"
    msg = str(g.get("msg") or "")
    if not ok and _is_session_lost_grab(g):
        http = _grab_http_status(g)
        label = _session_lost_label(g)
        msg = msg or (
            f"after relogin still {label}"
            + (f" (http={http})" if http is not None else "")
        )
    insert_claim(
        account_id=aid,
        username=user,
        red_id=red_id,
        money=money,
        status=status,
        code=g.get("code") if g.get("code") is not None else None,
        msg=msg,
        vn_hour=vn_hour,
    )
    balance_after = None
    if ok:
        try:
            from xoso66_session import refresh_account_balance_to_db

            bal_rep = refresh_account_balance_to_db(aid, session, refresh=True)
            if bal_rep.get("ok"):
                balance_after = bal_rep.get("balance")
            else:
                print(
                    f"[AUTO-CHAT-LIXI-SESSION] {user or aid}: nhận OK (+{money:,}) "
                    f"nhưng sync balance fail: {bal_rep.get('error')}",
                    flush=True,
                )
        except Exception as e:
            print(
                f"[AUTO-CHAT-LIXI-SESSION] {user or aid}: nhận OK (+{money:,}) "
                f"nhưng sync balance lỗi: {e}",
                flush=True,
            )
    print(
        f"[AUTO-CHAT-LIXI-SESSION] {user or aid}: {status}"
        + (f" +{money:,}" if ok else f" code={g.get('code')} msg={msg[:80]}"),
        flush=True,
    )
    out.update(
        {
            "status": status,
            "ok": ok,
            "code": g.get("code"),
            "msg": msg,
            "money": money,
            "balance": balance_after,
            "retries": dict(retry_counts) if retry_counts else None,
        }
    )
    return out


def _session_retry_worker_loop() -> None:
    print(
        "[AUTO-CHAT-LIXI-SESSION] Worker riêng: empty/475 → login → grab",
        flush=True,
    )
    while not stopping():
        try:
            job = _SESSION_RETRY_Q.get(timeout=1.0)
        except Empty:
            continue
        aid = str(job.get("account_id") or "")
        try:
            red_id = int(job.get("red_id"))
        except (TypeError, ValueError):
            _SESSION_RETRY_Q.task_done()
            continue
        try:
            if not stopping():
                _process_session_retry_job(job)
        except Exception as e:
            if not stopping():
                print(
                    f"[AUTO-CHAT-LIXI-SESSION] Lỗi job {aid}/{red_id}: {e}",
                    flush=True,
                )
                try:
                    insert_claim(
                        account_id=aid,
                        username=str(job.get("username") or ""),
                        red_id=red_id,
                        money=0,
                        status="error",
                        msg=f"session_retry: {type(e).__name__}: {e}",
                        vn_hour=str(job.get("vn_hour") or vn_hour_key()),
                    )
                except Exception:
                    pass
        finally:
            _release_session_retry_inflight(aid, red_id)
            _SESSION_RETRY_Q.task_done()
    print("[AUTO-CHAT-LIXI-SESSION] Worker đã dừng.", flush=True)


def _ensure_session_retry_thread() -> None:
    global _SESSION_RETRY_THREAD
    with _SESSION_RETRY_THREAD_LOCK:
        t = _SESSION_RETRY_THREAD
        if t is not None and t.is_alive():
            return
        t = threading.Thread(
            target=_session_retry_worker_loop,
            daemon=False,
            name="xoso66-auto-chat-lixi-session",
        )
        _SESSION_RETRY_THREAD = t
        t.start()


def _load_state() -> dict[str, Any]:
    try:
        raw = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_state(payload: dict[str, Any]) -> None:
    _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _STATE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def _load_eligible_cache() -> dict[str, Any]:
    try:
        raw = json.loads(_ELIGIBLE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_eligible_cache(payload: dict[str, Any]) -> None:
    _ELIGIBLE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _ELIGIBLE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def _build_eligible_day_cache(
    accounts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Tính 1 lần/ngày VN: nick nạp hôm qua ≥ min_dep và cược hôm qua ≥ min_bet.
    Lưu file để 9 khung giờ chỉ đọc lại.
    """
    from xoso66_accounts_db import daily_bet_yesterday_vnd, list_accounts
    from xoso66_payment_history_db import deposit_yesterday_by_account

    vn_day = today_vn_str()
    source_day = _yesterday_vn_str()
    min_dep = _min_deposit_yesterday_vnd()
    min_bet = _min_bet_yesterday_vnd()
    rows = accounts if accounts is not None else list_accounts()
    dep_map = deposit_yesterday_by_account(force=True)

    eligible: list[dict[str, Any]] = []
    for acc in rows:
        aid = str(acc.get("id") or "").strip()
        if not aid:
            continue
        dep = float(dep_map.get(aid, 0.0) or 0.0)
        bet = float(daily_bet_yesterday_vnd(acc) or 0.0)
        if dep < min_dep or bet < min_bet:
            continue
        eligible.append(
            {
                "account_id": aid,
                "username": str(acc.get("username") or "").strip(),
                "deposit_yesterday": dep,
                "bet_yesterday": bet,
            }
        )

    payload: dict[str, Any] = {
        "vn_day": vn_day,
        "source_day": source_day,
        "min_deposit_yesterday_vnd": min_dep,
        "min_bet_yesterday_vnd": min_bet,
        "count": len(eligible),
        "accounts": eligible,
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_eligible_cache(payload)
    print(
        f"[AUTO-CHAT-LIXI] Eligible cache {vn_day}: {len(eligible)} nick "
        f"(nạp≥{min_dep:,.0f} + cược≥{min_bet:,.0f} ngày {source_day})",
        flush=True,
    )
    return payload


def _eligible_account_ids_for_today(
    accounts: list[dict[str, Any]] | None = None,
    *,
    force_rebuild: bool = False,
) -> list[str]:
    """Đọc cache ngày VN; thiếu/đổi ngưỡng thì build lại."""
    vn_day = today_vn_str()
    min_dep = _min_deposit_yesterday_vnd()
    min_bet = _min_bet_yesterday_vnd()
    st = {} if force_rebuild else _load_eligible_cache()
    ok = (
        str(st.get("vn_day") or "") == vn_day
        and float(st.get("min_deposit_yesterday_vnd") or -1) == float(min_dep)
        and float(st.get("min_bet_yesterday_vnd") or -1) == float(min_bet)
        and isinstance(st.get("accounts"), list)
    )
    if not ok:
        st = _build_eligible_day_cache(accounts)
    out: list[str] = []
    for row in st.get("accounts") or []:
        if not isinstance(row, dict):
            continue
        aid = str(row.get("account_id") or "").strip()
        if aid:
            out.append(aid)
    return out


def _filter_eligible_accounts(
    accounts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    ids = set(_eligible_account_ids_for_today(accounts))
    return [a for a in accounts if str(a.get("id") or "").strip() in ids]


def slot_already_ran(hour_key: str | None = None) -> bool:
    key = hour_key or vn_hour_key()
    st = _load_state()
    return str(st.get("vn_hour") or "") == key and bool(st.get("ran"))


def _hour_state(hour_key: str) -> dict[str, Any]:
    st = _load_state()
    if str(st.get("vn_hour") or "") != hour_key:
        return {}
    return st


def _tried_minutes_for_hour(hour_key: str) -> set[int]:
    st = _hour_state(hour_key)
    raw = st.get("tried_minutes")
    if not isinstance(raw, list):
        return set()
    out: set[int] = set()
    for x in raw:
        try:
            out.add(int(x))
        except (TypeError, ValueError):
            continue
    return out


def _mark_hour_progress(
    hour_key: str,
    *,
    minute: int,
    finished: bool,
    note: str = "",
) -> None:
    from datetime import datetime, timezone

    st = _load_state()
    tried: list[int] = []
    if str(st.get("vn_hour") or "") == hour_key and isinstance(st.get("tried_minutes"), list):
        tried = [int(x) for x in st["tried_minutes"] if x is not None]
    if minute not in tried:
        tried.append(minute)
    now_iso = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "vn_hour": hour_key,
        "ran": finished,
        "tried_minutes": sorted(tried),
        "last_attempt_at": now_iso,
        "updated_at": now_iso,
    }
    if note:
        payload["last_note"] = note
    if finished:
        payload["finished_at"] = now_iso
    _save_state(payload)


def _mark_slot_ran(hour_key: str, *, minute: int | None = None, note: str = "") -> None:
    _mark_hour_progress(
        hour_key,
        minute=minute if minute is not None else _retry_through_minute(),
        finished=True,
        note=note or "done",
    )


def _seconds_since_last_attempt(hour_key: str) -> float | None:
    raw = _hour_state(hour_key).get("last_attempt_at")
    if not raw:
        return None
    try:
        last = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - last).total_seconds())


def _due_for_hourly_run() -> bool:
    """Cả giờ đều check. Giờ đã grab thì bỏ. Không thấy bao không kết thúc slot."""
    now = now_vn()
    if not _in_chat_lixi_hours(now):
        return False
    minute = int(now.minute)
    hour_key = vn_hour_key(now)
    if slot_already_ran(hour_key):
        return False
    elapsed = _seconds_since_last_attempt(hour_key)
    if elapsed is not None and elapsed < _poll_interval_sec(minute):
        return False
    return True


def _session_ready(acc: dict[str, Any]) -> bool:
    sj = acc.get("session_json") if isinstance(acc.get("session_json"), dict) else {}
    token = str(sj.get("form_token") or "").strip()
    proxy = str(acc.get("proxy") or sj.get("proxy") or "").strip()
    return bool(token and proxy)


def _discover_live_red(session: dict[str, Any]) -> dict[str, Any] | None:
    from xoso66_chat_red_packet import discover_live_chat_red
    from xoso66_red_packet import apply_client_profile

    apply_client_profile(session, _profile())
    return discover_live_chat_red(session, join_chat=True)


def _defer_session_lost_grab(
    *,
    account_id: str,
    username: str,
    red_id: int,
    vn_hour: str,
    profile: str,
    grab: dict[str, Any],
    retries: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Ghi DB + đẩy job login+grab sang worker riêng; trả out cho batch chính."""
    label = _session_lost_label(grab)
    http = _grab_http_status(grab)
    msg = str(grab.get("msg") or "") or (
        f"{label} — defer session-retry"
        + (f" (http={http})" if http is not None else "")
    )
    queued = _enqueue_session_retry(
        account_id=account_id,
        username=username,
        red_id=red_id,
        vn_hour=vn_hour,
        profile=profile,
        reason=label,
        http_status=http,
    )
    insert_claim(
        account_id=account_id,
        username=username,
        red_id=red_id,
        money=0,
        status="defer_session_retry",
        code=grab.get("code") if grab.get("code") is not None else None,
        msg=msg if queued else f"{msg} (already queued)",
        vn_hour=vn_hour,
    )
    if queued:
        print(
            f"[AUTO-CHAT-LIXI] {username or account_id}: {label} — "
            f"đẩy luồng login+grab (không chặn nhận lì xì)",
            flush=True,
        )
    out: dict[str, Any] = {
        "account_id": account_id,
        "username": username,
        "red_id": red_id,
        "status": "defer_session_retry",
        "ok": False,
        "needs_retry": False,
        "session_retry": queued,
        "code": grab.get("code"),
        "msg": msg,
        "money": 0,
        "http_status": http,
    }
    if retries:
        out["retries"] = dict(retries)
    return out


def _grab_one(
    acc: dict[str, Any],
    *,
    red_id: int,
    vn_hour: str,
    profile: str,
    inline_retry: bool = True,
) -> dict[str, Any]:
    from xoso66_accounts_db import account_to_session_dict

    aid = str(acc.get("id") or "").strip()
    user = str(acc.get("username") or "").strip()
    out: dict[str, Any] = {
        "account_id": aid,
        "username": user,
        "red_id": red_id,
    }
    if not _session_ready(acc):
        insert_claim(
            account_id=aid,
            username=user,
            red_id=red_id,
            money=0,
            status="skip_session",
            msg="thieu form_token/proxy",
            vn_hour=vn_hour,
        )
        out["status"] = "skip_session"
        return out
    try:
        session = account_to_session_dict(acc)
        g = _grab_chat_red_retryable(session, red_id, client_profile=profile)
        # Empty / CF 475 → luồng riêng (login+grab), không chen batch chính.
        if _is_session_lost_grab(g):
            return _defer_session_lost_grab(
                account_id=aid,
                username=user,
                red_id=red_id,
                vn_hour=vn_hour,
                profile=profile,
                grab=g,
            )
        # Mỗi code retry có budget riêng; đổi code (1054↔1030↔476) thì đếm lại từ 1.
        retry_counts: dict[str, int] = {}
        # Vòng 1: không retry tại chỗ — đánh dấu needs_retry để quay lại cuối.
        if not inline_retry:
            plan = _retry_plan(g)
            if plan and not bool(g.get("ok")):
                _label = plan[3]
                insert_claim(
                    account_id=aid,
                    username=user,
                    red_id=red_id,
                    money=0,
                    status="defer_retry",
                    code=g.get("code") if g.get("code") is not None else None,
                    msg=str(g.get("msg") or f"code {_label} — defer end-retry"),
                    vn_hour=vn_hour,
                )
                out.update(
                    {
                        "status": "defer_retry",
                        "ok": False,
                        "needs_retry": True,
                        "code": g.get("code"),
                        "msg": g.get("msg"),
                        "money": 0,
                    }
                )
                return out
        else:
            while not stopping():
                # Trong vòng retry chính: nếu đột nhiên empty/475 → sang luồng riêng.
                if _is_session_lost_grab(g):
                    return _defer_session_lost_grab(
                        account_id=aid,
                        username=user,
                        red_id=red_id,
                        vn_hour=vn_hour,
                        profile=profile,
                        grab=g,
                        retries=retry_counts or None,
                    )
                plan = _retry_plan(g)
                if not plan:
                    break
                max_retry, delay_sec, join_again, label = plan
                if max_retry <= 0:
                    break
                used = retry_counts.get(label, 0)
                if used >= max_retry:
                    break
                retry_n = used + 1
                retry_counts[label] = retry_n
                print(
                    f"[AUTO-CHAT-LIXI] {user}: code {label} — "
                    f"thử lại {retry_n}/{max_retry} (chờ {delay_sec:g}s"
                    f"{', join phòng' if join_again else ''})",
                    flush=True,
                )
                # Ngủ theo từng giây để worker tắt nhanh khi stopping.
                slept = 0.0
                while slept < delay_sec and not stopping():
                    step = min(1.0, delay_sec - slept)
                    time.sleep(step)
                    slept += step
                if stopping():
                    break
                g = _grab_chat_red_retryable(
                    session,
                    red_id,
                    client_profile=profile,
                    join_chat=join_again,
                )
        ok = bool(g.get("ok"))
        money = int(g.get("money") or 0) if ok else 0
        status = "success" if ok else "fail"
        msg = str(g.get("msg") or "")
        insert_claim(
            account_id=aid,
            username=user,
            red_id=red_id,
            money=money,
            status=status,
            code=g.get("code") if g.get("code") is not None else None,
            msg=msg,
            vn_hour=vn_hour,
        )
        balance_after = None
        if ok:
            # Sync số dư mới vào accounts.balance sau khi nhận lì xì.
            try:
                from xoso66_session import refresh_account_balance_to_db

                bal_rep = refresh_account_balance_to_db(
                    aid, session, refresh=True
                )
                if bal_rep.get("ok"):
                    balance_after = bal_rep.get("balance")
                else:
                    print(
                        f"[AUTO-CHAT-LIXI] {user}: nhận OK (+{money:,}) "
                        f"nhưng sync balance fail: {bal_rep.get('error')}",
                        flush=True,
                    )
            except Exception as e:
                print(
                    f"[AUTO-CHAT-LIXI] {user}: nhận OK (+{money:,}) "
                    f"nhưng sync balance lỗi: {e}",
                    flush=True,
                )
        out.update(
            {
                "status": status,
                "ok": ok,
                "needs_retry": False,
                "code": g.get("code"),
                "msg": g.get("msg"),
                "money": money,
                "balance": balance_after,
                "retries": dict(retry_counts) if retry_counts else None,
            }
        )
    except Exception as e:
        insert_claim(
            account_id=aid,
            username=user,
            red_id=red_id,
            money=0,
            status="error",
            msg=f"{type(e).__name__}: {e}",
            vn_hour=vn_hour,
        )
        out["status"] = "error"
        out["msg"] = f"{type(e).__name__}: {e}"
        out["needs_retry"] = False
    return out


def _shuffle_accounts(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Thứ tự random mỗi lần check/nhận (DB mặc định ORDER BY id)."""
    out = list(accounts)
    random.shuffle(out)
    return out


def _discover_live_one(
    accounts: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """
    Một nick (đầu danh sách đã random, có session) — đủ để biết có bao live hay không.
    Trả (live|None, discover_user).
    """
    from xoso66_accounts_db import account_to_session_dict

    ready = [a for a in accounts if _session_ready(a)]
    if not ready:
        print("[AUTO-CHAT-LIXI] Discover: không có nick session sẵn", flush=True)
        return None, ""
    acc = ready[0]
    user = str(acc.get("username") or acc.get("id") or "")
    try:
        session = account_to_session_dict(acc)
        live = _discover_live_red(session)
        if live:
            print(
                f"[AUTO-CHAT-LIXI] Discover ok nick={user} "
                f"red_id={live.get('red_id')} "
                f"left={live.get('time_interval')}s source={live.get('source')}",
                flush=True,
            )
            return live, user
        return None, user
    except Exception as e:
        print(f"[AUTO-CHAT-LIXI] Discover lỗi {user}: {e}", flush=True)
        return None, user


def _grab_batch(
    accounts: list[dict[str, Any]],
    *,
    red_id: int,
    vn_hour: str,
    profile: str,
    workers: int,
    inline_retry: bool = True,
) -> list[dict[str, Any]]:
    """Grab một đợt; kết quả theo đúng thứ tự ``accounts`` (không theo as_completed)."""
    if not accounts:
        return []
    if workers <= 1 or len(accounts) <= 1:
        out: list[dict[str, Any]] = []
        for acc in accounts:
            if stopping():
                break
            out.append(
                _grab_one(
                    acc,
                    red_id=red_id,
                    vn_hour=vn_hour,
                    profile=profile,
                    inline_retry=inline_retry,
                )
            )
        return out

    indexed: list[tuple[int, dict[str, Any]]] = list(enumerate(accounts))
    results_by_idx: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(workers, len(accounts))) as pool:
        futs = {
            pool.submit(
                _grab_one,
                acc,
                red_id=red_id,
                vn_hour=vn_hour,
                profile=profile,
                inline_retry=inline_retry,
            ): idx
            for idx, acc in indexed
        }
        for fut in as_completed(futs):
            idx = futs[fut]
            acc = accounts[idx]
            try:
                results_by_idx[idx] = fut.result()
            except Exception as e:
                insert_claim(
                    account_id=str(acc.get("id") or ""),
                    username=str(acc.get("username") or ""),
                    red_id=red_id,
                    status="error",
                    msg=f"{type(e).__name__}: {e}",
                    vn_hour=vn_hour,
                )
                results_by_idx[idx] = {
                    "account_id": str(acc.get("id") or ""),
                    "username": str(acc.get("username") or ""),
                    "status": "error",
                    "msg": str(e),
                    "needs_retry": False,
                }
    return [results_by_idx[i] for i in range(len(accounts)) if i in results_by_idx]


def _grab_round(
    accounts: list[dict[str, Any]],
    *,
    red_id: int,
    vn_hour: str,
    profile: str,
    workers: int,
    fail_limit: int,
    inline_retry: bool,
) -> tuple[list[dict[str, Any]], bool]:
    """
    Chạy một vòng grab theo batch parallel.
    Trả (results, stopped_fail_streak).
    """
    results: list[dict[str, Any]] = []
    unlimited_fails = fail_limit == 0
    fail_streak = 0
    stopped_fail_streak = False
    idx = 0
    while idx < len(accounts):
        if stopping():
            break
        if unlimited_fails:
            take = min(workers, len(accounts) - idx)
        else:
            room = fail_limit - fail_streak
            if room <= 0:
                stopped_fail_streak = True
                break
            take = min(workers, room, len(accounts) - idx)
        batch = accounts[idx : idx + take]
        batch_rows = _grab_batch(
            batch,
            red_id=red_id,
            vn_hour=vn_hour,
            profile=profile,
            workers=take,
            inline_retry=inline_retry,
        )
        results.extend(batch_rows)

        for row in batch_rows:
            if row.get("status") in (
                "skip_session",
                "defer_retry",
                "defer_session_retry",
            ):
                continue
            if row.get("status") == "success":
                fail_streak = 0
            else:
                fail_streak += 1
                if not unlimited_fails and fail_streak >= fail_limit:
                    stopped_fail_streak = True
                    break

        idx += take
        if stopped_fail_streak:
            rest_n = len(accounts) - idx
            if rest_n > 0:
                print(
                    f"[AUTO-CHAT-LIXI] Dừng: {fail_limit} lần không thành công "
                    f"liên tiếp — bỏ {rest_n} nick còn lại (không ghi DB)",
                    flush=True,
                )
            break
    return results, stopped_fail_streak


def run_hourly_chat_lixi_batch(*, reason: str = "scheduled") -> dict[str, Any] | None:
    """Chạy 1 slot giờ — trả None nếu busy / ngoài khung giờ / đã chạy."""
    if not _RUN_LOCK.acquire(blocking=False):
        print("[AUTO-CHAT-LIXI] Đang chạy batch khác — bỏ qua", flush=True)
        return None
    try:
        init_chat_lixi_table()
        now = now_vn()
        hour_key = vn_hour_key(now)
        run_minute = int(now.minute)
        if not _in_chat_lixi_hours(now):
            print(
                f"[AUTO-CHAT-LIXI] {hour_key} ({reason}): ngoài khung "
                f"{_hours_start():02d}–{_hours_end():02d}h VN — bỏ qua",
                flush=True,
            )
            return {
                "ok": True,
                "vn_hour": hour_key,
                "red_id": None,
                "total": 0,
                "success": 0,
                "skipped": "outside_hours",
            }
        if slot_already_ran(hour_key):
            return None
        elapsed = _seconds_since_last_attempt(hour_key)
        if elapsed is not None and elapsed < _poll_interval_sec(run_minute):
            return None

        from xoso66_accounts_db import list_accounts

        all_accounts = list_accounts()
        # Eligible: nạp/cược hôm qua — cache 1 lần/ngày VN, 9 khung giờ chỉ lôi ra.
        accounts = _shuffle_accounts(_filter_eligible_accounts(all_accounts))
        profile = _profile()
        parallel = _parallel()
        fail_limit = _max_fail_streak()

        if not accounts:
            _mark_slot_ran(hour_key, minute=run_minute, note="no_eligible")
            print(
                f"[AUTO-CHAT-LIXI] {hour_key} ({reason}): không có nick đủ "
                f"nạp≥{_min_deposit_yesterday_vnd():,.0f} + "
                f"cược≥{_min_bet_yesterday_vnd():,.0f} hôm qua",
                flush=True,
            )
            return {
                "ok": True,
                "vn_hour": hour_key,
                "red_id": None,
                "total": 0,
                "success": 0,
                "skipped": "no_eligible",
            }

        # Discover: ưu tiên eligible; thiếu session thì fallback all.
        discover_pool = accounts if any(_session_ready(a) for a in accounts) else _shuffle_accounts(all_accounts)
        live, _discover_user = _discover_live_one(discover_pool)

        if not live:
            # Cả giờ chỉ có 1 bao, không biết phút nào. Không thấy thì check tiếp, im lặng.
            _mark_hour_progress(
                hour_key,
                minute=run_minute,
                finished=False,
                note="no_red_retry",
            )
            return {
                "ok": True,
                "vn_hour": hour_key,
                "red_id": None,
                "total": len(accounts),
                "success": 0,
                "skipped": "no_red",
                "retry": True,
            }

        red_id = int(live["red_id"])
        workers = 1 if len(accounts) <= 1 else max(1, min(parallel, len(accounts)))
        print(
            f"[AUTO-CHAT-LIXI] {hour_key} ({reason}): red_id={red_id} "
            f"left={live.get('time_interval')}s — {len(accounts)} nick eligible "
            f"(/{len(all_accounts)}), parallel={parallel}, "
            f"max_fail_streak={fail_limit or '∞'}, profile={profile}",
            flush=True,
        )

        # Vòng 1: nhận hết, không retry 1054/1030/476 tại chỗ.
        round1, stopped_fail_streak = _grab_round(
            accounts,
            red_id=red_id,
            vn_hour=hour_key,
            profile=profile,
            workers=workers,
            fail_limit=fail_limit,
            inline_retry=False,
        )
        by_id = {
            str(a.get("id") or "").strip(): a
            for a in accounts
            if str(a.get("id") or "").strip()
        }
        retry_accs = [
            by_id[str(r.get("account_id") or "").strip()]
            for r in round1
            if r.get("needs_retry")
            and str(r.get("account_id") or "").strip() in by_id
        ]
        results: list[dict[str, Any]] = [
            r for r in round1 if not r.get("needs_retry")
        ]

        # Vòng 2: chỉ nick defer — nối tiếp ngay, có inline retry 1054/1030/476.
        if retry_accs and not stopping() and not stopped_fail_streak:
            print(
                f"[AUTO-CHAT-LIXI] Vòng 1 xong — {len(retry_accs)} nick cần retry "
                f"(nhận lại ngay)",
                flush=True,
            )
            round2, stopped2 = _grab_round(
                _shuffle_accounts(retry_accs),
                red_id=red_id,
                vn_hour=hour_key,
                profile=profile,
                workers=min(workers, len(retry_accs)),
                fail_limit=fail_limit,
                inline_retry=True,
            )
            results.extend(round2)
            stopped_fail_streak = stopped_fail_streak or stopped2
        elif retry_accs and stopped_fail_streak:
            results.extend(r for r in round1 if r.get("needs_retry"))

        success = sum(1 for r in results if r.get("status") == "success")
        money = sum(int(r.get("money") or 0) for r in results if r.get("status") == "success")
        _mark_slot_ran(hour_key, minute=run_minute, note="grab_done")
        print(
            f"[AUTO-CHAT-LIXI] Xong {hour_key}: success={success}/{len(results)} "
            f"tổng +{money:,} (eligible={len(accounts)}, end_retry={len(retry_accs)})"
            + (" (stopped_fail_streak)" if stopped_fail_streak else ""),
            flush=True,
        )
        return {
            "ok": True,
            "vn_hour": hour_key,
            "red_id": red_id,
            "total": len(results),
            "success": success,
            "total_money": money,
            "eligible": len(accounts),
            "end_retry": len(retry_accs),
            "stopped_fail_streak": stopped_fail_streak,
            "results": results,
        }
    except Exception as e:
        print(f"[AUTO-CHAT-LIXI] Lỗi batch: {e}", flush=True)
        return {"ok": False, "error": str(e)}
    finally:
        _RUN_LOCK.release()


def worker_auto_chat_lixi_loop(*, quiet: bool = False) -> None:
    _ensure_session_retry_thread()
    if not quiet:
        en = "BẬT" if auto_chat_lixi_enabled() else "TẮT"
        mins = _discover_minutes()
        window = f":{mins[0]:02d}" if len(mins) == 1 else f":{mins[0]:02d}–:{mins[-1]:02d}"
        hs, he = _hours_start(), _hours_end()
        print(
            f"[AUTO-CHAT-LIXI] Worker: {hs:02d}–{he:02d}h VN, mỗi giờ 1 bao. "
            f"{window} mỗi {_worker_tick_sec():.0f}s, phút còn lại mỗi "
            f"{_slow_check_sec():.0f}s. Đã nhận thì nghỉ đến giờ sau. "
            f"Không thấy bao thì im. parallel {_parallel()}, "
            f"eligible nạp≥{_min_deposit_yesterday_vnd():,.0f}+"
            f"cược≥{_min_bet_yesterday_vnd():,.0f} hôm qua — hiện {en}",
            flush=True,
        )
    while not stopping():
        try:
            if auto_chat_lixi_enabled() and _due_for_hourly_run():
                run_hourly_chat_lixi_batch(reason="hourly discover VN")
        except Exception as e:
            if not stopping():
                print(f"[AUTO-CHAT-LIXI] Lỗi vòng quét: {e}", flush=True)
        if stopping():
            break
        time.sleep(1)
    print("[AUTO-CHAT-LIXI] Worker đã dừng.", flush=True)


def start_auto_chat_lixi_thread(*, quiet: bool = False) -> threading.Thread:
    """Luôn start — worker tự no-op khi enabled=false (CMS toggle không cần restart để tắt)."""
    _ensure_session_retry_thread()
    t = threading.Thread(
        target=worker_auto_chat_lixi_loop,
        kwargs={"quiet": quiet},
        daemon=False,
        name="xoso66-auto-chat-lixi",
    )
    t.start()
    return t
