"""
File xử lý nạp tiền qua bên thứ 3

Chức năng:
1. Tạo lệnh nạp qua deposit_api.py (API game thật) để lấy QR/base64
2. Gửi thông tin cho bên thứ 3 (HTTP POST)
3. Nhận callback từ bên thứ 3
"""

import os
import sys
from pathlib import Path

_LC79_DIR = Path(__file__).resolve().parent
_LC79_REPO = _LC79_DIR.parent
if str(_LC79_DIR) not in sys.path:
    sys.path.insert(0, str(_LC79_DIR))
if str(_LC79_REPO) not in sys.path:
    sys.path.insert(0, str(_LC79_REPO))

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

from shared.console_log import install_timed_print

install_timed_print()

import json
import requests
import time
import threading
from flask import Flask, request, jsonify
from deposit_api import update_deposit_order_status
from deposit_callback_routing import (
	from_banking_game_deposit_order_id,
	resolve_callback_game,
	to_banking_game_deposit_order_id,
)


# ========== CẤU HÌNH ==========
NODE_SERVER_URL = os.environ.get("LC79_NODE_SERVER_URL", "http://127.0.0.1:3000").strip()


def _load_urls() -> tuple[str, str, int]:
	"""Banking callback luôn về handler LC79 (:5000), không dùng URL XOSO66."""
	from constants import load_config

	cfg = load_config()
	dep = cfg.get("LC79_DEPOSIT") if isinstance(cfg.get("LC79_DEPOSIT"), dict) else {}
	port = int(
		dep.get("handler_port")
		or os.environ.get("LC79_DEPOSIT_HANDLER_PORT")
		or 5000
	)
	callback = str(
		dep.get("callback_url")
		or os.environ.get("LC79_DEPOSIT_CALLBACK_URL")
		or f"http://127.0.0.1:{port}/callback"
	).strip()
	third = str(
		dep.get("third_party_url")
		or os.environ.get("LC79_THIRD_PARTY_DEPOSIT_URL")
		or "http://127.0.0.1:8888/api/orders/withdraw"
	).strip()
	return third, callback, port


THIRD_PARTY_API_URL, CALLBACK_URL, HANDLER_PORT = _load_urls()


def refresh_urls() -> None:
	global THIRD_PARTY_API_URL, CALLBACK_URL, HANDLER_PORT
	THIRD_PARTY_API_URL, CALLBACK_URL, HANDLER_PORT = _load_urls()


def _xoso66_callback_forward_url() -> str:
	"""URL handler XOSO66 — chuyển callback khi đơn không có trên Node LC79."""
	u = os.environ.get("XOSO66_CALLBACK_FORWARD_URL", "").strip()
	if u:
		return u
	try:
		from pathlib import Path
		import json

		from constants import REPO_ROOT

		p = REPO_ROOT / "xoso66_standalone" / "xoso66_config.json"
		if p.is_file():
			cfg = json.loads(p.read_text(encoding="utf-8"))
			ad = cfg.get("auto_deposit") if isinstance(cfg.get("auto_deposit"), dict) else {}
			port = int(ad.get("handler_port") or 5000)
			return str(
				ad.get("callback_url") or f"http://127.0.0.1:{port}/callback"
			).strip()
	except Exception:
		pass
	return "http://127.0.0.1:5000/callback"


def _forward_callback_to_xoso66(data: dict, order_id) -> tuple[dict, int] | None:
	"""Bên thứ 3 gọi :5000 nhưng lệnh thuộc XOSO66 — proxy sang handler standalone."""
	url = _xoso66_callback_forward_url()
	if url.rstrip("/").lower() == CALLBACK_URL.rstrip("/").lower():
		return None
	try:
		fr = requests.post(url, json=data, timeout=30)
		print(
			f"↪️ Callback order #{order_id} → XOSO66 {url} HTTP {fr.status_code}",
			flush=True,
		)
		if fr.content:
			try:
				body = fr.json()
			except Exception:
				body = {"raw": fr.text[:500]}
		else:
			body = {}
		return body, fr.status_code
	except Exception as e:
		print(f"⚠️ Chuyển callback XOSO66 thất bại: {e}", flush=True)
		return None


