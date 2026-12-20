#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XOSO66 — entry point (một file chạy tất cả, giống LC79 main.py).

  cd xoso66_standalone
  python main.py

Khởi động:
  - Startup checks: balance + token mọi acc «Đang Chơi» (xoso66_startup_checks.py)
  - SQLite CMS (Documents/CMS/game_data/xoso66.db)
  - CMS API Node (QuanLyChrome) hoặc FastAPI backup (:8799)
  - Worker nền (session health) + WS mini-game (game_worker_enabled)

CMS gọi API tại http://<api_host>:<api_port>  (mặc định 0.0.0.0:8799)
Header: X-API-Key: <api_key>
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import threading

if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
import time
from pathlib import Path

# Đảm bảo import module trong cùng thư mục
_ROOT = Path(__file__).resolve().parent
os.chdir(_ROOT)
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from xoso66_paths import apply_default_env

apply_default_env()
os.environ.setdefault("PYTHONUNBUFFERED", "1")
from xoso66_config_util import configure_stdio_utf8

configure_stdio_utf8()

from xoso66_accounts_db import init_db, list_accounts
from xoso66_config_util import load_config, main_progress, startup_quiet
from xoso66_shutdown import request_stop, stopping

_SHUTDOWN_JOIN_SEC = float(os.environ.get("XOSO66_SHUTDOWN_JOIN_SEC", "20"))

# Trạng thái acc được worker session quét
_ACTIVE_STATUSES = frozenset(
    {
        "active",
        "registered",
        "fund_password_ok",
        "bank_linked",
        "migrated",
        "new",
    }
)

_bg_threads: list[threading.Thread] = []
_ws_worker_thread: threading.Thread | None = None
_ws_worker_lock = threading.Lock()


def _cfg_workers() -> dict:
    cfg = load_config()
    w = cfg.get("workers")
    return w if isinstance(w, dict) else {}


def _track_thread(t: threading.Thread) -> threading.Thread:
    _bg_threads.append(t)
    return t


def run_api_thread(host: str, port: int, *, quiet: bool = False) -> None:
    from xoso66_api import run_api_server

    if not quiet:
        ui_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        print(f"[API] XOSO66 http://{host}:{port}", flush=True)
        print(f"[API] Giao diện: http://{ui_host}:{port}/  (không cần CMS server.js)", flush=True)
        print("[API] Docs: /docs  |  Health: /api/health", flush=True)
    run_api_server(host, port)


def worker_session_health(interval_sec: int, *, quiet: bool = False) -> None:
    """Định kỳ probe session — chỉ ensure_session khi yếu và không bị CF rate limit."""
    from xoso66_accounts_db import username_for_log
    from xoso66_cf import CfRateLimitError, cf_rate_limit_remaining, is_cf_rate_limited
    from xoso66_proxy import resolve_proxy
    from xoso66_session import ensure_session, load_sessions, session_health

    ensure_cooldown = int(os.environ.get("XOSO66_WORKER_ENSURE_COOLDOWN_SEC", "600"))
    last_ensure: dict[str, float] = {}

    if not quiet:
        print(f"[WORKER] Session health mỗi {interval_sec}s", flush=True)
    while not stopping():
        try:
            rows = list_accounts()
            for row in rows:
                if stopping():
                    break
                st = str(row.get("status") or "")
                if st and st not in _ACTIVE_STATUSES:
                    continue
                aid = str(row.get("id") or "")
                if not aid:
                    continue
                if not resolve_proxy(row):
                    continue
                try:
                    accounts = load_sessions()
                    acc = accounts.get(aid)
                    if not acc:
                        continue
                    acc.setdefault("id", aid)

                    if is_cf_rate_limited(acc):
                        rem = int(cf_rate_limit_remaining(acc))
                        if not quiet:
                            print(
                                f"[WORKER] {username_for_log(aid)}: CF rate limit — bỏ qua ~{rem}s",
                                flush=True,
                            )
                        continue

                    h = session_health(acc)
                    if h.get("ok"):
                        continue

                    since = time.time() - last_ensure.get(aid, 0.0)
                    if since < ensure_cooldown:
                        if not quiet:
                            print(
                                f"[WORKER] {username_for_log(aid)} session yếu — "
                                f"chờ cooldown ensure ({int(ensure_cooldown - since)}s)",
                                flush=True,
                            )
                        continue

                    last_ensure[aid] = time.time()
                    acc = ensure_session(aid)
                    h = session_health(acc)
                    if not h.get("ok"):
                        print(f"[WORKER] {username_for_log(aid)} session yếu: {h}", flush=True)
                except CfRateLimitError as e:
                    if not stopping():
                        print(f"[WORKER] {username_for_log(aid)}: {e}", flush=True)
                except Exception as e:
                    from xoso66_proxy import maybe_report_proxy_dead_from_exception, resolve_proxy

                    maybe_report_proxy_dead_from_exception(
                        aid,
                        e,
                        proxy_str=resolve_proxy(row),
                        source="session health",
                    )
                    if not stopping():
                        print(f"[WORKER] {username_for_log(aid)}: {e}", flush=True)
        except Exception as e:
            if not stopping():
                print(f"[WORKER] Lỗi vòng quét: {e}", flush=True)
        for _ in range(max(1, interval_sec)):
            if stopping():
                break
            time.sleep(1)
    print("[WORKER] Session health đã dừng.", flush=True)


