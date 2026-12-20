# -*- coding: utf-8 -*-
"""
Đặt lại auto_bet hàng ngày (giờ VN): daily_bet_cap_vnd, min_jackpot_vnd,
jackpot_side_step_vnd, side_total_low_vnd, max_bet_per_user_vnd,
assign_strategy, và bật auto_bet.enabled (mặc định true dù đang false).

Mặc định: 00:02 → cap 895000, min_jackpot 2 tỷ, jackpot_side_step 300tr,
side_total_low 50k, max_bet_per_user 50k, assign_strategy 1. Trong ngày có
thể nâng cap/ngưỡng hũ (vd raise 2.695tr); sau nửa đêm scheduler kéo về lại.

Ép nạp play (300k/500k) không còn ghi config — cứng theo daily_bet_cap_vnd.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from xoso66_config_util import load_config, save_user_config_value
from xoso66_paths import cms_game_data_dir
from xoso66_shutdown import stopping
from xoso66_time_util import now_vn, today_vn_str

_RUN_LOCK = threading.Lock()
_HOLD_LOG_LOCK = threading.Lock()
_HOLD_LOG_DAY = ""
_STATE_FILE = Path(cms_game_data_dir()) / "daily_bet_cap_reset_state.json"
_CAP_PATH = ("auto_bet", "daily_bet_cap_vnd")
_MIN_JP_PATH = ("auto_bet", "min_jackpot_vnd")
_JP_STEP_PATH = ("auto_bet", "jackpot_side_step_vnd")
_SIDE_LOW_PATH = ("auto_bet", "side_total_low_vnd")
_MAX_BET_PER_USER_PATH = ("auto_bet", "max_bet_per_user_vnd")
_ASSIGN_STRATEGY_PATH = ("auto_bet", "assign_strategy")
_ENABLED_PATH = ("auto_bet", "enabled")


def _cfg() -> dict[str, Any]:
    raw = load_config().get("daily_bet_cap_reset")
    return raw if isinstance(raw, dict) else {}


def daily_bet_cap_reset_enabled() -> bool:
    return bool(_cfg().get("enabled", True))


def _schedule_hour() -> int:
    return int(_cfg().get("hour", 0))


def _schedule_minute() -> int:
    return int(_cfg().get("minute", 5))


def _target_cap_vnd() -> int:
    return int(_cfg().get("value_vnd", 895_000))


def _target_min_jackpot_vnd() -> int:
    return int(_cfg().get("min_jackpot_vnd", 2_000_000_000))


def _target_side_total_low_vnd() -> int:
    return int(_cfg().get("side_total_low_vnd", 50_000))


def _target_jackpot_side_step_vnd() -> int:
    return int(_cfg().get("jackpot_side_step_vnd", 300_000_000))


def _target_max_bet_per_user_vnd() -> int:
    return int(_cfg().get("max_bet_per_user_vnd", 50_000))


def _target_auto_bet_enabled() -> bool:
    return bool(_cfg().get("auto_bet_enabled", True))


def _target_assign_strategy() -> int:
    return int(_cfg().get("assign_strategy", 1))


def _worker_tick_sec() -> float:
    return float(_cfg().get("worker_tick_sec", 30))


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


def reset_ran_today_vn() -> bool:
    day = today_vn_str()
    st = _load_state()
    return str(st.get("vn_day") or "") == day and bool(st.get("reset_ran"))


def auto_deposit_waiting_daily_cap_reset() -> bool:
    """
    True từ 00:00 VN đến khi daily_bet_cap_reset chạy xong hôm nay.
    Sang ngày mới nạp ngày = 0, cap còn mốc hôm qua (thường cao, tong_nap_hien_tai lớn)
    → chặn nạp đến khi cap được kéo về mốc reset.
    Tắt nếu daily_bet_cap_reset.enabled=false.
    """
    if not daily_bet_cap_reset_enabled():
        return False
    return not reset_ran_today_vn()


def maybe_log_auto_deposit_hold() -> None:
    """In 1 lần/ngày khi đang chặn nạp chờ đổi cap."""
    global _HOLD_LOG_DAY
    if not auto_deposit_waiting_daily_cap_reset():
        return
    day = today_vn_str()
    with _HOLD_LOG_LOCK:
        if _HOLD_LOG_DAY == day:
            return
        _HOLD_LOG_DAY = day
    print(
        f"[AUTO-DEPOSIT] Tạm dừng nạp từ 00:00 đến khi đổi cap "
        f"({_schedule_hour():02d}:{_schedule_minute():02d} VN / reset xong)",
        flush=True,
    )


def _mark_reset_done(
    cap_vnd: int,
    *,
    min_jackpot_vnd: int,
    jackpot_side_step_vnd: int,
    side_total_low_vnd: int,
    max_bet_per_user_vnd: int,
    assign_strategy: int,
) -> None:
    from datetime import datetime, timezone

    _save_state(
        {
            "vn_day": today_vn_str(),
            "reset_ran": True,
            "cap_vnd": int(cap_vnd),
            "min_jackpot_vnd": int(min_jackpot_vnd),
            "jackpot_side_step_vnd": int(jackpot_side_step_vnd),
            "side_total_low_vnd": int(side_total_low_vnd),
            "max_bet_per_user_vnd": int(max_bet_per_user_vnd),
            "assign_strategy": int(assign_strategy),
            "done_at": datetime.now(timezone.utc).isoformat(),
        }
    )


def _auto_bet_int(ab: dict[str, Any] | None, key: str) -> int | None:
    if not isinstance(ab, dict) or ab.get(key) is None:
        return None
    try:
        return int(ab.get(key))
    except (TypeError, ValueError):
        return None


def _auto_bet_at_daily_targets(ab: dict[str, Any] | None) -> bool:
    targets = (
        ("daily_bet_cap_vnd", _target_cap_vnd()),
        ("min_jackpot_vnd", _target_min_jackpot_vnd()),
        ("jackpot_side_step_vnd", _target_jackpot_side_step_vnd()),
        ("side_total_low_vnd", _target_side_total_low_vnd()),
        ("max_bet_per_user_vnd", _target_max_bet_per_user_vnd()),
        ("assign_strategy", _target_assign_strategy()),
    )
    for key, target in targets:
        prev = _auto_bet_int(ab, key)
        if prev is None or prev != target:
            return False
    if _target_auto_bet_enabled():
        if not isinstance(ab, dict) or not bool(ab.get("enabled")):
            return False
    return True


def _due_for_daily_reset() -> bool:
    if reset_ran_today_vn():
        return False
    now = now_vn()
    target = now.replace(
        hour=_schedule_hour(),
        minute=_schedule_minute(),
        second=0,
        microsecond=0,
    )
    return now >= target


def run_daily_bet_cap_reset(*, reason: str = "scheduled") -> bool:
    """Ghi cap / min_jackpot / side_total_low về mốc daily_bet_cap_reset. False nếu đã chạy hôm nay / busy / lỗi ghi."""
    if not _RUN_LOCK.acquire(blocking=False):
        print("[CAP-RESET] Đang chạy reset khác — bỏ qua", flush=True)
        return False
    try:
        if reset_ran_today_vn():
            return False
        cap = _target_cap_vnd()
        min_jp = _target_min_jackpot_vnd()
        jp_step = _target_jackpot_side_step_vnd()
        side_low = _target_side_total_low_vnd()
        max_bet = _target_max_bet_per_user_vnd()
        assign_s = _target_assign_strategy()
        ab = load_config().get("auto_bet")
        ab_dict = ab if isinstance(ab, dict) else None
        if _auto_bet_at_daily_targets(ab_dict):
            _mark_reset_done(
                cap,
                min_jackpot_vnd=min_jp,
                jackpot_side_step_vnd=jp_step,
                side_total_low_vnd=side_low,
                max_bet_per_user_vnd=max_bet,
                assign_strategy=assign_s,
            )
            print(
                f"[CAP-RESET] Cap/min_jackpot/jackpot_side_step/side_total_low/"
                f"max_bet_per_user/assign_strategy đã đúng mốc — đánh dấu đã reset ({reason})",
                flush=True,
            )
            print("[CAP-RESET] Đã đổi cap — auto nạp được phép chạy lại", flush=True)
            return True
        writes: list[tuple[tuple[str, ...], int, int | None]] = [
            (_CAP_PATH, cap, _auto_bet_int(ab_dict, "daily_bet_cap_vnd")),
            (_MIN_JP_PATH, min_jp, _auto_bet_int(ab_dict, "min_jackpot_vnd")),
            (_JP_STEP_PATH, jp_step, _auto_bet_int(ab_dict, "jackpot_side_step_vnd")),
            (_SIDE_LOW_PATH, side_low, _auto_bet_int(ab_dict, "side_total_low_vnd")),
            (_MAX_BET_PER_USER_PATH, max_bet, _auto_bet_int(ab_dict, "max_bet_per_user_vnd")),
            (_ASSIGN_STRATEGY_PATH, assign_s, _auto_bet_int(ab_dict, "assign_strategy")),
        ]
        changed: list[str] = []
        for path, target, prev in writes:
            if prev is not None and prev == target:
                continue
            if not save_user_config_value(path, target):
                label = ".".join(path)
                print(
                    f"[CAP-RESET] Không ghi được {label}={target:,}",
                    flush=True,
                )
                return False
            prev_s = f"{prev:,}" if prev is not None else "?"
            changed.append(f"{path[-1]} {prev_s} → {target:,}")
        if _target_auto_bet_enabled():
            prev_on = bool(ab_dict.get("enabled")) if isinstance(ab_dict, dict) else False
            if not prev_on:
                if not save_user_config_value(_ENABLED_PATH, True):
                    print("[CAP-RESET] Không ghi được auto_bet.enabled=true", flush=True)
                    return False
                changed.append("enabled false → true")
        # Cap vừa đổi (hoặc đã đúng mốc nhưng A lệch) → kéo A theo B/C.
        try:
            from xoso66_ws_pool import sync_tong_nap_hien_tai_after_cap_change

            ab_live = ab_dict if isinstance(ab_dict, dict) else {}
            pf = sync_tong_nap_hien_tai_after_cap_change(
                ab_live, load_config(), cap
            )
            if pf:
                changed.append(pf)
        except Exception as e:
            print(f"[CAP-RESET] Sync tong_nap_hien_tai: {e}", flush=True)
        _mark_reset_done(
            cap,
            min_jackpot_vnd=min_jp,
            jackpot_side_step_vnd=jp_step,
            side_total_low_vnd=side_low,
            max_bet_per_user_vnd=max_bet,
            assign_strategy=assign_s,
        )
        if changed:
            print(
                f"[CAP-RESET] {', '.join(changed)} ({reason})",
                flush=True,
            )
        print("[CAP-RESET] Đã đổi cap — auto nạp được phép chạy lại", flush=True)
        return True
    except Exception as e:
        print(f"[CAP-RESET] Lỗi: {e}", flush=True)
        return False
    finally:
        _RUN_LOCK.release()


def worker_daily_bet_cap_reset_loop(*, quiet: bool = False) -> None:
    if not daily_bet_cap_reset_enabled():
        return
    tick = _worker_tick_sec()
    if not quiet:
        print(
            f"[CAP-RESET] Worker: {_schedule_hour():02d}:{_schedule_minute():02d} "
            f"giờ VN → cap={_target_cap_vnd():,}, "
            f"min_jackpot={_target_min_jackpot_vnd():,}, "
            f"jackpot_side_step={_target_jackpot_side_step_vnd():,}, "
            f"side_total_low={_target_side_total_low_vnd():,}, "
            f"max_bet_per_user={_target_max_bet_per_user_vnd():,}, "
            f"assign_strategy={_target_assign_strategy()}"
            + (
                ", auto_bet.enabled=true"
                if _target_auto_bet_enabled()
                else ""
            ),
            flush=True,
        )
    while not stopping():
        try:
            if _due_for_daily_reset():
                run_daily_bet_cap_reset(
                    reason=f"{_schedule_hour():02d}:{_schedule_minute():02d} VN"
                )
        except Exception as e:
            if not stopping():
                print(f"[CAP-RESET] Lỗi vòng quét: {e}", flush=True)
        for _ in range(max(1, int(tick))):
            if stopping():
                break
            time.sleep(1)
    print("[CAP-RESET] Worker đã dừng.", flush=True)


def start_daily_bet_cap_reset_thread(*, quiet: bool = False) -> threading.Thread | None:
    if not daily_bet_cap_reset_enabled():
        return None
    t = threading.Thread(
        target=worker_daily_bet_cap_reset_loop,
        kwargs={"quiet": quiet},
        daemon=False,
        name="xoso66-cap-reset",
    )
    t.start()
    return t