def _parse_amount(val) -> int:
	"""Đọc số tiền từ DB/API: int, float, string, Decimal JSON."""
	if val is None:
		return 0
	try:
		if isinstance(val, bool):
			return 0
		if isinstance(val, (int, float)):
			return int(val)
		s = str(val).strip().replace(",", "").replace(" ", "")
		if not s:
			return 0
		return int(float(s))
	except (ValueError, TypeError, OverflowError):
		return 0


def _extract_order_dict(js: dict) -> dict:
	"""Chuẩn hóa object order từ response GET (nhiều kiểu bọc data)."""
	if not isinstance(js, dict):
		return {}
	d = js.get("data")
	if isinstance(d, list) and len(d) > 0:
		return d[0] if isinstance(d[0], dict) else {}
	if isinstance(d, dict):
		return d
	inner = js.get("order") or js.get("depositOrder")
	if isinstance(inner, dict):
		return inner
	return js


def _is_device_balance_overflow_order(order_id, username: str = "", data: dict | None = None) -> bool:
	"""
	Lệnh gom tiền DEVICE_BALANCE_OVERFLOW_DEPOSIT — chỉ chuyển khoản về TK config,
	không phải nạp user game → không cập nhật DB / không poll lịch sử.
	"""
	oid = str(order_id or "").strip().lower()
	u = (username or "").strip()
	payload = data if isinstance(data, dict) else {}

	if payload.get("skipVerify") or payload.get("skip_verify"):
		return True
	if str(payload.get("purpose") or "").strip().lower() == "device_balance_overflow":
		return True
	# Prefix hiện tại + prefix cũ (vib_)
	if oid.startswith("overflow_") or oid.startswith("vib_"):
		return True

	try:
		from constants import load_config

		block = (load_config() or {}).get("DEVICE_BALANCE_OVERFLOW_DEPOSIT") or {}
		if isinstance(block, dict) and int(block.get("ENABLED", 0) or 0):
			holder = str(block.get("ACCOUNT_HOLDER") or "").strip()
			if holder and u and holder.casefold() == u.casefold():
				return True
	except Exception:
		pass
	return False


# ========== FLASK APP ==========
app = Flask(__name__)


def create_deposit_order_with_real_qr(username: str, amount: int) -> dict:
	"""
	Tạo lệnh nạp tiền thật qua deposit_full_process (API chung) để lấy QR base64 và lưu DB.
	"""
	try:
		from deposit_api import deposit_full_process

		# Bỏ log gọi API game

		# Gọi deposit_full_process (API chung) - đã bao gồm deposit, save DB, save QR
		result = deposit_full_process(username, amount)

		if not result.get("ok"):
			out = {"ok": False, "error": result.get("error", "Không gọi được API game")}
			if result.get("order"):
				out["order"] = result["order"]
			return out

		# Lấy dữ liệu từ response
		data = result.get("data", {})
		order_id = data.get("orderId")
		effective_amount = data.get("amount") or amount
		payload = data  # data đã chứa accountNumber, accountHolder, transferContent, qrLink, qrImagePath

		if not order_id:
			print(f"❌ Không có order_id trong response", flush=True)
			return {"ok": False, "error": "Không lấy được order_id"}

		# Lấy QR base64 ưu tiên từ API, sau đó file hoặc qrLink
		qr_base64 = data.get("qrBase64") or data.get("qr_base64") or data.get("qr") or ""
		qr_image_path = data.get("qrImagePath")
		qr_link = data.get("qrLink", "")

		# Chuẩn hóa base64 nếu chưa có prefix
		if qr_base64 and isinstance(qr_base64, str) and not qr_base64.startswith("data:image"):
			qr_base64 = f"data:image/png;base64,{qr_base64}"

		# Nếu có file QR đã lưu, đọc base64 từ file
		if not qr_base64 and qr_image_path and os.path.exists(qr_image_path):
			try:
				import base64
				with open(qr_image_path, "rb") as f:
					qr_base64 = f"data:image/png;base64,{base64.b64encode(f.read()).decode()}"
			except Exception as e:
				print(f"⚠️ Không đọc được QR từ file: {e}", flush=True)

		# Fallback: tải từ qr_link nếu chưa có
		if not qr_base64 and qr_link:
			try:
				import base64
				resp = requests.get(qr_link, timeout=10)
				if resp.ok:
					qr_base64 = f"data:image/png;base64,{base64.b64encode(resp.content).decode()}"
			except Exception:
				pass

		return {
			"ok": True,
			"order_id": order_id,
			"amount": effective_amount,
			"qr_base64": qr_base64,
			"transfer_content": data.get("transferContent", ""),
			"account_number": data.get("accountNumber", ""),
			"account_holder": data.get("accountHolder", ""),
			"qr_link": qr_link,
			"qr_image_path": qr_image_path,
			"bank": data.get("bank", "")
		}
	except Exception as e:
		print(f"❌ EXCEPTION trong create_deposit_order_with_real_qr: {e}", flush=True)
		import traceback
		traceback.print_exc()
		return {"ok": False, "error": str(e)}


