# -*- coding: utf-8 -*-
"""Lệnh nạp auto — SQLite (local order id; serial_no ideally lúc tạo lệnh)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from xoso66_accounts_db import db_conn

_DEPOSIT_ORDERS_DDL = """
CREATE TABLE IF NOT EXISTS deposit_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    amount INTEGER NOT NULL DEFAULT 0,
    serial_no TEXT NOT NULL DEFAULT '',
    trade_no TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'Chờ Nạp',
    site_status INTEGER,
    site_status_formatted TEXT NOT NULL DEFAULT '',
    qr_image_path TEXT NOT NULL DEFAULT '',
    transfer_json TEXT NOT NULL DEFAULT '{}',
    third_party_tx_id TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    order_placed_at_ms INTEGER NOT NULL DEFAULT 0,
    da_nap_at_ms INTEGER NOT NULL DEFAULT 0,
    confirm_duration_sec INTEGER,
    device_nap TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def _deposit_orders_columns(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("PRAGMA table_info(deposit_orders)").fetchall()
    return {str(r[1]) for r in rows}


def migrate_deposit_orders_duration(conn: sqlite3.Connection | None = None) -> None:
    """Thêm da_nap_at_ms + confirm_duration_sec (idempotent)."""
    if conn is not None:
        _migrate_deposit_orders_duration_conn(conn)
        return
    with db_conn() as c:
        _migrate_deposit_orders_duration_conn(c)


def _migrate_deposit_orders_duration_conn(conn: sqlite3.Connection) -> None:
    conn.execute(_DEPOSIT_ORDERS_DDL)
    cols = _deposit_orders_columns(conn)
    if "da_nap_at_ms" not in cols:
        conn.execute(
            "ALTER TABLE deposit_orders ADD COLUMN da_nap_at_ms "
            "INTEGER NOT NULL DEFAULT 0"
        )
    if "confirm_duration_sec" not in cols:
        conn.execute(
            "ALTER TABLE deposit_orders ADD COLUMN confirm_duration_sec INTEGER"
        )
    if "device_nap" not in cols:
        conn.execute(
            "ALTER TABLE deposit_orders ADD COLUMN device_nap TEXT NOT NULL DEFAULT ''"
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_deposit_orders_table(conn: sqlite3.Connection | None = None) -> None:
    if conn is not None:
        conn.execute(_DEPOSIT_ORDERS_DDL)
        migrate_deposit_orders_duration(conn)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_deposit_orders_serial "
            "ON deposit_orders(serial_no) WHERE serial_no != ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_deposit_orders_account "
            "ON deposit_orders(account_id, created_at DESC)"
        )
        return
    with db_conn() as c:
        init_deposit_orders_table(c)


def create_deposit_order_row(
    *,
    account_id: str,
    username: str,
    amount: int,
    serial_no: str = "",
    trade_no: str = "",
    status: str = "Chờ Nạp",
    order_placed_at_ms: int = 0,
    qr_image_path: str = "",
    transfer_info: dict | None = None,
    error_message: str = "",
) -> int:
    now = _now_iso()
    with db_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO deposit_orders (
                account_id, username, amount, serial_no, trade_no, status,
                site_status, site_status_formatted, qr_image_path, transfer_json,
                third_party_tx_id, error_message, order_placed_at_ms,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, '', ?, ?, '', ?, ?, ?, ?)
            """,
            (
                str(account_id),
                str(username or ""),
                int(amount),
                str(serial_no or ""),
                str(trade_no or ""),
                str(status),
                str(qr_image_path or ""),
                json.dumps(transfer_info or {}, ensure_ascii=False),
                str(error_message or ""),
                int(order_placed_at_ms or 0),
                now,
                now,
            ),
        )
        return int(cur.lastrowid)


def update_deposit_order(order_id: int, **fields: Any) -> None:
    allowed = {
        "serial_no",
        "trade_no",
        "status",
        "site_status",
        "site_status_formatted",
        "qr_image_path",
        "transfer_json",
        "third_party_tx_id",
        "error_message",
        "da_nap_at_ms",
        "confirm_duration_sec",
        "device_nap",
    }
    parts: list[str] = []
    vals: list[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "transfer_json" and isinstance(v, dict):
            v = json.dumps(v, ensure_ascii=False)
        parts.append(f"{k} = ?")
        vals.append(v)
    if not parts:
        return
    parts.append("updated_at = ?")
    vals.append(_now_iso())
    vals.append(int(order_id))
    with db_conn() as conn:
        conn.execute(
            f"UPDATE deposit_orders SET {', '.join(parts)} WHERE id = ?",
            vals,
        )


def mark_deposit_da_nap(order_id: int, *, at_ms: int | None = None, device_nap: str = "") -> None:
    """Ghi mốc bắt đầu đo thời gian nạp — callback bên thứ 3 «Đã Nạp»."""
    from xoso66_confirm_duration import now_ms

    row = get_deposit_order(int(order_id)) or {}
    extra: dict[str, Any] = {}
    dev = str(device_nap or "").strip()
    if dev:
        extra["device_nap"] = dev
    if int(row.get("da_nap_at_ms") or 0) > 0:
        update_deposit_order(int(order_id), status="Đã Nạp", **extra)
    else:
        update_deposit_order(
            int(order_id),
            status="Đã Nạp",
            da_nap_at_ms=int(at_ms if at_ms is not None else now_ms()),
            **extra,
        )
    try:
        from xoso66_payment_history_db import invalidate_deposit_day_cache

        invalidate_deposit_day_cache()
    except Exception:
        pass


def finalize_deposit_success(
    order_id: int,
    *,
    serial_no: str = "",
    site_status: int = 1,
    site_status_formatted: str = "Hoàn tất",
    game_item: dict[str, Any] | None = None,
) -> int:
    """Ghi Thành Công + confirm_duration_sec (Đã Nạp → game Hoàn tất). Trả duration_sec."""
    from xoso66_confirm_duration import (
        compute_confirm_duration_sec,
        game_item_end_ms,
        now_ms,
    )

    row = get_deposit_order(int(order_id)) or {}
    start_ms = int(row.get("da_nap_at_ms") or 0)
    end_ms = game_item_end_ms(game_item)
    if end_ms <= 0:
        end_ms = now_ms()
    duration = compute_confirm_duration_sec(start_ms, end_ms)
    fields: dict[str, Any] = {
        "status": "Thành Công",
        "serial_no": str(serial_no or ""),
        "site_status": int(site_status),
        "site_status_formatted": str(site_status_formatted or "Hoàn tất"),
    }
    if duration > 0:
        fields["confirm_duration_sec"] = duration
    update_deposit_order(int(order_id), **fields)
    try:
        from xoso66_payment_history_db import invalidate_deposit_day_cache

        invalidate_deposit_day_cache()
    except Exception:
        pass
    return duration


def get_deposit_order(order_id: int) -> dict[str, Any] | None:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT * FROM deposit_orders WHERE id = ?",
            (int(order_id),),
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    try:
        d["transfer_info"] = json.loads(d.pop("transfer_json") or "{}")
    except json.JSONDecodeError:
        d["transfer_info"] = {}
    return d


def list_deposit_orders_db(
    *,
    account_id: str | None = None,
    username: str | None = None,
    status: str | None = None,
    page: int = 1,
    limit: int = 50,
) -> dict[str, Any]:
    page = max(1, int(page))
    limit = max(1, min(200, int(limit)))
    offset = (page - 1) * limit
    where: list[str] = ["1=1"]
    params: list[Any] = []
    if account_id:
        where.append("account_id = ?")
        params.append(str(account_id))
    if username:
        u = f"%{str(username).strip()}%"
        where.append("(username LIKE ? OR account_id LIKE ?)")
        params.extend([u, u])
    if status:
        where.append("status = ?")
        params.append(str(status).strip())
    wsql = " AND ".join(where)
    with db_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM deposit_orders WHERE {wsql}",
            params,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT * FROM deposit_orders
            WHERE {wsql}
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        try:
            d["transfer_info"] = json.loads(d.pop("transfer_json") or "{}")
        except json.JSONDecodeError:
            d["transfer_info"] = {}
        out.append(d)
    return {"total": int(total), "page": page, "limit": limit, "list": out}


def has_pending_deposit(account_id: str, *, max_age_sec: int = 900) -> bool:
    """Có lệnh chưa kết thúc (tránh tạo trùng)."""
    import time

    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, status, order_placed_at_ms FROM deposit_orders
            WHERE account_id = ?
            ORDER BY id DESC LIMIT 5
            """,
            (str(account_id),),
        ).fetchall()
    terminal = frozenset({"Thành Công", "Thất Bại", "Huỷ"})
    now_ms = int(time.time() * 1000)
    for r in rows:
        st = str(r["status"] or "")
        if st in terminal:
            continue
        placed = int(r["order_placed_at_ms"] or 0)
        if placed and (now_ms - placed) > max_age_sec * 1000:
            continue
        return True
    return False


