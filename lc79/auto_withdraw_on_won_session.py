

import sys
import os
import requests
import time
import json
import re
import asyncio
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

# Fix encoding cho Windows console
if sys.platform == 'win32':
    os.system('chcp 65001 > nul')

# ================= CONSTANTS =================
API_BASE = "http://127.0.0.1:3000"
WITHDRAW_AMOUNTS = [200000, 300000, 500000, 1000000]  # VND
import os as _os

_QUEUE_DIR = _os.path.dirname(_os.path.abspath(__file__))
QUEUE_STATE_FILE = _os.path.join(_QUEUE_DIR, "queue_state.json")

# Pending list: {username: {'amount': int, 'target_total_bet': int, 'added_at': timestamp}}
pending_withdrawals: Dict[str, Dict] = {}

# Required bet list: {username: target_total_bet}
required_bets: Dict[str, int] = {}

# Success cooldown: {username: next_attempt_time}
success_cooldowns: Dict[str, float] = {}
SUCCESS_COOLDOWN_SECONDS = 300  # 5 phút (300 giây)

# [-20] "Rút tiền chưa thành công…": giữ trong hàng chờ, thử lại sau 5 phút
WITHDRAW_MINUS20_RETRY_SECONDS = 300

# Global cooldown between withdraw commands (all users)
WITHDRAW_GLOBAL_COOLDOWN_SECONDS = 60  # 1 phút
last_withdraw_at: float = 0.0

# Lock để tránh race condition khi xử lý withdraw của cùng 1 user
import threading
processing_users: Dict[str, threading.Lock] = {}
global_withdraw_lock = threading.Lock()
pending_worker_thread: Optional[threading.Thread] = None

# --- Khung 23:55–hết ngày: tối đa 1 user rút / phiên (chọn balance cao nhất trong pool > min) ---
_late_night_lock = threading.Lock()
_late_night_buffer: Dict[str, Dict[str, int]] = {}
_late_night_timers: Dict[str, threading.Timer] = {}
_late_night_consumed: set[str] = set()
_LATE_NIGHT_CONSUMED_MAX = 4000
_LATE_NIGHT_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
_LATE_NIGHT_DEBOUNCE_SEC = 2.0


def _late_night_settings(config: dict) -> dict:
    """Đọc cụm LATE_NIGHT_AUTO_WITHDRAW; vẫn nhận key phẳng cũ nếu chưa có cụm."""
    defaults = {
        "ENABLED": 0,
        "START": "23:55",
        "END": "24:00",
        "MIN_BALANCE": 0,
    }
    out = dict(defaults)
    blk = config.get("LATE_NIGHT_AUTO_WITHDRAW")
    if isinstance(blk, dict):
        for k in defaults:
            if k in blk:
                out[k] = blk[k]
        return out
    legacy = {
        "ENABLED": "LATE_NIGHT_AUTO_WITHDRAW_ENABLED",
        "START": "LATE_NIGHT_AUTO_WITHDRAW_START",
        "END": "LATE_NIGHT_AUTO_WITHDRAW_END",
        "MIN_BALANCE": "LATE_NIGHT_AUTO_WITHDRAW_MIN_BALANCE",
    }
    for nk, ok in legacy.items():
        if ok in config:
            out[nk] = config[ok]
    return out


def _parse_hhmm_local(s: str, default_h: int, default_m: int) -> tuple[int, int]:
    s = (s or "").strip()
    if not s:
        return default_h, default_m
    parts = s.replace(":", " ").split()
    if len(parts) >= 2:
        try:
            return int(parts[0]), int(parts[1])
        except ValueError:
            pass
    if ":" in s:
        a, b = s.split(":", 1)
        try:
            return int(a), int(b)
        except ValueError:
            pass
    return default_h, default_m


def _is_late_night_auto_withdraw_window(config: dict) -> bool:
    s = _late_night_settings(config)
    if int(s.get("ENABLED", 0)) != 1:
        return False
    now = time.time()
    try:
        dt = datetime.fromtimestamp(now, tz=_LATE_NIGHT_TZ)
    except Exception:
        dt = datetime.fromtimestamp(now, tz=ZoneInfo("Asia/Ho_Chi_Minh"))
    minutes_now = dt.hour * 60 + dt.minute
    sh, sm = _parse_hhmm_local(str(s.get("START", "23:55")), 23, 55)
    eh, em = _parse_hhmm_local(str(s.get("END", "24:00")), 24, 0)
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if end_m <= start_m:
        end_m = 24 * 60
    return start_m <= minutes_now < end_m


def _late_night_min_balance(config: dict) -> int:
    try:
        return int(_late_night_settings(config).get("MIN_BALANCE", 0))
    except Exception:
        return 0


def _late_night_session_key(session_id: Any) -> str:
    if session_id is None:
        return "_unknown"
    return str(session_id)


def _prune_late_night_consumed() -> None:
    if len(_late_night_consumed) <= _LATE_NIGHT_CONSUMED_MAX:
        return
    _late_night_consumed.clear()


def _late_night_preliminary_eligible(username: str, balance: int, config: dict) -> bool:
    """Chỉ cần vượt MIN_BALANCE (Late Night) và có mức rút trong thang WITHDRAW_AMOUNTS."""
    if balance <= _late_night_min_balance(config):
        return False
    if not find_nearest_withdraw_amount(balance):
        return False
    return True