def worker_auto_bet() -> threading.Thread | None:
    """Luồng auto-bet: luôn chạy khi có WS — enabled=false vẫn giữ handler."""
    cfg = load_config()
    if not cfg.get("game_worker_enabled"):
        ab = cfg.get("auto_bet")
        if isinstance(ab, dict) and ab.get("enabled"):
            print(
                "[AUTO-BET] Bật auto_bet nhưng game_worker_enabled=false — "
                "cần WS worker để nhận phiên.",
                flush=True,
            )
        return None
    from xoso66_auto_bet import start_auto_bet_thread

    ab = cfg.get("auto_bet") if isinstance(cfg.get("auto_bet"), dict) else {}
    if ab.get("enabled"):
        if ab.get("assign_bets_enabled"):
            print(
                "[AUTO-BET] Worker: chọn game theo hũ + chia cược khi BẮT ĐẦU PHIÊN.",
                flush=True,
            )
        else:
            print(
                "[AUTO-BET] Worker: đọc hũ → chọn game → chờ BẮT ĐẦU PHIÊN "
                "(chưa chia cược).",
                flush=True,
            )
    else:
        print(
            "[AUTO-BET] TẮT — đổi auto_bet.enabled=true trên config, "
            "phiên sau sẽ cược (không cần restart).",
            flush=True,
        )
    return start_auto_bet_thread()


def _ws_worker_target() -> None:
    """Luồng WS 24/7 — pool + listen; crash được xử lý trong run_ws_worker_blocking."""
    from xoso66_accounts_db import usernames_for_log
    from xoso66_config_util import main_progress
    from xoso66_minigame_ws import WS_HOST, _resolve_ws_tcp_host
    from xoso66_minigame_ws_worker import run_ws_worker_blocking
    from xoso66_shutdown import sleep_interruptible, stopping
    from xoso66_ws_pool import prepare_ws_pool

    ws_tcp_host = _resolve_ws_tcp_host()
    print(
        f"[GAME] WS TCP target: {ws_tcp_host}:443 "
        f"(URI/SNI: {WS_HOST})",
        flush=True,
    )
    while not stopping():
        try:
            cfg = load_config()
            account_ids = prepare_ws_pool(cfg)
            preview = ", ".join(usernames_for_log(account_ids[:5]))
            suffix = "…" if len(account_ids) > 5 else ""
            main_progress(
                f"[GAME] WS worker: đang kết nối {len(account_ids)} nick "
                f"({preview}{suffix})"
            )
            run_ws_worker_blocking(
                account_ids,
                ws_count=len(account_ids),
                refresh_before_connect=True,
            )
            break
        except KeyboardInterrupt:
            break
        except Exception as e:
            if stopping():
                break
            print(f"[GAME] WS worker lỗi (prepare): {e}", flush=True)
            if not sleep_interruptible(10):
                break