# Lệnh còn đang xử lý — chưa kết luận thành công/thất bại.
_DEPOSIT_PENDING_STATUSES = frozenset({
    "Chờ Nạp",
    "Đã tạo đơn",
    "Chờ bên thứ 3",
    "Đã Nạp",
    "Đang Nạp",
})
DEPOSIT_PENDING_STATUSES = _DEPOSIT_PENDING_STATUSES


def list_pending_deposit_orders(
    *,
    max_age_sec: int | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Lệnh nạp chưa terminal — mới nhất trước. max_age_sec lọc theo order_placed_at_ms (fallback created)."""
    import time
    from datetime import datetime, timezone

    init_deposit_orders_table()
    lim = max(1, min(500, int(limit)))
    now_ms = int(time.time() * 1000)
    placeholders = ",".join("?" for _ in _DEPOSIT_PENDING_STATUSES)
    with db_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT id, account_id, username, amount, status, serial_no,
                   order_placed_at_ms, da_nap_at_ms, created_at, updated_at
            FROM deposit_orders
            WHERE status IN ({placeholders})
            ORDER BY id DESC
            LIMIT ?
            """,
            [*_DEPOSIT_PENDING_STATUSES, lim * 3],
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        try:
            placed = int(d.get("order_placed_at_ms") or 0)
        except (TypeError, ValueError):
            placed = 0
        if placed <= 0:
            created = str(d.get("created_at") or "").strip()
            if created:
                try:
                    # ISO có/không Z
                    ts = created.replace("Z", "+00:00")
                    placed = int(
                        datetime.fromisoformat(ts)
                        .astimezone(timezone.utc)
                        .timestamp()
                        * 1000
                    )
                except ValueError:
                    placed = 0
        age_sec = max(0, (now_ms - placed) // 1000) if placed else 0
        if max_age_sec is not None and int(max_age_sec) > 0:
            if placed <= 0 or age_sec > int(max_age_sec):
                continue
        d["age_sec"] = age_sec
        d["order_placed_at_ms"] = placed
        out.append(d)
        if len(out) >= lim:
            break
    return out
DEPOSIT_SUCCESS_STATUS = "Thành Công"
DEPOSIT_FAIL_STATUS = "Thất Bại"
DEPOSIT_ORDER_TERMINAL_STATUSES = frozenset({
    DEPOSIT_SUCCESS_STATUS,
    DEPOSIT_FAIL_STATUS,
    "Huỷ",
    "Hủy",
})
# Đếm vào nạp-ngày hiệu lực (tránh nạp trùng play_min khi payment_orders còn lag).
_DEPOSIT_TODAY_CREDIT_STATUSES = frozenset({
    DEPOSIT_SUCCESS_STATUS,
    "Đã Nạp",
})
# Đã có N lệnh thất bại liên tục → khoá trước khi lấy thêm (tránh lần 3 bị game khoá).
CONSECUTIVE_DEPOSIT_FAIL_LOCK = 2


def local_auto_deposit_today_vnd(account_id: str) -> float:
    """
    Tổng amount lệnh nạp auto hôm nay VN (Đã Nạp / Thành Công).
    Dùng bù khi payment_orders (lịch sử game) chưa kịp sync sau poll Hoàn tất.
    """
    aid = str(account_id or "").strip()
    if not aid:
        return 0.0
    from xoso66_time_util import today_vn_str, vn_day_bounds_ms

    start_ms, end_ms = vn_day_bounds_ms(today_vn_str())
    init_deposit_orders_table()
    placeholders = ",".join("?" for _ in _DEPOSIT_TODAY_CREDIT_STATUSES)
    params: list[Any] = [aid, *sorted(_DEPOSIT_TODAY_CREDIT_STATUSES), start_ms, end_ms]
    with db_conn() as conn:
        row = conn.execute(
            f"""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM deposit_orders
            WHERE account_id = ?
              AND status IN ({placeholders})
              AND order_placed_at_ms >= ?
              AND order_placed_at_ms <= ?
            """,
            params,
        ).fetchone()
    return float((row["total"] if row else 0) or 0)


def consecutive_deposit_failures(account_id: str, *, limit: int = 30) -> int:
    """
    Số lệnh nạp thất bại liên tục gần nhất (mới → cũ).
    Thất bại = status khác «Thành Công»; bỏ qua lệnh còn pending.
    Gặp «Thành Công» thì dừng đếm.
    """
    aid = str(account_id or "").strip()
    if not aid:
        return 0
    init_deposit_orders_table()
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT status FROM deposit_orders
            WHERE account_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (aid, max(1, int(limit))),
        ).fetchall()
    n = 0
    for r in rows:
        st = str(r["status"] or "").strip()
        if not st or st in _DEPOSIT_PENDING_STATUSES:
            continue
        if st == DEPOSIT_SUCCESS_STATUS:
            break
        n += 1
    return n