def _flush_late_night_session(session_key: str) -> None:
    with _late_night_lock:
        _late_night_timers.pop(session_key, None)
        candidates_map = _late_night_buffer.pop(session_key, {})
        if session_key in _late_night_consumed:
            return
        if not candidates_map:
            return

    config = load_config()
    if int(_late_night_settings(config).get("ENABLED", 0)) != 1:
        return
    if not _is_late_night_auto_withdraw_window(config):
        return

    ranked = sorted(candidates_map.items(), key=lambda kv: kv[1], reverse=True)
    winner: Optional[str] = None
    win_balance: int = 0
    for uname, bal in ranked:
        if not _late_night_preliminary_eligible(uname, bal, config):
            continue
        winner = uname
        win_balance = bal
        break

    if not winner:
        print(
            f"🌙 [AutoWithdraw][LateNight] Phiên {session_key}: không có user đủ điều kiện (>{_late_night_min_balance(config):,}đ + thang rút)",
            flush=True,
        )
        return

    with _late_night_lock:
        if session_key in _late_night_consumed:
            return
        _late_night_consumed.add(session_key)
        _prune_late_night_consumed()

    print(
        f"🌙 [AutoWithdraw][LateNight] Phiên {session_key}: chọn [{winner}] balance={win_balance:,}đ để rút (tối đa 1 user/phiên)",
        flush=True,
    )

    # Không bọc user_lock ở đây: handle_won_session_withdrawal tự khóa ngắn cho pending,
    # rồi gọi API ngoài lock — tránh kẹt Late Night (đã in "chọn" nhưng không "Gửi lệnh rút").
    try:
        result = handle_won_session_withdrawal(winner, win_balance, late_night_flush=True)
        if result.get("withdrew"):
            print(
                f"🌙 [AutoWithdraw][LateNight][{winner}] Đã rút {int(result.get('amount') or 0):,}đ",
                flush=True,
            )
        elif result.get("pending"):
            print(
                f"⏳ [AutoWithdraw][LateNight][{winner}] Chưa rút xong: {result.get('message', 'pending')}",
                flush=True,
            )
        elif result.get("ok") and result.get("message"):
            print(
                f"⏭️ [AutoWithdraw][LateNight][{winner}] {result.get('message')}",
                flush=True,
            )
        elif not result.get("ok"):
            print(
                f"⚠️ [AutoWithdraw][LateNight][{winner}] {result.get('error', result)}",
                flush=True,
            )
    except Exception as e:
        print(f"❌ [AutoWithdraw][LateNight][{winner}] {e}", flush=True)
        import traceback

        traceback.print_exc()


def _schedule_late_night_flush(session_key: str) -> None:
    delay = _LATE_NIGHT_DEBOUNCE_SEC
    with _late_night_lock:
        old = _late_night_timers.pop(session_key, None)
        if old:
            try:
                old.cancel()
            except Exception:
                pass
        t = threading.Timer(delay, _flush_late_night_session, args=[session_key])
        t.daemon = True
        _late_night_timers[session_key] = t
        t.start()