def _spawn_ws_worker_thread() -> threading.Thread:
    global _ws_worker_thread
    t = threading.Thread(
        target=_ws_worker_target,
        name="xoso66-ws-prepare",
        daemon=False,
    )
    t.start()
    with _ws_worker_lock:
        _ws_worker_thread = t
    return t


def _watchdog_ws_worker(cfg: dict) -> None:
    """Main loop: phát hiện luồng WS chết → mở lại (lớp phòng thủ cuối)."""
    global _ws_worker_thread
    if not cfg.get("game_worker_enabled") or stopping():
        return
    with _ws_worker_lock:
        t = _ws_worker_thread
        if t is not None and t.is_alive():
            return
        if t is not None:
            print(
                "[GAME] WS worker thread chết — watchdog mở lại",
                flush=True,
            )
        t = _spawn_ws_worker_thread()
        _track_thread(t)


def worker_minigame_ws() -> threading.Thread | None:
    """N acc balance cao + Đang Chơi → WS: hũ + BẮT ĐẦU PHIÊN + KẾT QUẢ."""
    cfg = load_config()
    if not cfg.get("game_worker_enabled"):
        return None
    from xoso66_config_util import main_progress, startup_quiet

    if not startup_quiet(cfg):
        print(
            "[GAME] WS worker: mọi acc «Đang Chơi» (có proxy) — "
            "jackpot + BẮT ĐẦU PHIÊN + kết quả; thêm nick thiếu ở phiên mới",
            flush=True,
        )
        print(
            "[GAME] WS tự phục hồi khi crash — watchdog main kiểm tra định kỳ",
            flush=True,
        )
    else:
        main_progress("[GAME] Chuẩn bị WS «Đang Chơi» trên luồng nền…")

    t = _spawn_ws_worker_thread()
    return t


_shutdown_done = False


def _confirm_stop() -> bool:
    """
    Hỏi Y/N trước khi dừng — tránh Ctrl+C nhầm.
    Ctrl+C lần 2 trong lúc hỏi → coi như Y.

    Windows: sau Ctrl+C, ``input()`` hay đọc newline thừa trong buffer console
    → trả về rỗng ngay → bị hủy dừng (log «Đã hủy dừng» sau vài ms).
    Dùng ``msvcrt.getwch`` + xả buffer để chờ phím thật.
    """
    print("\n[MAIN] Dừng chương trình? [Y/N]: ", end="", flush=True)
    try:
        if (
            sys.platform == "win32"
            and getattr(sys.stdin, "isatty", lambda: False)()
        ):
            import msvcrt

            # Xả phím/newline còn lại sau Ctrl+C.
            while msvcrt.kbhit():
                msvcrt.getwch()
            while True:
                ch = msvcrt.getwch()
                # Phím đặc biệt (mũi tên…): prefix + 1 byte — bỏ qua.
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    continue
                if ch == "\x03":  # Ctrl+C
                    print("", flush=True)
                    print("[MAIN] Ctrl+C lần 2 — xác nhận dừng.", flush=True)
                    return True
                if ch in ("\r", "\n"):
                    print("", flush=True)
                    return False
                print(ch, flush=True)
                return ch.strip().lower() in ("y",)

        ans = input().strip().lower()
    except EOFError:
        # Không có stdin (chạy nền) → dừng luôn.
        print("Y (no-tty)", flush=True)
        return True
    except KeyboardInterrupt:
        print("", flush=True)
        print("[MAIN] Ctrl+C lần 2 — xác nhận dừng.", flush=True)
        return True
    return ans in ("y", "yes")