def _normalize_qr_base64(qr_base64: str, qr_image_path: str = "", qr_link: str = "") -> str:
	"""Chuẩn hóa base64 QR; fallback đọc file hoặc tải link."""
	qr = (qr_base64 or "").strip()
	if qr and not qr.startswith("data:image"):
		qr = f"data:image/png;base64,{qr}"
	if qr:
		return qr
	if qr_image_path and os.path.exists(qr_image_path):
		try:
			import base64
			with open(qr_image_path, "rb") as f:
				return f"data:image/png;base64,{base64.b64encode(f.read()).decode()}"
		except Exception as e:
			print(f"⚠️ Không đọc được QR từ file: {e}", flush=True)
	if qr_link:
		try:
			import base64
			resp = requests.get(qr_link, timeout=10)
			if resp.ok:
				return f"data:image/png;base64,{base64.b64encode(resp.content).decode()}"
		except Exception:
			pass
	return ""


def send_existing_order_to_third_party(username: str, payload: dict) -> dict:
	"""
	Gửi lệnh nạp đã tạo (QR/NDCK có sẵn) cho bên thứ 3 — không tạo lệnh mới.
	Dùng từ CMS khi user bấm «Gửi» trên popup thông tin nạp.
	"""
	order_id = payload.get("order_id") or payload.get("orderId")
	amount = _parse_amount(payload.get("amount"))
	if not username or not order_id:
		return {"ok": False, "error": "Thiếu username hoặc orderId"}
	if amount <= 0:
		return {"ok": False, "error": "Thiếu số tiền hợp lệ"}

	try:
		from auto_deposit_on_out_of_money import was_order_sent_to_banking
		from deposit_api import get_pending_deposit_order

		if was_order_sent_to_banking(order_id):
			print(
				f"⚠️ [LC79] Bỏ gửi lệnh #{order_id} ({username}) — đã gửi bên thứ 3 trước đó",
				flush=True,
			)
			return {
				"ok": False,
				"error": f"Lệnh #{order_id} đã được gửi bên thứ 3 trước đó",
			}

		pending = get_pending_deposit_order(username)
		if pending:
			pending_id = pending.get("id")
			if pending_id is not None and str(pending_id) != str(order_id):
				return {
					"ok": False,
					"error": "Tài khoản đang có lệnh nạp chưa hoàn thành",
					"order": pending,
				}
	except Exception as e:
		print(f"⚠️ Không kiểm tra được trạng thái gửi lệnh: {e}", flush=True)

	qr_image_path = payload.get("qr_image_path") or payload.get("qrImagePath") or ""
	qr_link = payload.get("qr_link") or payload.get("qrLink") or ""
	qr_base64 = _normalize_qr_base64(
		payload.get("qr_base64") or payload.get("qrBase64") or payload.get("qr") or "",
		qr_image_path,
		qr_link,
	)
	from deposit_api import decode_account_holder

	order_data = {
		"order_id": order_id,
		"amount": amount,
		"qr_base64": qr_base64,
		"transfer_content": payload.get("transfer_content") or payload.get("transferContent") or "",
		"account_number": payload.get("account_number") or payload.get("accountNumber") or payload.get("receiver") or "",
		"account_holder": decode_account_holder(
			payload.get("account_holder") or payload.get("accountHolder") or payload.get("name") or ""
		),
		"qr_link": qr_link,
		"qr_image_path": qr_image_path,
		"bank": payload.get("bank") or payload.get("type") or "",
	}

	# Bổ sung STK từ DB nếu CMS gửi ****
	from deposit_api import _is_masked_account
	acc = str(order_data.get("account_number") or "").strip()
	if _is_masked_account(acc):
		try:
			r = requests.get(f"{NODE_SERVER_URL}/api/deposit-orders/{order_id}", timeout=5)
			if r.ok:
				od = _extract_order_dict(r.json() or {})
				db_acc = str(od.get("accountNumber") or od.get("account_number") or "").strip()
				if db_acc and not _is_masked_account(db_acc):
					order_data["account_number"] = db_acc
				if not order_data.get("transfer_content"):
					order_data["transfer_content"] = str(
						od.get("transferContent") or od.get("transfer_content") or ""
					).strip()
				if not order_data.get("bank"):
					order_data["bank"] = str(od.get("bank") or "").strip()
				if not order_data.get("account_holder"):
					order_data["account_holder"] = str(
						od.get("accountHolder") or od.get("account_holder") or ""
					).strip()
		except Exception as e:
			print(f"⚠️ Không đọc được order #{order_id} từ DB: {e}", flush=True)

	print(f"📤 [LC79] CMS gửi lệnh #{order_id} ({username}, {amount:,}đ) → bên thứ 3", flush=True)
	third_party_result = send_to_third_party(username, amount, order_data)
	if not third_party_result.get("ok"):
		update_deposit_order_status(order_id, "Thất Bại")
		try:
			from auto_deposit_on_out_of_money import remove_from_deposit_cache
			remove_from_deposit_cache(username)
		except Exception as e:
			print(f"⚠️ Không xóa được cache khi gửi bên thứ 3 thất bại: {e}", flush=True)
		return third_party_result

	return {
		"ok": True,
		"order_id": order_id,
		"transaction_id": third_party_result.get("transaction_id"),
		"message": "Đã gửi yêu cầu nạp tiền cho bên thứ 3",
	}