def _load_queue_state() -> dict:
    try:
        with open(QUEUE_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
            if not isinstance(data, dict):
                return {}
            # Normalize withdraw_queue
            wq = data.get("withdraw_queue")
            if isinstance(wq, list):
                migrated = {}
                for item in wq:
                    if isinstance(item, dict) and item.get("username"):
                        migrated[item["username"]] = item
                data["withdraw_queue"] = migrated
            elif not isinstance(wq, dict):
                data["withdraw_queue"] = {}
            # Normalize wager_queue
            gq = data.get("wager_queue")
            if isinstance(gq, list):
                migrated = {}
                for item in gq:
                    if isinstance(item, dict) and item.get("username"):
                        migrated[item["username"]] = item.get("target_total_bet")
                data["wager_queue"] = migrated
            elif not isinstance(gq, dict):
                data["wager_queue"] = {}
            return data
    except Exception:
        return {}


def _save_queue_state(state: dict) -> None:
    try:
        with open(QUEUE_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception:
        pass


def _sync_state_to_file() -> None:
    state = _load_queue_state()
    # withdraw_queue do module này quản lý vòng đời (mark/cancel/clear),
    # nên giữ hành vi "source of truth" từ RAM để không sót thao tác xóa.
    state["withdraw_queue"] = pending_withdrawals

    # wager_queue có thể được cập nhật bởi module khác (vd: withdraw.py),
    # vì vậy merge để tránh ghi đè mất dữ liệu vừa được cập nhật.
    file_gq = state.get("wager_queue")
    if not isinstance(file_gq, dict):
        file_gq = {}
    merged_gq = dict(file_gq)
    merged_gq.update(required_bets)
    state["wager_queue"] = merged_gq
    _save_queue_state(state)


def _load_state_into_memory() -> None:
    state = _load_queue_state()
    wq = state.get("withdraw_queue")
    gq = state.get("wager_queue")
    if isinstance(wq, dict):
        pending_withdrawals.update(wq)
    if isinstance(gq, dict):
        required_bets.update(gq)



# ================= HELPER FUNCTIONS =================

def _is_pending_worker_enabled() -> bool:
    """
    Cho phép worker tự retry pending hay không.
    Mặc định tắt để chỉ rút khi có won-session.
    """
    config = load_config()
    try:
        return int(config.get("AUTO_WITHDRAW_PENDING_WORKER", 0)) == 1
    except Exception:
        return False


def load_config() -> dict:
    """Lấy cấu hình từ config.json"""
    try:
        cfg_path = _os.path.join(_QUEUE_DIR, "config.json")
        with open(cfg_path, "r", encoding="utf-8") as f:
            config = json.load(f)
            return config
    except Exception as e:
        print(f"⚠️ Lỗi đọc config.json: {e}")
        return {}


def get_user_group(username: str) -> str:
    """
    Trả về nhóm của user: V2, V3, V1 (PRIORITY_USERS) hoặc DEFAULT
    """
    config = load_config()
    v2_users = [u for u in config.get("PRIORITY_USERS_V2", []) if u and u.strip()]
    v3_users = [u for u in config.get("PRIORITY_USERS_V3", []) if u and u.strip()]
    v1_users = [u for u in config.get("PRIORITY_USERS", []) if u and u.strip()]

    if username in v2_users:
        return "V2"
    if username in v3_users:
        return "V3"
    if username in v1_users:
        return "V1"
    return "DEFAULT"


def get_withdraw_threshold(group: str = "DEFAULT") -> int:
    """Lấy ngưỡng số dư tối thiểu để rút tiền theo group (VND)"""
    config = load_config()

    if group in ("V2", "V3"):
        return int(config.get("WITHDRAW_THRESHOLD_MIN_V1", config.get("WITHDRAW_THRESHOLD_MIN", 300000)))

    if group == "V1":
        return int(config.get("WITHDRAW_THRESHOLD_MIN_V1", config.get("WITHDRAW_THRESHOLD_MIN", 300000)))

    return int(config.get("WITHDRAW_THRESHOLD_MIN", 300000))


def find_nearest_withdraw_amount(balance: int) -> Optional[int]:

    if balance < WITHDRAW_AMOUNTS[0]:
        return None
    
    # Tìm số tiền lớn nhất ≤ balance
    for amount in reversed(WITHDRAW_AMOUNTS):
        if balance >= amount:
            return amount
    
    return None


def get_total_bet_for_user(username: str) -> int:

    try:
        r = requests.get(
            f"{API_BASE}/api/bet-totals",
            params={"username": username},
            timeout=5
        )
        
        if r.status_code != 200:
            print(f"⚠️ [{username}] API bet-totals error: {r.status_code}")
            return 0
        
        data = r.json()
        
        # API trả về direct object nếu có username param
        if isinstance(data, dict):
            # Dùng total_all (tổng cược tổng) vì không bị reset qua ngày/tuần/tháng
            total = int(data.get("total_all") or 0)
            return total
        
        return 0
        
    except Exception as e:
        print(f"⚠️ [{username}] Lỗi lấy tổng cược: {e}")
        return 0


# Cache ngắn bet-totals row khi chế độ tuần/tháng chặn rút
_bet_totals_row_cache: Dict[str, Tuple[float, dict]] = {}
_BET_TOTALS_ROW_CACHE_TTL = 30.0


def _period_bet_mode_threshold(config: dict, mode_key: str) -> Optional[int]:
    """ENABLED=1 trong mode_key → trả THRESHOLD; tắt / invalid → None."""
    block = config.get(mode_key)
    if not isinstance(block, dict):
        return None
    try:
        if int(block.get("ENABLED", 0)) != 1:
            return None
    except (TypeError, ValueError):
        return None
    try:
        thr = int(float(block.get("THRESHOLD", 0) or 0))
    except (TypeError, ValueError):
        return None
    return thr if thr > 0 else None


def _weekly_bet_mode_threshold(config: dict) -> Optional[int]:
    return _period_bet_mode_threshold(config, "WEEKLY_BET_MODE")


def _monthly_bet_mode_threshold(config: dict) -> Optional[int]:
    return _period_bet_mode_threshold(config, "MONTHLY_BET_MODE")


def _fetch_bet_totals_row(username: str) -> Optional[dict]:
    """Lấy 1 row bet-totals theo username; None khi lỗi/không có."""
    u = (username or "").strip()
    if not u:
        return None
    now = time.time()
    cached = _bet_totals_row_cache.get(u)
    if cached and (now - cached[0]) < _BET_TOTALS_ROW_CACHE_TTL:
        return cached[1]

    try:
        r = requests.get(
            f"{API_BASE}/api/bet-totals",
            params={"username": u},
            timeout=5,
        )
        if r.status_code != 200:
            print(f"⚠️ [{u}] API bet-totals error: {r.status_code}")
            return None
        data = r.json()
        row = data
        if isinstance(data, dict):
            inner = data.get("data")
            if isinstance(inner, list) and inner and isinstance(inner[0], dict):
                row = inner[0]
            elif isinstance(inner, dict):
                row = inner
        if not isinstance(row, dict):
            return None
        _bet_totals_row_cache[u] = (now, row)
        return row
    except Exception as e:
        print(f"⚠️ [{u}] Lỗi lấy bet-totals: {e}")
        return None


def get_total_week_for_user(username: str) -> Optional[int]:
    """total_week từ bet-totals; None khi lỗi/thiếu field."""
    row = _fetch_bet_totals_row(username)
    if row is None:
        return None
    raw = (
        row.get("total_week")
        or row.get("totalWeek")
        or row.get("week_bet")
        or row.get("weekBet")
    )
    if raw is None:
        return None
    try:
        return int(float(raw or 0))
    except (TypeError, ValueError):
        return None


def get_total_month_for_user(username: str) -> Optional[int]:
    """total_month từ bet-totals; None khi lỗi/thiếu field."""
    row = _fetch_bet_totals_row(username)
    if row is None:
        return None
    raw = (
        row.get("total_month")
        or row.get("totalMonth")
        or row.get("month_bet")
        or row.get("monthBet")
    )
    if raw is None:
        return None
    try:
        return int(float(raw or 0))
    except (TypeError, ValueError):
        return None


def weekly_mode_blocks_withdraw(username: str, config: Optional[dict] = None) -> Optional[str]:
    """
    Chế độ tuần bật + total_week < THRESHOLD → chặn rút (trả message).
    API lỗi khi weekly ON → cũng chặn (fail-closed). None = cho rút.
    """
    cfg = config if isinstance(config, dict) else load_config()
    week_max = _weekly_bet_mode_threshold(cfg)
    if week_max is None:
        return None
    tw = get_total_week_for_user(username)
    if tw is None:
        return (
            f"WEEKLY_BET_MODE bật — không lấy được total_week, "
            f"chặn rút tới khi đạt {week_max:,}"
        )
    if tw < week_max:
        return (
            f"WEEKLY_BET_MODE: total_week {tw:,} < THRESHOLD {week_max:,}, "
            "chưa đủ mốc tuần — không rút"
        )
    return None


def monthly_mode_blocks_withdraw(username: str, config: Optional[dict] = None) -> Optional[str]:
    """
    Chế độ tháng bật + total_month < THRESHOLD → chặn rút (trả message).
    API lỗi khi monthly ON → cũng chặn (fail-closed). None = cho rút.
    """
    cfg = config if isinstance(config, dict) else load_config()
    month_max = _monthly_bet_mode_threshold(cfg)
    if month_max is None:
        return None
    tm = get_total_month_for_user(username)
    if tm is None:
        return (
            f"MONTHLY_BET_MODE bật — không lấy được total_month, "
            f"chặn rút tới khi đạt {month_max:,}"
        )
    if tm < month_max:
        return (
            f"MONTHLY_BET_MODE: total_month {tm:,} < THRESHOLD {month_max:,}, "
            "chưa đủ mốc tháng — không rút"
        )
    return None


def period_bet_mode_blocks_withdraw(
    username: str, config: Optional[dict] = None
) -> Optional[str]:
    """Chặn rút nếu tuần hoặc tháng (đang bật) chưa đủ THRESHOLD."""
    cfg = config if isinstance(config, dict) else load_config()
    return (
        weekly_mode_blocks_withdraw(username, cfg)
        or monthly_mode_blocks_withdraw(username, cfg)
    )


def parse_required_bet_from_error(error_message: str) -> Optional[int]:

    try:
        # Chỉ lấy cụm số tiền ngay sau "vui lòng chơi thêm"
        # để tránh ăn nhầm các số khác có trong message/log.
        import re
        match = re.search(
            r"vui lòng chơi thêm\s+([0-9\.\,\s\u00a0]+)",
            str(error_message or ""),
            re.IGNORECASE,
        )
        if match:
            raw = match.group(1)
            # Giữ lại chữ số, loại bỏ dấu chấm/phẩy/khoảng trắng/NBSP
            digits = re.sub(r"[^\d]", "", raw)
            if digits:
                return int(digits)
    except Exception as e:
        print(f"⚠️ Lỗi parse error message: {e}")
    
    return None


def _is_withdraw_chờ_thêm_message(message: str) -> bool:
    """[-11] chỉ xử lý đặc biệt khi game báo đúng kiểu 'Bạn cần chờ thêm … giây'."""
    return "bạn cần chờ thêm" in str(message or "").lower()


def _parse_wait_seconds_from_withdraw_message(message: str) -> Optional[int]:
    """Parse số giây từ message lỗi rút (vd: 'chờ thêm 8 giây')."""
    try:
        import re

        s = str(message or "")
        m = re.search(r"chờ\s+thêm\s+(\d+)\s*giây", s, re.IGNORECASE)
        if m:
            return int(m.group(1))
        m = re.search(r"thêm\s+(\d+)\s*giây", s, re.IGNORECASE)
        if m:
            return int(m.group(1))
        m = re.search(r"(\d+)\s*giây", s, re.IGNORECASE)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def _parse_code(code):
    if isinstance(code, int):
        return code
    if isinstance(code, str):
        s = code.strip()
        if s.startswith("-"):
            s_num = s[1:]
            if s_num.isdigit():
                return -int(s_num)
        if s.isdigit():
            return int(s)
    return code


def extract_error_code_and_message(response_text: str) -> Tuple[Optional[int], str]:
    """
    Parse error code và message từ response của game API.
    
    Returns:
        (error_code, error_message)
    """
    try:
        data = json.loads(response_text) if isinstance(response_text, str) else response_text
        code = data.get("code")
        message = data.get("message", "")
        return code, message
    except Exception:
        return None, response_text


def if_user_reached_bet_target(username: str, target_total_bet: int) -> bool:

    current_total = get_total_bet_for_user(username)
    
    if current_total >= target_total_bet:
        return True
    else:
        return False


def is_user_waiting_to_withdraw(username: str) -> bool:
    pending = pending_withdrawals.get(username) or {}
    # ready = chờ rút; inflight = đang gọi API rút (cũng không cho bet thêm)
    return pending.get("status") in ("ready", "inflight")


def _set_pending_inflight(username: str) -> bool:
    """Chuyển ready -> inflight dưới caller đã giữ user_lock. False nếu không claim được."""
    pending = pending_withdrawals.get(username)
    if not isinstance(pending, dict):
        return False
    if (pending.get("status") or "ready") != "ready":
        return False
    pending["status"] = "inflight"
    pending_withdrawals[username] = pending
    return True


def _reset_pending_to_ready(username: str) -> None:
    """Trả inflight về ready (vd. exception / cooldown) để worker có thể retry."""
    pending = pending_withdrawals.get(username)
    if not isinstance(pending, dict):
        return
    pending["status"] = "ready"
    pending_withdrawals[username] = pending


def _can_attempt_withdraw_now() -> bool:
    return (time.time() - last_withdraw_at) >= WITHDRAW_GLOBAL_COOLDOWN_SECONDS


def _withdraw_locked_first_then_retry_minus11(
    username: str, amount: int, *, bypass_global_cooldown: bool = False
) -> dict:
    """
    Lần rút đầu: check global cooldown (trừ khi bypass_global_cooldown, vd. Late Night đã chọn 1 user/phiên).
    [-11] + nội dung 'Bạn cần chờ thêm': không sleep giữ lock; trả về delay để caller hẹn retry riêng theo user.
    [-11] khác: trả kết quả như bình thường.
    """
    global last_withdraw_at
    from withdraw import withdraw

    with global_withdraw_lock:
        if not bypass_global_cooldown and not _can_attempt_withdraw_now():
            return {"ok": False, "cooldown": True, "error": "Global cooldown active"}
        result = withdraw(username, amount)
        response_data = result.get("response") or {}
        if not isinstance(response_data, dict):
            response_data = {}
        error_code = _parse_code(response_data.get("code"))
        if error_code in (0, 1):
            last_withdraw_at = time.time()
            return result
        if error_code == -11:
            msg = str(response_data.get("message") or result.get("error") or "")
            if _is_withdraw_chờ_thêm_message(msg):
                wait = _parse_wait_seconds_from_withdraw_message(msg)
                if wait is None or wait < 1:
                    wait = 8
                delay = wait + 2
                print(
                    f"⏳ [AutoWithdraw][{username}] [-11 chờ thêm] Đợi {delay} giây ({wait}s game + 2s đệm) rồi retry riêng user này...",
                    flush=True,
                )
                if isinstance(result, dict):
                    result["retry_after_seconds"] = delay
                    result["pending"] = True
        return result


def _withdraw_with_global_cooldown(
    username: str, amount: int, *, bypass_global_cooldown: bool = False
) -> dict:
    """
    Chỉ set cooldown 60s khi rút thành công (code 0/1).
    [-11] + 'Bạn cần chờ thêm': sleep (N+2) giây rồi rút lại (lần 2 không check cooldown 60s).
    """
    return _withdraw_locked_first_then_retry_minus11(
        username, amount, bypass_global_cooldown=bypass_global_cooldown
    )


def _withdraw_for_pending(username: str, amount: int) -> dict:
    return _withdraw_locked_first_then_retry_minus11(username, amount)


def _get_latest_balance(username: str) -> Optional[int]:
    try:
        from get_balance import get_balance as get_balance_func
        result = get_balance_func(username)
        if isinstance(result, dict) and result.get("ok"):
            return int(result.get("balance") or 0)
    except Exception:
        return None
    return None


def _mark_pending_ready(
    username: str,
    balance: int,
    reason: str = "balance_ready",
    amount_override: Optional[int] = None,
    *,
    added_at: Optional[float] = None,
    next_retry_at: Optional[float] = None,
) -> Optional[int]:
    amount = amount_override if amount_override is not None else find_nearest_withdraw_amount(balance)
    if not amount:
        return None
    entry: Dict[str, Any] = {
        "amount": amount,
        "target_total_bet": None,
        "added_at": time.time() if added_at is None else float(added_at),
        "status": "ready",
        "reason": reason,
        "last_balance": balance,
    }
    if next_retry_at is not None:
        entry["next_retry_at"] = float(next_retry_at)
    pending_withdrawals[username] = entry
    # Luôn bật worker khi có pending để đảm bảo retry rút
    _ensure_pending_worker_running()
    _sync_state_to_file()
    return amount


def enqueue_playing_users_above_withdraw_threshold(
    *,
    reason: str = "mode_exit_enough_bet",
    log_prefix: str = "[AutoWithdraw]",
) -> List[str]:
    """
    Khi mode thoát vì mọi acc đủ cược: quét user status Đang Chơi,
    số dư > WITHDRAW_THRESHOLD_MIN → đưa vào withdraw queue.
    Các lệnh cách nhau WITHDRAW_GLOBAL_COOLDOWN_SECONDS (delay rút hiện tại).
    """
    config = load_config()
    try:
        threshold = int(config.get("WITHDRAW_THRESHOLD_MIN", 300000) or 300000)
    except (TypeError, ValueError):
        threshold = 300000

    try:
        from get_active_accounts import get_active_accounts

        accounts = get_active_accounts() or []
    except Exception as e:
        print(f"{log_prefix} ⚠️ Không lấy được acc Đang Chơi: {e}", flush=True)
        return []

    candidates: List[Tuple[str, int]] = []
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        username = str(acc.get("username") or "").strip()
        if not username:
            continue
        try:
            balance = int(float(acc.get("balance") or 0))
        except (TypeError, ValueError):
            balance = 0
        if balance <= threshold:
            continue
        if not find_nearest_withdraw_amount(balance):
            continue
        if is_user_waiting_to_withdraw(username):
            continue
        if period_bet_mode_blocks_withdraw(username, config):
            continue
        candidates.append((username, balance))

    candidates.sort(key=lambda item: item[1], reverse=True)

    queued_names: List[str] = []
    summary: List[str] = []
    now = time.time()
    delay = max(1, int(WITHDRAW_GLOBAL_COOLDOWN_SECONDS))
    for i, (username, balance) in enumerate(candidates):
        marked = _mark_pending_ready(
            username,
            balance,
            reason=reason,
            added_at=now + (i * 0.001),
            next_retry_at=(now + i * delay) if i > 0 else None,
        )
        if not marked:
            continue
        queued_names.append(username)
        summary.append(f"{username}(bal={balance:,})")

    if summary:
        print(
            f"{log_prefix} 💸 Queue rút {len(summary)} acc Đang Chơi "
            f"(>{threshold:,}, cách {delay}s/lệnh): {', '.join(summary)}",
            flush=True,
        )
    else:
        print(
            f"{log_prefix} ℹ️ Không có acc Đang Chơi nào số dư > {threshold:,} để xếp rút",
            flush=True,
        )
    return queued_names


def _cancel_pending_withdrawal(username: str, reason: str = ""):
    if username in pending_withdrawals:
        del pending_withdrawals[username]
        _sync_state_to_file()
    if reason:
        print(f"⚠️ [AutoWithdraw][{username}] Hủy pending: {reason}")


def _clear_pending_silent(username: str):
    if username in pending_withdrawals:
        del pending_withdrawals[username]
        _sync_state_to_file()


def _defer_pending_retry(username: str, delay_seconds: int, reason: str = "wait_minus11"):
    pending = pending_withdrawals.get(username)
    if not isinstance(pending, dict):
        return
    wait_seconds = max(1, int(delay_seconds))
    pending["status"] = "ready"
    pending["next_retry_at"] = time.time() + wait_seconds
    pending["reason"] = reason
    pending_withdrawals[username] = pending
    _sync_state_to_file()


def _defer_minus20_retry(username: str) -> int:
    """[-20]: giữ hàng chờ rút, thử lại sau 5 phút kể từ lúc gặp lỗi. Status ready nên vẫn khóa cược."""
    delay = WITHDRAW_MINUS20_RETRY_SECONDS
    _defer_pending_retry(username, delay, reason="wait_minus20")
    print(
        f"⏳ [AutoWithdraw][{username}] [-20] Đưa vào hàng chờ, rút lại sau {delay // 60} phút",
        flush=True,
    )
    return delay


def _set_required_bet(username: str, need_more: int):
    if need_more <= 0:
        return
    current_total = get_total_bet_for_user(username)
    required_bets[username] = current_total + need_more
    _sync_state_to_file()


def _clear_required_bet(username: str):
    if username in required_bets:
        del required_bets[username]
        _sync_state_to_file()


def _ensure_pending_worker_running():
    global pending_worker_thread
    if pending_worker_thread and pending_worker_thread.is_alive():
        return

    def _worker_loop():
        while True:
            try:
                _process_pending_withdrawals()
            except Exception as e:
                print(f"⚠️ [AutoWithdraw] Pending worker error: {e}")
            time.sleep(5)

    pending_worker_thread = threading.Thread(target=_worker_loop, daemon=True)
    pending_worker_thread.start()

# Load persisted queues and start worker if needed
_load_state_into_memory()
if pending_withdrawals:
    _ensure_pending_worker_running()


def _process_pending_withdrawals():
    if not pending_withdrawals:
        return
    if not _can_attempt_withdraw_now():
        return
    now_ts = time.time()

    # FIFO theo added_at
    candidates = sorted(
        pending_withdrawals.items(),
        key=lambda kv: kv[1].get("added_at", 0)
    )

    for username, pending in candidates:
        next_retry_at = pending.get("next_retry_at")
        if isinstance(next_retry_at, (int, float)) and next_retry_at > now_ts:
            continue

        # handle_won_session (hoặc vòng worker trước) đang gọi API — không hủy, chỉ skip
        status = pending.get("status") or "ready"
        if status == "inflight":
            continue
        if status != "ready":
            _cancel_pending_withdrawal(username, f"invalid pending status: {status}")
            continue

        period_block = period_bet_mode_blocks_withdraw(username)
        if period_block:
            _clear_pending_silent(username)
            print(
                f"⏸️ [AutoWithdraw][{username}] {period_block} (skip pending)",
                flush=True,
            )
            continue

        target_total_bet = required_bets.get(username)
        if isinstance(target_total_bet, int) and target_total_bet > 0:
            current_total = get_total_bet_for_user(username)
            if current_total < target_total_bet:
                _clear_pending_silent(username)
                print(
                    f"⏸️ [AutoWithdraw][{username}] Chưa đủ cược: {current_total:,}/{target_total_bet:,} (skip pending)",
                    flush=True,
                )
                continue
            _clear_required_bet(username)

        # Dùng user_lock + status inflight để tránh race rút 2 lần với handle_won_session
        if username not in processing_users:
            processing_users[username] = threading.Lock()
        user_lock = processing_users[username]
        if not user_lock.acquire(blocking=False):
            # handle_won_session đang xử lý user này → skip, chờ vòng sau
            continue

        amount: Optional[int] = None
        try:
            # Re-check: user có thể đã bị clear / claim bởi handle_won_session
            if username not in pending_withdrawals:
                continue
            pend = pending_withdrawals[username]
            if (pend.get("status") or "ready") != "ready":
                continue
            balance = _get_latest_balance(username)
            if balance is None:
                balance = pend.get("last_balance", 0)
            amount = pend.get("amount") or find_nearest_withdraw_amount(balance)
            if not amount:
                continue
            if not _set_pending_inflight(username):
                continue
        finally:
            # Không giữ user_lock trong lúc gọi API — tránh kẹt Late Night flush
            user_lock.release()

        if not amount:
            continue

        print(f"⏳ [AutoWithdraw][{username}] Pending -> Try rút {amount:,}đ")
        try:
            result = _withdraw_for_pending(username, amount)
        except Exception as e:
            with user_lock:
                _reset_pending_to_ready(username)
            print(f"⚠️ [AutoWithdraw][{username}] Pending withdraw exception: {e}", flush=True)
            continue

        if result.get("cooldown"):
            with user_lock:
                _reset_pending_to_ready(username)
            return

        response_data = result.get("response", {}) if isinstance(result, dict) else {}
        if not isinstance(response_data, dict):
            response_data = {}
        error_code = _parse_code(response_data.get("code"))
        full_message = response_data.get("message", "")

        if result.get("ok") or error_code in (0, 1):
            _clear_pending_silent(username)
            return

        if error_code == -10:
            combined_err_text = " ".join(
                [str(full_message or ""), str(result.get("error") or "")]
            )
            need_more = parse_required_bet_from_error(combined_err_text)
            if need_more:
                _set_required_bet(username, need_more)
            _clear_pending_silent(username)
            return

        if error_code == -14:
            _cancel_pending_withdrawal(username, "[-14] Số dư không đủ")
            return

        if error_code == -11 and _is_withdraw_chờ_thêm_message(full_message):
            delay = result.get("retry_after_seconds")
            if not isinstance(delay, int):
                delay = _parse_wait_seconds_from_withdraw_message(full_message) or 8
                delay += 2
            _defer_pending_retry(username, delay, reason="wait_minus11")
            continue

        if error_code == -20:
            _defer_minus20_retry(username)
            continue

        _cancel_pending_withdrawal(
            username,
            f"Code {error_code}" if error_code is not None else "Rút tiền thất bại",
        )
        return

# ================= WITHDRAW LOGIC =================

def _finalize_after_withdraw_api(
    username: str,
    balance: int,
    amount: int,
    result: dict,
) -> dict:
    """Cập nhật pending sau khi gọi API rút (hoặc cooldown); gọi trong user_lock."""
    if result.get("cooldown"):
        _mark_pending_ready(
            username,
            balance,
            reason="cooldown_wait",
        )
        print(
            f"⏳ [AutoWithdraw][{username}] Global cooldown {WITHDRAW_GLOBAL_COOLDOWN_SECONDS}s — đưa vào pending, sẽ thử lại",
            flush=True,
        )
        return {
            "ok": True,
            "withdrew": False,
            "pending": True,
            "message": "Global cooldown active, added to pending list",
        }
    response_data = result.get("response") or {}
    if not isinstance(response_data, dict):
        response_data = {}
    error_code = _parse_code(response_data.get("code"))
    full_message = response_data.get("message", "")
    if result.get("ok") or error_code in (0, 1):
        _clear_pending_silent(username)
        return {
            "ok": True,
            "withdrew": True,
            "amount": amount,
            "message": "Rút tiền thành công",
        }
    if error_code == -14:
        _cancel_pending_withdrawal(username, "[-14] Số dư không đủ")
        return {
            "ok": False,
            "withdrew": False,
            "error": "[-14] Số dư không đủ, hủy pending",
        }
    if error_code == -10:
        combined_err_text = " ".join(
            [str(full_message or ""), str(result.get("error") or "")]
        )
        need_more = parse_required_bet_from_error(combined_err_text)
        if need_more:
            _set_required_bet(username, need_more)
        _clear_pending_silent(username)
        return {
            "ok": False,
            "withdrew": False,
            "error": "[-10] Chưa đủ điều kiện rút, chờ đủ cược",
        }
    if error_code == -11 and _is_withdraw_chờ_thêm_message(full_message):
        delay = result.get("retry_after_seconds")
        if not isinstance(delay, int):
            delay = _parse_wait_seconds_from_withdraw_message(full_message) or 8
            delay += 2
        _defer_pending_retry(username, delay, reason="wait_minus11")
        return {
            "ok": True,
            "withdrew": False,
            "pending": True,
            "message": f"[-11 chờ thêm] Hẹn retry riêng sau {delay}s",
        }
    if error_code == -20:
        delay = _defer_minus20_retry(username)
        return {
            "ok": True,
            "withdrew": False,
            "pending": True,
            "message": f"[-20] Hẹn retry sau {delay}s",
        }

    err_msg = result.get("error", "")
    if err_msg:
        print(f"❌ [{username}] Rút tiền thất bại: {err_msg}", flush=True)
    _cancel_pending_withdrawal(
        username,
        f"Code {error_code}" if error_code is not None else "Rút tiền thất bại",
    )
    return {
        "ok": False,
        "withdrew": False,
        "error": result.get("error") or "Rút tiền thất bại",
    }


def handle_won_session_withdrawal(
    username: str, balance: int, *, late_night_flush: bool = False
) -> dict:
    config = load_config()
    user_group = get_user_group(username)
    threshold = get_withdraw_threshold(user_group)
    threshold_label = f"nhóm {user_group}"
    # Trong khung LATE_NIGHT_AUTO_WITHDRAW (ENABLED + START–END): ưu tiên MIN_BALANCE, không dùng ngưỡng V1/V2.
    if _is_late_night_auto_withdraw_window(config):
        threshold = _late_night_min_balance(config)
        threshold_label = "LATE_NIGHT MIN_BALANCE"

    # Chỉ cần số dư > ngưỡng (theo khung giờ: Late Night hoặc nhóm).
    # 1. Check balance threshold
    if balance <= threshold:
        return {
            "ok": True,
            "withdrew": False,
            "message": f"Balance {balance:,} <= threshold {threshold:,} ({threshold_label}), skip"
        }

    # 1b. Chế độ cược tuần/tháng: chưa đạt THRESHOLD → không auto-rút
    period_block = period_bet_mode_blocks_withdraw(username, config)
    if period_block:
        _clear_pending_silent(username)
        print(f"⏸️ [AutoWithdraw][{username}] {period_block}", flush=True)
        return {
            "ok": True,
            "withdrew": False,
            "message": period_block,
        }

    target_total_bet = required_bets.get(username)
    if isinstance(target_total_bet, int) and target_total_bet > 0:
        current_total = get_total_bet_for_user(username)
        if current_total < target_total_bet:
            _clear_pending_silent(username)
            return {
                "ok": True,
                "withdrew": False,
                "message": (
                    f"Chưa đủ tổng cược: {current_total:,}/{target_total_bet:,}, "
                    "đợi đủ cược rồi mới rút"
                ),
            }
        _clear_required_bet(username)

    if username not in processing_users:
        processing_users[username] = threading.Lock()
    user_lock = processing_users[username]

    with user_lock:
        withdraw_amount = find_nearest_withdraw_amount(balance)
        if not withdraw_amount:
            return {
                "ok": True,
                "withdrew": False,
                "message": f"Balance {balance:,} too high (> 2M)",
            }

        if username not in pending_withdrawals:
            marked = _mark_pending_ready(
                username,
                balance,
                reason="balance_ready",
            )
            if marked is None:
                return {
                    "ok": True,
                    "withdrew": False,
                    "message": f"Balance {balance:,} không khớp thang rút",
                }

        if username not in pending_withdrawals:
            return {
                "ok": False,
                "withdrew": False,
                "error": "Mất trạng thái pending sau khi đánh dấu",
            }

        pending = pending_withdrawals[username]
        status = pending.get("status") or "ready"
        if status == "inflight":
            # Pending worker (hoặc thread khác) đang rút — không gọi API lần 2
            return {
                "ok": True,
                "withdrew": False,
                "pending": True,
                "message": "Đang có lệnh rút đang chạy (inflight)",
            }
        if status != "ready":
            _cancel_pending_withdrawal(username, f"invalid pending status: {status}")
            return {
                "ok": True,
                "withdrew": False,
                "message": "Pending status không hợp lệ, đã hủy",
            }

        next_retry_at = pending.get("next_retry_at")
        if isinstance(next_retry_at, (int, float)) and next_retry_at > time.time():
            remain = max(1, int(next_retry_at - time.time()))
            return {
                "ok": True,
                "withdrew": False,
                "pending": True,
                "message": f"Đang trong hàng chờ rút, còn ~{remain}s",
            }

        amount = pending.get("amount") or find_nearest_withdraw_amount(balance)
        if not amount:
            return {
                "ok": False,
                "withdrew": False,
                "error": f"Balance {balance:,} quá cao hoặc quá thấp",
            }

        # Claim trước khi nhả lock — pending worker sẽ skip status inflight
        if not _set_pending_inflight(username):
            return {
                "ok": True,
                "withdrew": False,
                "pending": True,
                "message": "Không claim được pending (đã có thread khác rút)",
            }

        if late_night_flush:
            print(
                f"💰 [AutoWithdraw][LateNight][{username}] Gửi lệnh rút {amount:,}đ (số dư {balance:,})",
                flush=True,
            )
        else:
            print(f"💰 [{username}] Try rút {amount:,}đ (balance: {balance:,})", flush=True)

    try:
        result = _withdraw_with_global_cooldown(
            username, amount, bypass_global_cooldown=late_night_flush
        )
    except Exception as e:
        with user_lock:
            _reset_pending_to_ready(username)
        return {
            "ok": False,
            "withdrew": False,
            "error": f"Exception when calling withdraw: {e}",
        }

    with user_lock:
        return _finalize_after_withdraw_api(username, balance, amount, result)


# ================= ENTRY POINT (called from ws_events.py) =================

def handle_won_session_auto_withdraw(username: str, balance: int, session_id: Any = None):
    """
    Entry point từ ws_events.py.
    QUAN TRỌNG: Chạy trong thread riêng để không block event loop async

    Khung LATE_NIGHT (mặc định 23:55–24:00 giờ Asia/Ho_Chi_Minh, bật trong
    config LATE_NIGHT_AUTO_WITHDRAW.ENABLED): chỉ rút nếu balance > MIN_BALANCE;
    gom theo session_id, sau debounce chọn đúng
    1 user (balance cao nhất) rồi gọi handle_won_session_withdrawal.
    """
    def _run_in_thread():
        try:
            bal = int(balance) if balance is not None else 0
        except (TypeError, ValueError):
            bal = 0

        config = load_config()
        if _is_late_night_auto_withdraw_window(config):
            if bal <= _late_night_min_balance(config):
                return
            sk = _late_night_session_key(session_id)
            if sk == "_unknown":
                print(
                    "⚠️ [AutoWithdraw][LateNight] Thiếu session_id — không gom phiên, rút như bình thường",
                    flush=True,
                )
                try:
                    result = handle_won_session_withdrawal(username, bal)
                    if result.get("pending"):
                        pass
                    elif not result.get("ok"):
                        print(f"⚠️ [AutoWithdraw][{username}] Error: {result.get('error')}")
                except Exception as e:
                    print(f"❌ [AutoWithdraw][{username}] Exception: {e}")
                    import traceback

                    traceback.print_exc()
                return

            with _late_night_lock:
                if sk in _late_night_consumed:
                    return
                m = _late_night_buffer.setdefault(sk, {})
                prev = m.get(username, 0)
                if bal > prev:
                    m[username] = bal
            _schedule_late_night_flush(sk)
            return

        # Ngày thường
        try:
            result = handle_won_session_withdrawal(username, bal)

            if result.get("pending"):
                pass
            elif not result.get("ok"):
                print(f"⚠️ [AutoWithdraw][{username}] Error: {result.get('error')}")

        except Exception as e:
            print(f"❌ [AutoWithdraw][{username}] Exception: {e}")
            import traceback

            traceback.print_exc()

    thread = threading.Thread(target=_run_in_thread, daemon=True)
    thread.start()


# ================= TEST SCRIPT =================