def _graceful_shutdown() -> None:
    global _shutdown_done
    if _shutdown_done:
        return
    _shutdown_done = True

    if not stopping():
        print("\n[MAIN] Đang dừng WS + API + workers...", flush=True)
        request_stop()
    else:
        print("\n[MAIN] Đang chờ workers thoát...", flush=True)

    alive = [t for t in _bg_threads if t.is_alive()]
    if not alive:
        print("[MAIN] Đã dừng.", flush=True)
        if stopping():
            os._exit(130)
        return

    deadline = time.time() + _SHUTDOWN_JOIN_SEC
    for t in alive:
        remain = max(0.1, deadline - time.time())
        t.join(timeout=remain)
        if t.is_alive():
            if t.daemon:
                print(
                    f"[MAIN] {t.name} daemon — bỏ chờ (process thoát)",
                    flush=True,
                )
            else:
                print(
                    f"[MAIN] {t.name} chưa thoát sau {_SHUTDOWN_JOIN_SEC:.0f}s",
                    flush=True,
                )
        else:
            print(f"[MAIN] {t.name} đã dừng.", flush=True)

    stubborn = [t for t in _bg_threads if t.is_alive() and not t.daemon]
    if stubborn:
        names = ", ".join(t.name for t in stubborn)
        print(f"[MAIN] Thoát ngay — thread còn sống: {names}", flush=True)
        os._exit(130)

    print("[MAIN] Đã dừng.", flush=True)
    if stopping():
        os._exit(130)


