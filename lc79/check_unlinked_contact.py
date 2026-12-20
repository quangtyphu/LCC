# -*- coding: utf-8 -*-
"""
Kiểm tra user LC79 chưa liên kết Telegram hoặc SĐT.

Đọc toàn bộ user_profiles. Chỉ xét status Đang Chơi, Hết Tiền, Đủ Ngày.
Gọi GET /v1/minigame/user/detail-info.
Đã liên kết nếu mobile, mobilePhone hoặc telegramPhone có giá trị (một trong ba là đủ).
In username chưa liên kết.

Không đổi status khi proxy/token lỗi.
"""
from __future__ import annotations

import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

from curl_cffi import requests as curl_requests
import requests as std_requests

from game_api_helper import build_common_headers, build_common_params, build_proxies

DB_PATH = r"C:\Users\Quang\Documents\CMS\game_data.db"
DETAIL_URL = "https://wlb.tele68.com/v1/minigame/user/detail-info"
ALLOWED_STATUS = frozenset({"đang chơi", "hết tiền", "đủ ngày"})
WORKERS = 6
TIMEOUT = 18


def _status_ok(status: str) -> bool:
    return (status or "").strip().casefold() in ALLOWED_STATUS


def load_users() -> list[dict]:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT username, status, proxy, jwt, accessToken FROM user_profiles ORDER BY username"
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        status = str(row["status"] or "").strip()
        if not _status_ok(status):
            continue
        out.append(
            {
                "username": str(row["username"] or "").strip(),
                "status": status,
                "proxy": str(row["proxy"] or "").strip(),
                "jwt": str(row["jwt"] or "").strip(),
                "accessToken": str(row["accessToken"] or "").strip(),
            }
        )
    return [u for u in out if u["username"]]


def _filled(value) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    return text.lower() not in ("", "null", "none")


def _payload(data: dict) -> dict | None:
    if not isinstance(data, dict):
        return None
    if any(k in data for k in ("mobile", "mobilePhone", "telegramPhone")):
        return data
    inner = data.get("data")
    if isinstance(inner, dict) and any(k in inner for k in ("mobile", "mobilePhone", "telegramPhone")):
        return inner
    return None


def _get(username: str, jwt: str, access_token: str, proxy: str):
    proxies = build_proxies(proxy)
    if not proxies:
        raise RuntimeError("proxy không hợp lệ")
    headers = build_common_headers(jwt)
    params = build_common_params(access_token)
    try:
        return curl_requests.get(
            DETAIL_URL,
            params=params,
            headers=headers,
            proxies=proxies,
            timeout=TIMEOUT,
            impersonate="chrome120",
        )
    except Exception as e:
        msg = str(e).lower()
        need_fallback = (
            "curl: (35)" in msg
            or "boringssl" in msg
            or "invalid library" in msg
            or "curl: (28)" in msg
            or "curl: (56)" in msg
            or "curl: (16)" in msg
        )
        if not need_fallback:
            raise
        return std_requests.get(
            DETAIL_URL,
            params=params,
            headers=headers,
            proxies=proxies,
            timeout=TIMEOUT + 12,
        )


def check_user(user: dict) -> dict:
    username = user["username"]
    status = user["status"]
    jwt = user["jwt"]
    access_token = user["accessToken"]
    proxy = user["proxy"]
    if not proxy or not jwt or not access_token:
        return {"username": username, "status": status, "ok": False, "error": "thiếu proxy/jwt/accessToken"}

    try:
        resp = _get(username, jwt, access_token, proxy)
    except Exception as e:
        return {"username": username, "status": status, "ok": False, "error": str(e)}

    if resp.status_code in (401, 403):
        try:
            from jwt_manager import refresh_jwt_and_token

            if refresh_jwt_and_token(username):
                fresh = _reload_auth(username)
                if fresh:
                    jwt, access_token, proxy = fresh
                    resp = _get(username, jwt, access_token, proxy)
        except Exception as e:
            return {"username": username, "status": status, "ok": False, "error": f"refresh token: {e}"}

    if resp.status_code != 200:
        return {
            "username": username,
            "status": status,
            "ok": False,
            "error": f"HTTP {resp.status_code}",
        }

    try:
        body = resp.json()
    except Exception as e:
        return {"username": username, "status": status, "ok": False, "error": f"JSON: {e}"}

    info = _payload(body)
    if info is None:
        return {"username": username, "status": status, "ok": False, "error": "response không có field SĐT/tele"}

    linked = _filled(info.get("mobile")) or _filled(info.get("mobilePhone")) or _filled(info.get("telegramPhone"))
    return {
        "username": username,
        "status": status,
        "ok": True,
        "linked": linked,
        "mobile": info.get("mobile") or "",
        "mobilePhone": info.get("mobilePhone") or "",
        "telegramPhone": info.get("telegramPhone") or "",
    }


def _reload_auth(username: str) -> tuple[str, str, str] | None:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT proxy, jwt, accessToken FROM user_profiles WHERE username = ?",
            (username,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    proxy = str(row["proxy"] or "").strip()
    jwt = str(row["jwt"] or "").strip()
    token = str(row["accessToken"] or "").strip()
    if not proxy or not jwt or not token:
        return None
    return jwt, token, proxy


def main() -> int:
    users = load_users()
    print(f"Xét {len(users)} user (Đang Chơi / Hết Tiền / Đủ Ngày)", flush=True)
    if not users:
        print("Không có user thuộc 3 trạng thái này.")
        return 0

    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(check_user, user): user["username"] for user in users}
        done = 0
        for fut in as_completed(futures):
            done += 1
            try:
                results.append(fut.result())
            except Exception as e:
                results.append(
                    {
                        "username": futures[fut],
                        "status": "",
                        "ok": False,
                        "error": str(e),
                    }
                )
            if done % 20 == 0 or done == len(users):
                print(f"... {done}/{len(users)}", flush=True)

    unlinked = [r for r in results if r.get("ok") and not r.get("linked")]
    errors = [r for r in results if not r.get("ok")]
    unlinked.sort(key=lambda r: (r.get("status") or "", r["username"].lower()))
    errors.sort(key=lambda r: r["username"].lower())

    print()
    print(f"Chưa liên kết ({len(unlinked)}):")
    if not unlinked:
        print("(không có)")
    else:
        for row in unlinked:
            print(f"{row['username']}\t{row['status']}")

    if errors:
        print()
        print(f"Không kiểm tra được ({len(errors)}):")
        for row in errors:
            print(f"{row['username']}\t{row.get('status') or ''}\t{row.get('error')}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