def _partner_auth_cfg() -> tuple[str, str, str]:
	from constants import load_config

	cfg = load_config()
	dep = cfg.get("LC79_DEPOSIT") if isinstance(cfg.get("LC79_DEPOSIT"), dict) else {}
	partner_id = str(
		os.environ.get("LC79_PARTNER_ID")
		or dep.get("partnerId")
		or dep.get("partner_id")
		or "AZP"
	).strip()
	api_key = str(
		os.environ.get("LC79_PARTNER_API_KEY")
		or dep.get("partner_api_key")
		or dep.get("apiKey")
		or ""
	).strip()
	api_secret = str(
		os.environ.get("LC79_PARTNER_API_SECRET")
		or dep.get("partner_api_secret")
		or dep.get("apiSecret")
		or ""
	).strip()
	return partner_id, api_key, api_secret


def _hmac_partner_headers(
	url: str, body: bytes, *, partner_id: str, api_key: str, api_secret: str
) -> dict:
	from banking_msbapi_login_check import hmac_partner_headers

	return hmac_partner_headers(
		"POST",
		url,
		body,
		partner_id=partner_id,
		api_key=api_key,
		api_secret=api_secret,
	)


def _assert_msbapi_login_before_send(username: str) -> dict | None:
	"""Trước khi lấy lệnh nạp: XMSB* / VCB phải login được (HMAC). Trả dict lỗi hoặc None."""
	from banking_msbapi_login_check import (
		assert_device_login_ok,
		banking_base_from_third_party_url,
		require_partner_hmac,
		resolve_lc79_device,
	)

	refresh_urls()
	partner_id, api_key, api_secret = _partner_auth_cfg()
	miss = require_partner_hmac(partner_id, api_key, api_secret)
	if miss:
		return {"ok": False, "error": miss}

	device = resolve_lc79_device(username, cms_api_base=NODE_SERVER_URL)
	if not device:
		print(f"⚠️ [LC79] {username}: chưa có device — bỏ qua login-check", flush=True)
		return None
	gate = assert_device_login_ok(
		device,
		banking_base_url=banking_base_from_third_party_url(THIRD_PARTY_API_URL),
		partner_id=partner_id,
		api_key=api_key,
		api_secret=api_secret,
		label=f"NẠP {username}",
	)
	if gate.get("ok"):
		return None
	from banking_msbapi_login_check import (
		lock_lc79_account,
		login_fail_lock_reason,
		should_lock_after_login_check,
	)

	if should_lock_after_login_check(gate):
		lock_lc79_account(username, reason=login_fail_lock_reason(gate, device))
	return {"ok": False, "error": gate.get("error") or f"Device {device} không login được"}