def main() -> int:
    cfg = load_config()
    init_db()

    from xoso66_accounts_db import DB_PATH

    main_progress("=" * 60)
    main_progress("XOSO66 — khởi động (main.py)")
    main_progress(f"  DB: {DB_PATH}")
    main_progress(f"  Config: {os.environ.get('XOSO66_CONFIG', 'xoso66_config.json')}")
    main_progress("=" * 60)

    host = str(os.environ.get("XOSO66_API_HOST") or cfg.get("api_host") or "0.0.0.0")
    port = int(os.environ.get("XOSO66_API_PORT") or cfg.get("api_port") or 8799)
    workers = _cfg_workers()

    def _sig_handler(signum: int, _frame: object) -> None:
        # SIGTERM (taskkill / dừng service): dừng ngay, không hỏi.
        # SIGINT (Ctrl+C): chỉ ngắt main — main sẽ hỏi Y/N trước request_stop.
        if signum == getattr(signal, "SIGTERM", -1):
            request_stop()
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _sig_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _sig_handler)

    quiet = startup_quiet(cfg)

    if cfg.get("game_worker_enabled") and not str(
        os.environ.get("XOSO66_SKIP_WS_PRIME", "")
    ).strip() in ("1", "true", "yes"):
        from xoso66_ws_pool import prime_ws_pool_selection, sync_exhausted_dang_choi_to_du_ngay

        main_progress("[MAIN] Chuẩn bị pool WS «Đang Chơi»…")
        try:
            sync_exhausted_dang_choi_to_du_ngay(cfg)
            prime_ws_pool_selection(cfg)
        except Exception as e:
            print(f"[MAIN] Chưa chọn được pool WS: {e}", flush=True)

    from xoso66_runtime_status import log_startup_services

    log_startup_services(cfg)

    api_thread = _track_thread(
        threading.Thread(
            target=run_api_thread,
            args=(host, port),
            kwargs={"quiet": quiet},
            daemon=False,
            name="xoso66-api",
        )
    )
    api_thread.start()
    time.sleep(0.8)

    scfg = cfg.get("startup_checks") if isinstance(cfg.get("startup_checks"), dict) else {}
    from xoso66_config_util import startup_async_enabled

    startup_async = startup_async_enabled(cfg)

    def _run_startup_checks() -> None:
        from xoso66_startup_checks import run_startup_checks_for_playing_accounts

        run_startup_checks_for_playing_accounts(cfg)

    try:
        if startup_async:
            threading.Thread(
                target=_run_startup_checks,
                daemon=True,
                name="xoso66-startup-checks",
            ).start()
            if not quiet:
                print(
                    "[STARTUP] Kiểm tra balance + token «Đang Chơi» chạy nền (API đã lên).",
                    flush=True,
                )
        else:
            main_progress(
                "[STARTUP] Kiểm tra balance + token «Đang Chơi» "
                "(API đã lên, chờ xong rồi mở worker)…"
            )
            _run_startup_checks()
    except KeyboardInterrupt:
        print("\n[MAIN] Hủy trong startup checks.", flush=True)
        return 130

    ad = cfg.get("auto_deposit")
    if isinstance(ad, dict) and ad.get("enabled"):
        from xoso66_auto_deposit import start_handler_thread

        dep_t = start_handler_thread()
        if dep_t is not None:
            _track_thread(dep_t)
            amt = int(ad.get("amount_vnd") or 100_000)
            port = int(ad.get("handler_port") or 5000)
            cb = str(ad.get("callback_url") or f"http://127.0.0.1:{port}/callback")
            from xoso66_auto_deposit import handler_connect_base

            if not quiet:
                print(
                    f"[AUTO-DEPOSIT] Bật — {amt:,}đ/lệnh | handler {handler_connect_base()} "
                    f"(bind :{port}) | poll {ad.get('poll_interval_sec', 10)}s × "
                    f"{ad.get('poll_max_attempts', 100)}",
                    flush=True,
                )
                tp_url = str(ad.get("third_party_url") or "")
                if tp_url:
                    print(f"[AUTO-DEPOSIT] Bên thứ 3: {tp_url}", flush=True)
                print(f"[AUTO-DEPOSIT] Callback (bên thứ 3 gọi về): {cb}", flush=True)
        time.sleep(0.5)
    elif not quiet:
        print("[AUTO-DEPOSIT] TẮT (auto_deposit.enabled=false)", flush=True)

    amr = cfg.get("auto_mission_reward")
    if isinstance(amr, dict) and amr.get("enabled"):
        from xoso66_auto_mission_reward import start_auto_mission_reward_thread

        amr_t = start_auto_mission_reward_thread(quiet=quiet)
        if amr_t is not None:
            _track_thread(amr_t)
    elif not quiet:
        print("[AUTO-MISSION] TẮT (auto_mission_reward.enabled=false)", flush=True)

    br = cfg.get("balance_reconcile")
    if isinstance(br, dict) and br.get("enabled", True):
        from xoso66_balance_reconcile import start_balance_reconcile_thread

        br_t = start_balance_reconcile_thread(quiet=quiet)
        if br_t is not None:
            _track_thread(br_t)
    elif not quiet:
        print("[BALANCE-RECONCILE] TẮT (balance_reconcile.enabled=false)", flush=True)

    ppc = cfg.get("payment_pending_check")
    if not isinstance(ppc, dict) or ppc.get("enabled", True):
        from xoso66_payment_pending_check import start_payment_pending_check_thread

        ppc_t = start_payment_pending_check_thread(quiet=quiet)
        if ppc_t is not None:
            _track_thread(ppc_t)
    elif not quiet:
        print("[NẠP-RÚT] TẮT (payment_pending_check.enabled=false)", flush=True)

    arp = cfg.get("auto_red_packet")
    if isinstance(arp, dict) and arp.get("enabled"):
        from xoso66_auto_red_packet import start_auto_red_packet_thread

        arp_t = start_auto_red_packet_thread(quiet=quiet)
        if arp_t is not None:
            _track_thread(arp_t)
    elif not quiet:
        print("[AUTO-LIXI] TẮT (auto_red_packet.enabled=false)", flush=True)

    # Lì xì chat — luôn start worker; enabled đọc mỗi tick (CMS toggle).
    from xoso66_auto_chat_lixi import auto_chat_lixi_enabled, start_auto_chat_lixi_thread

    acl_t = start_auto_chat_lixi_thread(quiet=quiet)
    _track_thread(acl_t)
    if not quiet and not auto_chat_lixi_enabled():
        print("[AUTO-CHAT-LIXI] Worker chạy nền — đang TẮT (auto_chat_lixi.enabled=false)", flush=True)

    dcr = cfg.get("daily_bet_cap_reset")
    if isinstance(dcr, dict) and dcr.get("enabled", True):
        from xoso66_daily_bet_cap_reset import start_daily_bet_cap_reset_thread

        dcr_t = start_daily_bet_cap_reset_thread(quiet=quiet)
        if dcr_t is not None:
            _track_thread(dcr_t)
    elif not quiet:
        print("[CAP-RESET] TẮT (daily_bet_cap_reset.enabled=false)", flush=True)

    if workers.get("session_health_enabled", True):
        interval = int(workers.get("session_health_interval_sec") or 300)
        _track_thread(
            threading.Thread(
                target=worker_session_health,
                args=(interval,),
                kwargs={"quiet": quiet},
                daemon=False,
                name="xoso66-session-worker",
            )
        ).start()
    elif not quiet:
        print("[WORKER] Session health TẮT — chỉ API CMS (đăng ký/nạp/rút khi CMS gọi)", flush=True)

    ab_thread = None
    if cfg.get("game_worker_enabled"):
        ab_thread = worker_auto_bet()
        if ab_thread is not None:
            _track_thread(ab_thread)

    ws_thread = None
    try:
        ws_thread = worker_minigame_ws()
        if ws_thread is not None:
            _track_thread(ws_thread)
        elif not cfg.get("game_worker_enabled") and not quiet:
            print("[GAME] TẮT (game_worker_enabled=false trong config)", flush=True)
    except KeyboardInterrupt:
        if stopping() or _confirm_stop():
            print("\n[MAIN] Hủy khi chuẩn bị WS / nạp.", flush=True)
            _graceful_shutdown()
            return 130
        print("[MAIN] Đã hủy dừng — tiếp tục khởi động…", flush=True)
        from xoso66_shutdown import clear_stop

        clear_stop()
        if ws_thread is None and cfg.get("game_worker_enabled"):
            try:
                ws_thread = worker_minigame_ws()
                if ws_thread is not None:
                    _track_thread(ws_thread)
            except KeyboardInterrupt:
                if stopping() or _confirm_stop():
                    _graceful_shutdown()
                    return 130
                clear_stop()

    if ab_thread is None and cfg.get("game_worker_enabled"):
        ab_thread = worker_auto_bet()
    if ab_thread is not None and ab_thread not in _bg_threads:
        _track_thread(ab_thread)

    ui_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    main_progress(
        f"[MAIN] Sẵn sàng — API http://{ui_host}:{port}/ | Ctrl+C hỏi Y/N rồi mới dừng"
    )
    if not quiet:
        print(
            "[MAIN] API: provision | POST /api/deposit | POST /api/withdraw | UI /",
            flush=True,
        )

    ws_watchdog_at = 0.0
    gw = cfg.get("game_worker") if isinstance(cfg.get("game_worker"), dict) else {}
    try:
        ws_watchdog_interval = max(
            10.0, float(gw.get("ws_watchdog_interval_sec") or 30)
        )
    except (TypeError, ValueError):
        ws_watchdog_interval = 30.0

    from xoso66_shutdown import clear_stop

    while True:
        try:
            while True:
                if stopping():
                    break
                if not api_thread.is_alive() and not any(
                    t.is_alive() for t in _bg_threads
                ):
                    break
                now = time.time()
                if cfg.get("game_worker_enabled") and now >= ws_watchdog_at:
                    ws_watchdog_at = now + ws_watchdog_interval
                    _watchdog_ws_worker(cfg)
                time.sleep(0.5)
            break
        except KeyboardInterrupt:
            # SIGTERM đã request_stop → không hỏi.
            if stopping():
                break
            if _confirm_stop():
                break
            print("[MAIN] Đã hủy dừng — tiếp tục chạy.", flush=True)
            clear_stop()
            continue

    _graceful_shutdown()

    return 0 if not stopping() else 130


if __name__ == "__main__":
    raise SystemExit(main())
