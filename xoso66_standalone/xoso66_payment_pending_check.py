# -*- coding: utf-8 -*-
"""
Định kỳ check lệnh nạp/rút còn treo.

Mỗi chu kỳ (mặc định 5 phút):
  - Không có lệnh cần check trong max_age → im lặng
  - Nạp: chỉ «Đã Nạp» (bỏ Chờ bên thứ 3 / Chờ Nạp / Đang Nạp…)
  - Rút: submission chưa resolve
  - poll_site=true → gọi ls nạp/rút site để cập nhật DB
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from xoso66_config_util import load_config
from xoso66_shutdown import stopping

_LOG = "[NẠP-RÚT]"


def _cfg(cfg: dict | None = None) -> dict[str, Any]:
    raw = (cfg or load_config()).get("payment_pending_check")
    return raw if isinstance(raw, dict) else {}


def payment_pending_check_enabled(cfg: dict | None = None) -> bool:
    return bool(_cfg(cfg).get("enabled", True))


def _interval_sec(cfg: dict | None = None) -> int:
    return max(60, int(_cfg(cfg).get("interval_sec") or 300))


def _max_age_sec(cfg: dict | None = None) -> int:
    """Bỏ lệnh quá cũ (mặc định 6h) — tránh spam đơn treo từ tháng trước."""
    try:
        return max(60, int(_cfg(cfg).get("max_age_sec") or 21_600))
    except (TypeError, ValueError):
        return 21_600


def _poll_site(cfg: dict | None = None) -> bool:
    return bool(_cfg(cfg).get("poll_site", True))


def _parallel(cfg: dict | None = None) -> int:
    return max(1, min(16, int(_cfg(cfg).get("parallel") or 4)))


def _format_age(age_sec: int) -> str:
    s = max(0, int(age_sec))
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}p"
    h = m // 60
    rem = m % 60
    if rem:
        return f"{h}h{rem}p"
    return f"{h}h"


def _withdraw_poll_max() -> int:
    try:
        from xoso66_withdraw_tracking import withdraw_confirm_poll_max

        return int(withdraw_confirm_poll_max())
    except Exception:
        return 20


# Chỉ «Đã Nạp» → đối chiếu ls site. Bỏ Chờ bên thứ 3 / Đang Nạp / …
_DEPOSIT_SITE_CHECK_STATUSES = frozenset({"Đã Nạp"})


def collect_pending(*, max_age_sec: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from xoso66_deposit_orders_db import list_pending_deposit_orders
    from xoso66_payment_history_db import list_unresolved_withdraw_submissions

    withdraws = list_unresolved_withdraw_submissions(max_age_sec=max_age_sec, limit=100)
    deposits = [
        d
        for d in list_pending_deposit_orders(max_age_sec=max_age_sec, limit=100)
        if str(d.get("status") or "").strip() in _DEPOSIT_SITE_CHECK_STATUSES
    ]
    return withdraws, deposits


def _log_withdraw_status(row: dict[str, Any], *, note: str = "") -> None:
    from xoso66_accounts_db import username_for_log

    aid = str(row.get("account_id") or "").strip()
    u = username_for_log(aid)
    amt = int(row.get("amount") or 0)
    sn = str(row.get("serial_no") or "").strip() or "—"
    age = _format_age(int(row.get("age_sec") or 0))
    poll_n = int(row.get("poll_count") or 0)
    poll_max = _withdraw_poll_max()
    line = (
        f"{_LOG} RÚT {u}: {amt:,}đ · treo {age} · poll {poll_n}/{poll_max} "
        f"· serial {sn}"
    )
    if note:
        line += f" · {note}"
    print(line, flush=True)


def _log_deposit_status(row: dict[str, Any], *, note: str = "") -> None:
    from xoso66_accounts_db import username_for_log

    aid = str(row.get("account_id") or "").strip()
    u = str(row.get("username") or "").strip() or username_for_log(aid)
    oid = int(row.get("id") or 0)
    amt = int(float(row.get("amount") or 0))
    st = str(row.get("status") or "").strip() or "?"
    sn = str(row.get("serial_no") or "").strip() or "—"
    age = _format_age(int(row.get("age_sec") or 0))
    line = f"{_LOG} NẠP {u} #{oid}: {amt:,}đ · treo {age} · {st} · serial {sn}"
    if note:
        line += f" · {note}"
    print(line, flush=True)


def _check_one_withdraw(row: dict[str, Any], *, do_poll: bool) -> dict[str, Any]:
    from xoso66_accounts_db import username_for_log
    from xoso66_session import ensure_session, refresh_account_balance_to_db
    from xoso66_withdraw_tracking import try_confirm_withdraw_from_recent_list

    aid = str(row.get("account_id") or "").strip()
    u = username_for_log(aid)
    amt = int(row.get("amount") or 0)
    sn = str(row.get("serial_no") or "").strip() or None
    try:
        since_ms = int(row.get("submitted_at_ms") or 0)
    except (TypeError, ValueError):
        since_ms = 0
    if not do_poll:
        _log_withdraw_status(row, note="Chờ xử lý")
        return {"ok": True, "kind": "withdraw", "account_id": aid, "polled": False}

    try:
        session = ensure_session(aid, force_login=False)
    except Exception as e:
        _log_withdraw_status(row, note=f"không mở session — {e}")
        return {"ok": False, "kind": "withdraw", "account_id": aid, "error": str(e)}

    chk = try_confirm_withdraw_from_recent_list(
        session,
        account_id=aid,
        amount_vnd=amt,
        since_ms=since_ms or int(time.time() * 1000),
        serial_no=sn,
        log_prefix=None,
    )
    if chk.get("confirmed") and chk.get("success"):
        try:
            refresh_account_balance_to_db(aid, session, refresh=True)
        except Exception:
            pass
        _log_withdraw_status(row, note="→ Hoàn tất")
        return {
            "ok": True,
            "kind": "withdraw",
            "account_id": aid,
            "confirmed": True,
            "username": u,
        }
    if chk.get("terminal_failed"):
        _log_withdraw_status(row, note="→ thất bại (KQ cuối)")
        return {
            "ok": True,
            "kind": "withdraw",
            "account_id": aid,
            "terminal_failed": True,
            "username": u,
        }
    hint = str(chk.get("hint") or chk.get("error") or "Chờ xử lý").strip()
    _log_withdraw_status(row, note=hint)
    return {
        "ok": True,
        "kind": "withdraw",
        "account_id": aid,
        "confirmed": False,
        "username": u,
    }


def _check_one_deposit(row: dict[str, Any], *, do_poll: bool) -> dict[str, Any]:
    from xoso66_accounts_db import username_for_log
    from xoso66_deposit_orders_db import get_deposit_order
    from xoso66_deposit_tracking import (
        deposit_order_confirmed,
        deposit_order_failed,
        fetch_recent_deposit_list,
        finalize_da_nap_deposit_orders_from_list,
    )
    from xoso66_payment_history_db import sync_deposit_successes_from_list
    from xoso66_session import ensure_session

    aid = str(row.get("account_id") or "").strip()
    oid = int(row.get("id") or 0)
    st = str(row.get("status") or "").strip()
    sn = str(row.get("serial_no") or "").strip()
    u = str(row.get("username") or "").strip() or username_for_log(aid)

    # collect_pending đã lọc chỉ Đã Nạp.
    can_poll = do_poll and st in _DEPOSIT_SITE_CHECK_STATUSES and (bool(sn) or oid > 0)
    if not can_poll:
        _log_deposit_status(row, note="chưa poll site")
        return {
            "ok": True,
            "kind": "deposit",
            "account_id": aid,
            "order_id": oid,
            "polled": False,
        }

    if oid and deposit_order_confirmed(oid):
        _log_deposit_status(row, note="→ Thành Công (đã có)")
        return {
            "ok": True,
            "kind": "deposit",
            "account_id": aid,
            "order_id": oid,
            "confirmed": True,
        }
    failed = deposit_order_failed(oid) if oid else None
    if failed:
        _log_deposit_status(row, note=f"→ {failed}")
        return {
            "ok": True,
            "kind": "deposit",
            "account_id": aid,
            "order_id": oid,
            "failed": failed,
        }

    try:
        session = ensure_session(aid, force_login=False)
    except Exception as e:
        _log_deposit_status(row, note=f"không mở session — {e}")
        return {"ok": False, "kind": "deposit", "account_id": aid, "error": str(e)}

    try:
        items, err = fetch_recent_deposit_list(session)
        if err and not items:
            _log_deposit_status(row, note=f"API lỗi — {err}")
            return {"ok": False, "kind": "deposit", "account_id": aid, "error": err}
        sync_deposit_successes_from_list(aid, items)
        fin = finalize_da_nap_deposit_orders_from_list(aid, items)
    except Exception as e:
        _log_deposit_status(row, note=f"poll lỗi — {e}")
        return {"ok": False, "kind": "deposit", "account_id": aid, "error": str(e)}

    if oid and deposit_order_confirmed(oid):
        _log_deposit_status(row, note="→ Thành Công")
        return {
            "ok": True,
            "kind": "deposit",
            "account_id": aid,
            "order_id": oid,
            "confirmed": True,
            "username": u,
        }

    fresh = get_deposit_order(oid) if oid else None
    fresh_st = str((fresh or {}).get("status") or st).strip()
    n_fin = int((fin or {}).get("finalized") or 0) if isinstance(fin, dict) else 0
    note = f"finalize {n_fin}" if n_fin else ""
    _log_deposit_status({**row, "status": fresh_st}, note=note)
    return {
        "ok": True,
        "kind": "deposit",
        "account_id": aid,
        "order_id": oid,
        "confirmed": False,
        "status": fresh_st,
        "username": u,
    }


def run_payment_pending_check_once(*, cfg: dict | None = None) -> dict[str, Any]:
    """Một vòng: im nếu trống; có thì báo (+ poll site nếu bật)."""
    c = cfg or load_config()
    if not payment_pending_check_enabled(c):
        return {"ok": True, "skipped": True, "enabled": False}

    max_age = _max_age_sec(c)
    withdraws, deposits = collect_pending(max_age_sec=max_age)
    n_w, n_d = len(withdraws), len(deposits)
    if n_w == 0 and n_d == 0:
        return {
            "ok": True,
            "withdraw_n": 0,
            "deposit_n": 0,
            "silent": True,
        }

    bits: list[str] = []
    if n_w:
        bits.append(f"{n_w} rút treo")
    if n_d:
        bits.append(f"{n_d} nạp treo")
    print(f"{_LOG} {' · '.join(bits)} (≤{_format_age(max_age)})", flush=True)

    do_poll = _poll_site(c)
    workers = _parallel(c)
    confirmed_w = confirmed_d = 0
    fail_n = 0

    jobs: list[tuple[str, dict[str, Any]]] = []
    for row in withdraws:
        jobs.append(("withdraw", row))
    for row in deposits:
        jobs.append(("deposit", row))

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = []
        for kind, row in jobs:
            if kind == "withdraw":
                futs.append(ex.submit(_check_one_withdraw, row, do_poll=do_poll))
            else:
                futs.append(ex.submit(_check_one_deposit, row, do_poll=do_poll))
        for fut in as_completed(futs):
            if stopping():
                break
            try:
                rep = fut.result()
            except Exception as e:
                fail_n += 1
                print(f"{_LOG} Lỗi: {e}", flush=True)
                continue
            if not rep.get("ok"):
                fail_n += 1
            if rep.get("kind") == "withdraw" and rep.get("confirmed"):
                confirmed_w += 1
            if rep.get("kind") == "deposit" and rep.get("confirmed"):
                confirmed_d += 1

    return {
        "ok": fail_n == 0,
        "withdraw_n": n_w,
        "deposit_n": n_d,
        "confirmed_withdraw": confirmed_w,
        "confirmed_deposit": confirmed_d,
        "fail_n": fail_n,
        "polled": do_poll,
    }


def worker_payment_pending_check_loop(*, quiet: bool = False) -> None:
    if not payment_pending_check_enabled():
        return
    interval = _interval_sec()
    if not quiet:
        print(
            f"{_LOG} Worker mỗi {interval}s — im nếu không có lệnh treo "
            f"(max_age {_format_age(_max_age_sec())})",
            flush=True,
        )
    # Chờ nhẹ sau startup rồi check ngay 1 lần (có treo → báo sớm).
    first_delay = 60
    for _ in range(first_delay):
        if stopping():
            return
        time.sleep(1)
    while not stopping():
        try:
            run_payment_pending_check_once()
        except Exception as e:
            if not stopping():
                print(f"{_LOG} Lỗi vòng quét: {e}", flush=True)
        interval = _interval_sec()
        for _ in range(interval):
            if stopping():
                break
            time.sleep(1)
    print(f"{_LOG} Worker đã dừng.", flush=True)


def start_payment_pending_check_thread(*, quiet: bool = False) -> threading.Thread | None:
    if not payment_pending_check_enabled():
        return None
    t = threading.Thread(
        target=worker_payment_pending_check_loop,
        kwargs={"quiet": quiet},
        daemon=False,
        name="xoso66-payment-pending",
    )
    t.start()
    return t