def send_to_third_party(username: str, amount: int, order_data: dict) -> dict:
	"""
	Gửi thông tin nạp tiền cho bên thứ 3 (theo format của họ).
	Chỉ gửi khi đủ 5 trường: ngân hàng, STK, chủ TK, số tiền, NDCK.
	Login-check MSBAPI/VCBAPI chỉ chạy ở create_deposit (trước khi lấy lệnh nạp), không check lại ở đây.
	"""
	refresh_urls()
	order_id = order_data.get("order_id")
	qr_base64 = order_data.get("qr_base64", "")
	qr_image_path = order_data.get("qr_image_path", "")
	qr_link = order_data.get("qr_link", "")

	if not qr_base64:
		qr_base64 = _normalize_qr_base64("", qr_image_path, qr_link)

	from deposit_api import (
		decode_account_holder,
		resolve_account_number_for_send,
		validate_deposit_fields,
	)

	acc_no = resolve_account_number_for_send(
		order_data.get("account_number", ""),
		qr_base64=qr_base64,
		qr_image_path=qr_image_path,
		qr_link=qr_link,
	)
	order_data["account_number"] = acc_no
	holder = decode_account_holder(order_data.get("account_holder"))
	order_data["account_holder"] = holder

	fields = {
		"bank": str(order_data.get("bank") or "").strip(),
		"account_number": acc_no,
		"account_holder": holder,
		"amount": _parse_amount(amount or order_data.get("amount")),
		"transfer_content": str(order_data.get("transfer_content") or "").strip(),
	}
	ok_fields, field_err = validate_deposit_fields(fields)
	if not ok_fields:
		print(f"❌ [LC79] Không gửi bên thứ 3 order #{order_id}: {field_err}", flush=True)
		return {"ok": False, "error": field_err, "missing_fields": fields}

	tc = fields["transfer_content"]
	amount = fields["amount"]

	banking_oid = to_banking_game_deposit_order_id(order_id)
	payload = {
		"orderId": banking_oid,
		"qrBase64": qr_base64,
		"username": username,
		"amount": amount,
		"accountNumber": fields["account_number"],
		"accountHolder": fields["account_holder"],
		"bank": fields["bank"],
		"qrLink": qr_link,
		"qrImagePath": qr_image_path,
		"receiver": fields["account_number"],
		"name": fields["account_holder"],
		"type": fields["bank"],
	}
	# Chỉ gửi NDCK khi có; không có thì không thêm transferContent/msg
	if tc:
		payload["transferContent"] = tc
		payload["msg"] = tc
	payload["callbackUrl"] = CALLBACK_URL
	payload["callback_url"] = CALLBACK_URL
	partner_id, api_key, api_secret = _partner_auth_cfg()
	from banking_msbapi_login_check import require_partner_hmac

	miss = require_partner_hmac(partner_id, api_key, api_secret)
	if miss:
		print(f"❌ [LC79] {miss}", flush=True)
		return {"ok": False, "error": miss}
	payload["partnerId"] = partner_id
	raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
	headers = _hmac_partner_headers(
		THIRD_PARTY_API_URL,
		raw,
		partner_id=partner_id,
		api_key=api_key,
		api_secret=api_secret,
	)
	print(
		f"🔗 [LC79] Gửi Banking order #{order_id} | partner={partner_id} | "
		f"url={THIRD_PARTY_API_URL} | callback={CALLBACK_URL}",
		flush=True,
	)
	try:
		resp = requests.post(
			THIRD_PARTY_API_URL, data=raw, headers=headers, timeout=30
		)
		data = resp.json() if resp.content else {}
		if not isinstance(data, dict):
			data = {}

		if resp.ok and data.get("ok"):
			try:
				from auto_deposit_on_out_of_money import mark_order_sent_to_banking
				mark_order_sent_to_banking(order_id)
			except Exception as e:
				print(f"⚠️ Không lưu được trạng thái đã gửi banking: {e}", flush=True)
			return {
				"ok": True,
				"transaction_id": data.get("data", {}).get("orderId", ""),
				"message": data.get("message", "")
			}
		else:
			error = data.get("error", "Unknown error")
			print(f"❌ Bên thứ 3 trả lỗi: {error}", flush=True)
			return {"ok": False, "error": error}

	except Exception as e:
		print(f"❌ Lỗi kết nối bên thứ 3: {e}", flush=True)
		return {"ok": False, "error": str(e)}


@app.route('/callback', methods=['POST'])
def receive_callback():
	"""
	API nhận callback từ bên thứ 3.
	- Cập nhật status vào DB
	- Nếu status = "Đã Nạp" → poll check lịch sử nạp mỗi 30s, tối đa 30 lần
	"""
	data = request.json
	# Hỗ trợ cả camelCase và snake_case
	raw_order_id = data.get("order_id") or data.get("orderId")
	order_id = from_banking_game_deposit_order_id(raw_order_id)
	status = data.get("status")
	transaction_id = data.get("transaction_id") or data.get("transactionId")
	message = data.get("message", "")
	amount = data.get("amount", 0)
	username = data.get("username", "")
	transfer_content = data.get("transferContent") or data.get("transfer_content", "")
	device_nap = (
		data.get("deviceNap")
		or data.get("device_nap")
		or data.get("deviceId")
		or data.get("device")
		or ""
	)
	device_nap = str(device_nap).strip()

	if not order_id:
		return jsonify({"error": "Missing order_id"}), 400

	if not status:
		return jsonify({"error": "Missing status"}), 400

	# Gom tiền overflow: chỉ ACK callback, không poll auth/lịch sử user game.
	if _is_device_balance_overflow_order(order_id, username, data if isinstance(data, dict) else {}):
		print(
			f"ℹ️ [OVERFLOW] Callback #{order_id} ({username or '-'}) status={status} "
			f"— bỏ qua verify/poll lịch sử (chỉ gom tiền)",
			flush=True,
		)
		return jsonify({
			"success": True,
			"order_id": order_id,
			"status": status,
			"skipped": "device_balance_overflow",
			"received_at": time.time(),
		}), 200

	refresh_urls()
	# Resolve theo raw (azp_/xoso66_/nap_) trước khi chỉ còn id local.
	game = resolve_callback_game(raw_order_id, username, transfer_content)
	if game == "xoso66":
		fwd = _forward_callback_to_xoso66(data, order_id)
		if fwd is not None:
			body, code = fwd
			return jsonify(body), code
		return jsonify({"error": "Không chuyển được callback sang XOSO66"}), 502
	if game == "unknown":
		print(
			f"⚠️ [LC79] Callback #{order_id} chưa thấy trên Node — xử lý tại :5000 (không chuyển XOSO66)",
			flush=True,
		)

	callback_amount = _parse_amount(data.get("amount"))

	# --- Đã Nạp: đọc DB TRƯỚC khi ghi để không ghi đè "Thành Công" (sync game thường tới trước callback) ---
	if status == "Đã Nạp":
		order_data = {}
		prev_status = None
		amount = 0
		for attempt in range(2):
			try:
				r = requests.get(f"{NODE_SERVER_URL}/api/deposit-orders/{order_id}", timeout=5)
				if r.ok:
					js = r.json() or {}
					order_data = _extract_order_dict(js)
					prev_status = (order_data or {}).get("status") or (order_data or {}).get("Status")
					amount = _parse_amount((order_data or {}).get("amount") or (order_data or {}).get("Amount"))
					username = (order_data or {}).get("username") or username
					transfer_content = (order_data or {}).get("transferContent") or (order_data or {}).get("transfer_content") or transfer_content
					break
				time.sleep(1)
			except Exception as e:
				print(f"⚠️ GET order trước callback: {e}", flush=True)
				time.sleep(1)

		if amount <= 0 and transfer_content:
			try:
				r2 = requests.get(
					f"{NODE_SERVER_URL}/api/deposit-orders/check-transfer-content",
					params={"transferContent": transfer_content, "exact": "true"},
					timeout=5,
				)
				if r2.ok:
					data2 = r2.json() or {}
					orders = (data2.get("data") or data2.get("orders") or []) if isinstance(data2, dict) else []
					for o in (orders if isinstance(orders, list) else []):
						if str(o.get("id")) == str(order_id):
							amount = _parse_amount(o.get("amount") or o.get("Amount"))
							username = o.get("username") or username
							break
			except Exception:
				pass

		if amount <= 0 and callback_amount > 0:
			amount = callback_amount

		if prev_status == "Thành Công":
			print(
				f"ℹ️ Order #{order_id} đã Thành Công — bỏ qua cập nhật «Đã Nạp».",
				flush=True,
			)
			try:
				from auto_deposit_on_out_of_money import clear_order_sent_to_banking
				clear_order_sent_to_banking(order_id)
			except Exception:
				pass
			return jsonify({"success": True, "order_id": order_id, "status": status, "skipped": "already_thanh_cong"}), 200

		print(f"📝 Cập nhật order #{order_id} → {status}" + (f" (device={device_nap})" if device_nap else ""), flush=True)
		update_deposit_order_status(order_id, status, device_nap=device_nap or None)

		if username:
			def _poll_deposit_history(
				u: str = username,
				oid=order_id,
				tc: str = transfer_content,
				amt: int = amount,
			):
				try:
					from check_deposit_history import poll_deposit_history_after_da_nap
					poll_deposit_history_after_da_nap(
						u,
						order_id=oid,
						transfer_content=tc,
						amount=amt,
					)
				except Exception as e:
					print(f"⚠️ [{u}] Lỗi poll lịch sử sau Đã Nạp: {e}", flush=True)

			threading.Thread(target=_poll_deposit_history, daemon=True).start()

	elif status in ["Thất Bại", "Huỷ"]:
		# Không hạ trạng thái nếu lệnh đã Thành Công (tránh callback muộn ghi đè).
		try:
			r_prev = requests.get(f"{NODE_SERVER_URL}/api/deposit-orders/{order_id}", timeout=5)
			if r_prev.ok:
				prev_order = _extract_order_dict(r_prev.json() or {})
				prev_status = (prev_order.get("status") or prev_order.get("Status") or "").strip()
				if prev_status == "Thành Công":
					print(
						f"ℹ️ Order #{order_id} đã Thành Công — bỏ qua callback {status}",
						flush=True,
					)
					return jsonify({"success": True, "order_id": order_id, "status": prev_status, "skipped": "already_thanh_cong"}), 200
		except Exception as e:
			print(f"⚠️ Không đọc được trạng thái hiện tại trước khi set {status}: {e}", flush=True)

		print(f"📝 Cập nhật order #{order_id} → {status}" + (f" (device={device_nap})" if device_nap else ""), flush=True)
		update_deposit_order_status(order_id, status, device_nap=device_nap or None)
		if username:
			try:
				from auto_deposit_on_out_of_money import (
					clear_order_sent_to_banking,
					remove_from_deposit_cache,
				)
				remove_from_deposit_cache(username)
				clear_order_sent_to_banking(order_id)
			except Exception as e:
				print(f"⚠️ Không xóa được khỏi cache: {e}", flush=True)
	else:
		print(f"📝 Cập nhật order #{order_id} → {status}" + (f" (device={device_nap})" if device_nap else ""), flush=True)
		update_deposit_order_status(order_id, status, device_nap=device_nap or None)

	return jsonify({
		"success": True,
		"order_id": order_id,
		"status": status,
		"received_at": time.time()
	}), 200


@app.route('/send-deposit', methods=['POST'])
def send_deposit():
	"""Gửi lệnh nạp đã tạo cho bên thứ 3 (CMS bấm «Gửi» trên popup)."""
	data = request.json or {}
	username = (data.get("username") or "").strip()
	if not username:
		return jsonify({"ok": False, "error": "Missing username"}), 400
	result = send_existing_order_to_third_party(username, data)
	if not result.get("ok"):
		status = 409 if result.get("order") or "đã được gửi bên thứ 3" in str(result.get("error", "")) else 500
		return jsonify(result), status
	return jsonify(result), 200


@app.route('/create-deposit', methods=['POST'])
def create_deposit():
	"""
	API tạo lệnh nạp tiền (gọi API game thật + gửi cho bên thứ 3).
	"""
	data = request.json
	username = data.get("username")
	amount = data.get("amount")

	if not username or not amount:
		return jsonify({"error": "Missing username or amount"}), 400

	# Nếu đang có lệnh treo (cache hoặc DB) thì không tạo mới / không gửi banking
	try:
		from auto_deposit_on_out_of_money import can_create_deposit_order
		from deposit_api import pending_deposit_error

		if not can_create_deposit_order(username):
			blocked = pending_deposit_error(username) or {
				"ok": False,
				"error": "Tài khoản đang có lệnh nạp chưa hoàn thành",
			}
			return jsonify(blocked), 409
	except Exception as e:
		print(f"⚠️ Không kiểm tra được cache: {e}", flush=True)

	# Chỉ check login MSBAPI/VCBAPI tại đây — trước khi lấy lệnh nạp / gửi banking.
	# Không check ở withdraw (probe rút) hay send_to_third_party.
	blocked = _assert_msbapi_login_before_send(username)
	if blocked:
		print(
			f"⛔ [LC79] [{username}] Bỏ lấy lệnh nạp — {blocked.get('error')}",
			flush=True,
		)
		return jsonify(blocked), 409

	# 1) Tạo lệnh nạp thật (lấy QR, lưu DB)
	result = create_deposit_order_with_real_qr(username, amount)
	if not result.get("ok"):
		print(f"❌ Lỗi tạo order: {result.get('error')}", flush=True)
		status = 409 if result.get("order") else 400
		return jsonify(result), status

	order_id = result.get("order_id")
	effective_amount = result.get("amount") or amount  # Lệnh B lấy thành công (có NDCK)
	# In thông tin LỆNH LẤY THÀNH CÔNG (lệnh B), không phải lệnh A
	print("📋 Thông tin lệnh nạp thành công (đã gửi đi):", flush=True)
	print(f"   Username:       {username}", flush=True)
	print(f"   Amount:         {effective_amount:,}đ", flush=True)
	print(f"   Ngân hàng:      {result.get('bank', '')}", flush=True)
	print(f"   STK:            {result.get('account_number', '')}", flush=True)
	print(f"   Chủ Tài khoản:  {result.get('account_holder', '')}", flush=True)
	_tc = (result.get('transfer_content') or '').strip()
	print(f"   NDCK:           {_tc if _tc else '(trống)'}", flush=True)
	print("-" * 60, flush=True)

	# Lưu cache ngay sau khi tạo được order để tránh tạo trùng
	try:
		from auto_deposit_on_out_of_money import load_deposit_cache, save_deposit_cache
		cache = load_deposit_cache()
		cache[username] = time.time()
		save_deposit_cache(cache)
	except Exception as e:
		print(f"⚠️ Không lưu được cache sau khi tạo order: {e}", flush=True)

	refresh_urls()
	print(f"📍 [LC79] Handler callback URL: {CALLBACK_URL}", flush=True)

	# 2) Gửi thông tin cho bên thứ 3
	third_party_result = send_to_third_party(username, effective_amount, result)
	if not third_party_result.get("ok"):
		update_deposit_order_status(order_id, "Thất Bại")
		# Xóa cache để cho phép tạo lại
		try:
			from auto_deposit_on_out_of_money import remove_from_deposit_cache
			remove_from_deposit_cache(username)
		except Exception as e:
			print(f"⚠️ Không xóa được cache khi gửi bên thứ 3 thất bại: {e}", flush=True)
		return jsonify({
			"ok": False,
			"error": f"Không gửi được cho bên thứ 3: {third_party_result.get('error')}"
		}), 500

	# Lấy lệnh + gửi banking OK → Đang Chơi sớm (watcher mở WS → full_check nhận thưởng)
	try:
		from status_utils import update_status
		update_status(username, "Đang Chơi")
		print(
			f"✅ [{username}] Lấy lệnh nạp OK → Đang Chơi (watcher mở WS / full_check)",
			flush=True,
		)
	except Exception as e:
		print(f"⚠️ [{username}] Không set Đang Chơi sau lấy lệnh nạp: {e}", flush=True)

	# 3) Thành công
	return jsonify({
		"ok": True,
		"order_id": order_id,
		"transaction_id": third_party_result.get("transaction_id"),
		"status": "PENDING",
		"message": "Đã gửi yêu cầu nạp tiền cho bên thứ 3",
		"data": {
			"username": username,
			"amount": effective_amount,
			"transferContent": result.get("transfer_content"),
			"accountNumber": result.get("account_number"),
			"accountHolder": result.get("account_holder")
		}
	}), 200


@app.route('/health', methods=['GET'])
def health_check():
	return jsonify({
		"status": "running",
		"callback_url": CALLBACK_URL,
		"third_party_url": THIRD_PARTY_API_URL
	})


if __name__ == '__main__':
	print("\n" + "="*60)
	print("🚀 Third Party Deposit Handler")
	print("="*60)
	print(f"📍 Callback URL: {CALLBACK_URL}")
	print(f"📍 Third Party API: {THIRD_PARTY_API_URL}")
	print("="*60 + "\n")

	refresh_urls()
	app.run(host="0.0.0.0", port=HANDLER_PORT, debug=False)
