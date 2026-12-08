"""Gestión de pedidos, rotación de 4 cuentas de Mercado Pago, WhatsApp Cloud API y 17TRACK."""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from shipping_service import quote_shipping_options, validate_micorreo_account

CORDOBA_TZ = ZoneInfo("America/Argentina/Cordoba")

DEFAULT_MP_ACCOUNTS = [
    {"id": "mp_1", "label": "Cuenta MP 1", "enabled": True, "monthlyLimit": 0},
    {"id": "mp_2", "label": "Cuenta MP 2", "enabled": True, "monthlyLimit": 0},
    {"id": "mp_3", "label": "Cuenta MP 3", "enabled": True, "monthlyLimit": 0},
    {"id": "mp_4", "label": "Cuenta MP 4", "enabled": True, "monthlyLimit": 0},
]

DEFAULT_WA_TEMPLATES = {
    "transfer_pending": "pedido_transferencia_pendiente",
    "order_confirmed": "pedido_confirmado_bienvenida",
    "order_shipped": "pedido_enviado_seguimiento",
    "order_near": "pedido_en_reparto",
    "order_delivered": "pedido_entregado",
}


def now_iso():
    return datetime.now(CORDOBA_TZ).isoformat()


def normalize_ar_whatsapp_phone(phone):
    """Normaliza teléfonos argentinos al formato internacional sin '+' (ej: 5493515550192)."""
    digits = re.sub(r"\D+", "", str(phone or ""))
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("549") and len(digits) >= 12:
        return digits
    if digits.startswith("54") and not digits.startswith("549"):
        rest = digits[2:].lstrip("0")
        return "549" + rest
    digits = digits.lstrip("0")
    if digits.startswith("15") and len(digits) <= 10:
        return "549351" + digits[2:]
    if len(digits) == 10:
        return "549" + digits
    return digits


def mask_secret(value):
    s = str(value or "").strip()
    if not s:
        return ""
    if len(s) <= 6:
        return "*" * len(s)
    return "••••" + s[-4:]


def verify_mp_signature(x_signature, x_request_id, data_id, secret):
    """Valida firma HMAC-SHA256 de webhooks de Mercado Pago."""
    if not secret:
        return True
    if not x_signature or not data_id:
        return False
    parts = {}
    for chunk in str(x_signature).split(","):
        if "=" in chunk:
            k, v = chunk.split("=", 1)
            parts[k.strip()] = v.strip()
    ts = parts.get("ts")
    v1 = parts.get("v1")
    if not ts or not v1:
        return False
    manifest = f"id:{str(data_id).lower()};request-id:{x_request_id or ''};ts:{ts};"
    expected = hmac.new(secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, v1)


def verify_17track_signature(raw_body_bytes, header_sign, secret):
    """Valida firma SHA256 de webhook de 17TRACK (sign = sha256(body + '/' + secret))."""
    if not secret:
        return True
    if not header_sign:
        return False
    payload = raw_body_bytes.decode("utf-8", errors="ignore") + "/" + secret
    expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return hmac.compare_digest(expected.lower(), str(header_sign).strip().lower())


def map_17track_status(track_status_text):
    """Mapea estado de 17TRACK a estados internos de Miss Wapas."""
    s = str(track_status_text or "").strip().lower().replace("_", "").replace(" ", "")
    if s in ("delivered", "entregado"):
        return "delivered"
    if s in ("outfordelivery", "delivery", "enreparto", "endistribucion"):
        return "near_delivery"
    if s in ("intransit", "pickup", "inforeceived", "entransito"):
        return "shipped"
    return None


class OrdersService:
    def __init__(self, data_dir, public_panel_url="", store_url="https://tienda-misswapas.gdtwo.com", telegram_notifier=None):
        self.data_dir = data_dir
        self.public_panel_url = (public_panel_url or "https://ariel.gdtwo.com").rstrip("/")
        self.store_url = (store_url or "https://tienda-misswapas.gdtwo.com").rstrip("/")
        self.telegram_notifier = telegram_notifier
        self.db_path = os.path.join(data_dir, "orders.sqlite3")
        self.secrets_path = os.path.join(data_dir, ".integrations.secrets.json")
        self.lock = threading.Lock()
        self._init_db()

    def _init_db(self):
        os.makedirs(self.data_dir, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY,
                    order_number TEXT UNIQUE NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payment_method TEXT NOT NULL,
                    payment_status TEXT NOT NULL,
                    mp_account_id TEXT,
                    mp_preference_id TEXT,
                    mp_payment_id TEXT,
                    customer_name TEXT NOT NULL,
                    customer_phone TEXT NOT NULL,
                    customer_email TEXT,
                    shipping_city TEXT,
                    shipping_province TEXT,
                    shipping_address TEXT,
                    shipping_method TEXT,
                    carrier TEXT,
                    tracking_code TEXT,
                    tracking_url TEXT,
                    subtotal INTEGER NOT NULL,
                    discount INTEGER NOT NULL,
                    shipping_cost INTEGER NOT NULL,
                    total INTEGER NOT NULL,
                    items_json TEXT NOT NULL,
                    notified_flags_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS order_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    detail TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS kv_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

    # ------------------------------------------------------------------
    # Configuración y secretos de integraciones
    # ------------------------------------------------------------------
    def _default_integrations(self):
        mp_accounts = []
        for idx, base in enumerate(DEFAULT_MP_ACCOUNTS, start=1):
            mp_accounts.append({
                "id": base["id"],
                "label": os.environ.get(f"MP_{idx}_LABEL", base["label"]),
                "enabled": os.environ.get(f"MP_{idx}_ENABLED", "1") != "0",
                "monthlyLimit": int(os.environ.get(f"MP_{idx}_MONTHLY_LIMIT", "0") or 0),
                "accessToken": os.environ.get(f"MP_{idx}_ACCESS_TOKEN", "").strip(),
                "webhookSecret": os.environ.get(f"MP_{idx}_WEBHOOK_SECRET", "").strip(),
            })
        return {
            "mpRotationMode": "round_robin",
            "mpAccounts": mp_accounts,
            "whatsapp": {
                "enabled": bool(os.environ.get("WA_ACCESS_TOKEN", "").strip()),
                "phoneNumberId": os.environ.get("WA_PHONE_NUMBER_ID", "").strip(),
                "accessToken": os.environ.get("WA_ACCESS_TOKEN", "").strip(),
                "businessAccountId": os.environ.get("WA_BUSINESS_ACCOUNT_ID", "").strip(),
                "languageCode": os.environ.get("WA_LANGUAGE_CODE", "es_AR").strip() or "es_AR",
                "templates": dict(DEFAULT_WA_TEMPLATES),
            },
            "tracking17": {
                "enabled": bool(os.environ.get("TRACK17_API_KEY", "").strip()),
                "apiKey": os.environ.get("TRACK17_API_KEY", "").strip(),
                "webhookSecret": os.environ.get("TRACK17_WEBHOOK_SECRET", "").strip(),
            },
            "micorreo": {
                "enabled": bool(os.environ.get("MICORREO_USERNAME", "").strip() and os.environ.get("MICORREO_PASSWORD", "").strip()),
                "sandbox": os.environ.get("MICORREO_SANDBOX", "0") == "1",
                "username": os.environ.get("MICORREO_USERNAME", "").strip(),
                "password": os.environ.get("MICORREO_PASSWORD", "").strip(),
                "customerId": os.environ.get("MICORREO_CUSTOMER_ID", "").strip(),
                "originZipCode": os.environ.get("MICORREO_ORIGIN_ZIP", "5000").strip() or "5000",
                "pedidosYaFlatPrice": int(os.environ.get("PEDIDOSYA_FLAT_PRICE", "4900") or 4900),
            },
            "transferBank": {
                "alias": os.environ.get("TRANSFER_ALIAS", "MISS.WAPAS.OK").strip(),
                "cbu": os.environ.get("TRANSFER_CBU", "").strip(),
                "holder": os.environ.get("TRANSFER_HOLDER", "Miss Wapas").strip(),
                "bank": os.environ.get("TRANSFER_BANK", "").strip(),
            },
        }

    def load_integrations_raw(self):
        cfg = self._default_integrations()
        if os.path.exists(self.secrets_path):
            try:
                with open(self.secrets_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if isinstance(saved, dict):
                    if saved.get("mpRotationMode") in ("round_robin", "manual_first"):
                        cfg["mpRotationMode"] = saved["mpRotationMode"]
                    if isinstance(saved.get("mpAccounts"), list):
                        by_id = {a.get("id"): a for a in saved["mpAccounts"] if isinstance(a, dict)}
                        merged = []
                        for base in cfg["mpAccounts"]:
                            s = by_id.get(base["id"], {})
                            merged.append({
                                "id": base["id"],
                                "label": str(s.get("label") or base["label"]).strip(),
                                "enabled": bool(s.get("enabled", base["enabled"])),
                                "monthlyLimit": int(s.get("monthlyLimit") or 0),
                                "accessToken": str(s.get("accessToken") or base["accessToken"]).strip(),
                                "webhookSecret": str(s.get("webhookSecret") or base["webhookSecret"]).strip(),
                            })
                        cfg["mpAccounts"] = merged
                    if isinstance(saved.get("whatsapp"), dict):
                        wa = saved["whatsapp"]
                        cfg["whatsapp"]["enabled"] = bool(wa.get("enabled", cfg["whatsapp"]["enabled"]))
                        cfg["whatsapp"]["phoneNumberId"] = str(wa.get("phoneNumberId") or cfg["whatsapp"]["phoneNumberId"]).strip()
                        cfg["whatsapp"]["accessToken"] = str(wa.get("accessToken") or cfg["whatsapp"]["accessToken"]).strip()
                        cfg["whatsapp"]["businessAccountId"] = str(wa.get("businessAccountId") or cfg["whatsapp"]["businessAccountId"]).strip()
                        cfg["whatsapp"]["languageCode"] = str(wa.get("languageCode") or cfg["whatsapp"]["languageCode"]).strip() or "es_AR"
                        if isinstance(wa.get("templates"), dict):
                            for k in DEFAULT_WA_TEMPLATES:
                                if wa["templates"].get(k):
                                    cfg["whatsapp"]["templates"][k] = str(wa["templates"][k]).strip()
                    if isinstance(saved.get("tracking17"), dict):
                        t17 = saved["tracking17"]
                        cfg["tracking17"]["enabled"] = bool(t17.get("enabled", cfg["tracking17"]["enabled"]))
                        cfg["tracking17"]["apiKey"] = str(t17.get("apiKey") or cfg["tracking17"]["apiKey"]).strip()
                        cfg["tracking17"]["webhookSecret"] = str(t17.get("webhookSecret") or cfg["tracking17"]["webhookSecret"]).strip()
                    if isinstance(saved.get("micorreo"), dict):
                        mc = saved["micorreo"]
                        cfg["micorreo"]["enabled"] = bool(mc.get("enabled", cfg["micorreo"]["enabled"]))
                        cfg["micorreo"]["sandbox"] = bool(mc.get("sandbox", cfg["micorreo"]["sandbox"]))
                        cfg["micorreo"]["username"] = str(mc.get("username") or cfg["micorreo"]["username"]).strip()
                        cfg["micorreo"]["password"] = str(mc.get("password") or cfg["micorreo"]["password"]).strip()
                        cfg["micorreo"]["customerId"] = str(mc.get("customerId") or cfg["micorreo"]["customerId"]).strip()
                        cfg["micorreo"]["originZipCode"] = str(mc.get("originZipCode") or cfg["micorreo"]["originZipCode"]).strip() or "5000"
                        if mc.get("pedidosYaFlatPrice") is not None:
                            try:
                                cfg["micorreo"]["pedidosYaFlatPrice"] = max(0, int(mc["pedidosYaFlatPrice"]))
                            except Exception:
                                pass
                    if isinstance(saved.get("transferBank"), dict):
                        tb = saved["transferBank"]
                        for k in ("alias", "cbu", "holder", "bank"):
                            if k in tb:
                                cfg["transferBank"][k] = str(tb.get(k) or "").strip()
            except Exception:
                pass
        return cfg

    def save_integrations(self, updates):
        with self.lock:
            current = self.load_integrations_raw()
            if updates.get("mpRotationMode") in ("round_robin", "manual_first"):
                current["mpRotationMode"] = updates["mpRotationMode"]
            if isinstance(updates.get("mpAccounts"), list):
                incoming = {a.get("id"): a for a in updates["mpAccounts"] if isinstance(a, dict)}
                for acc in current["mpAccounts"]:
                    inc = incoming.get(acc["id"])
                    if not inc:
                        continue
                    if "label" in inc and str(inc["label"]).strip():
                        acc["label"] = str(inc["label"]).strip()
                    if "enabled" in inc:
                        acc["enabled"] = bool(inc["enabled"])
                    if "monthlyLimit" in inc:
                        try:
                            acc["monthlyLimit"] = max(0, int(inc["monthlyLimit"] or 0))
                        except Exception:
                            pass
                    if str(inc.get("accessToken") or "").strip():
                        acc["accessToken"] = str(inc["accessToken"]).strip()
                    if str(inc.get("webhookSecret") or "").strip():
                        acc["webhookSecret"] = str(inc["webhookSecret"]).strip()
                    if inc.get("clearAccessToken"):
                        acc["accessToken"] = ""
                    if inc.get("clearWebhookSecret"):
                        acc["webhookSecret"] = ""
            if isinstance(updates.get("whatsapp"), dict):
                wa = updates["whatsapp"]
                if "enabled" in wa:
                    current["whatsapp"]["enabled"] = bool(wa["enabled"])
                if "phoneNumberId" in wa:
                    current["whatsapp"]["phoneNumberId"] = str(wa.get("phoneNumberId") or "").strip()
                if "businessAccountId" in wa:
                    current["whatsapp"]["businessAccountId"] = str(wa.get("businessAccountId") or "").strip()
                if "languageCode" in wa and str(wa["languageCode"]).strip():
                    current["whatsapp"]["languageCode"] = str(wa["languageCode"]).strip()
                if str(wa.get("accessToken") or "").strip():
                    current["whatsapp"]["accessToken"] = str(wa["accessToken"]).strip()
                if wa.get("clearAccessToken"):
                    current["whatsapp"]["accessToken"] = ""
                if isinstance(wa.get("templates"), dict):
                    for k in DEFAULT_WA_TEMPLATES:
                        if k in wa["templates"] and str(wa["templates"][k]).strip():
                            current["whatsapp"]["templates"][k] = str(wa["templates"][k]).strip()
            if isinstance(updates.get("tracking17"), dict):
                t17 = updates["tracking17"]
                if "enabled" in t17:
                    current["tracking17"]["enabled"] = bool(t17["enabled"])
                if str(t17.get("apiKey") or "").strip():
                    current["tracking17"]["apiKey"] = str(t17["apiKey"]).strip()
                if str(t17.get("webhookSecret") or "").strip():
                    current["tracking17"]["webhookSecret"] = str(t17["webhookSecret"]).strip()
                if t17.get("clearApiKey"):
                    current["tracking17"]["apiKey"] = ""
                if t17.get("clearWebhookSecret"):
                    current["tracking17"]["webhookSecret"] = ""
            if isinstance(updates.get("micorreo"), dict):
                mc = updates["micorreo"]
                if "enabled" in mc:
                    current["micorreo"]["enabled"] = bool(mc["enabled"])
                if "sandbox" in mc:
                    current["micorreo"]["sandbox"] = bool(mc["sandbox"])
                if "username" in mc:
                    current["micorreo"]["username"] = str(mc.get("username") or "").strip()
                if str(mc.get("password") or "").strip():
                    current["micorreo"]["password"] = str(mc["password"]).strip()
                if mc.get("clearPassword"):
                    current["micorreo"]["password"] = ""
                if "customerId" in mc:
                    current["micorreo"]["customerId"] = str(mc.get("customerId") or "").strip()
                if "originZipCode" in mc and str(mc.get("originZipCode") or "").strip():
                    current["micorreo"]["originZipCode"] = str(mc.get("originZipCode")).strip()
                if "pedidosYaFlatPrice" in mc:
                    try:
                        current["micorreo"]["pedidosYaFlatPrice"] = max(0, int(mc.get("pedidosYaFlatPrice") or 4900))
                    except Exception:
                        pass
            if isinstance(updates.get("transferBank"), dict):
                tb = updates["transferBank"]
                for k in ("alias", "cbu", "holder", "bank"):
                    if k in tb:
                        current["transferBank"][k] = str(tb.get(k) or "").strip()

            tmp = self.secrets_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(current, f, indent=2, ensure_ascii=False)
            os.replace(tmp, self.secrets_path)
            try:
                os.chmod(self.secrets_path, 0o600)
            except Exception:
                pass
            return self.get_sanitized_integrations()

    def get_sanitized_integrations(self):
        cfg = self.load_integrations_raw()
        next_acc = self.peek_next_mp_account(cfg)
        return {
            "mpRotationMode": cfg["mpRotationMode"],
            "nextMpAccountId": next_acc["id"] if next_acc else None,
            "nextMpAccountLabel": next_acc["label"] if next_acc else None,
            "mpAccounts": [
                {
                    "id": a["id"],
                    "label": a["label"],
                    "enabled": a["enabled"],
                    "monthlyLimit": a["monthlyLimit"],
                    "accessTokenConfigured": bool(a["accessToken"]),
                    "accessTokenHint": mask_secret(a["accessToken"]),
                    "webhookSecretConfigured": bool(a["webhookSecret"]),
                    "webhookUrl": f"{self.public_panel_url}/api/webhooks/mercadopago/{a['id']}",
                }
                for a in cfg["mpAccounts"]
            ],
            "whatsapp": {
                "enabled": cfg["whatsapp"]["enabled"],
                "phoneNumberId": cfg["whatsapp"]["phoneNumberId"],
                "businessAccountId": cfg["whatsapp"]["businessAccountId"],
                "languageCode": cfg["whatsapp"]["languageCode"],
                "accessTokenConfigured": bool(cfg["whatsapp"]["accessToken"]),
                "accessTokenHint": mask_secret(cfg["whatsapp"]["accessToken"]),
                "templates": cfg["whatsapp"]["templates"],
            },
            "tracking17": {
                "enabled": cfg["tracking17"]["enabled"],
                "apiKeyConfigured": bool(cfg["tracking17"]["apiKey"]),
                "apiKeyHint": mask_secret(cfg["tracking17"]["apiKey"]),
                "webhookSecretConfigured": bool(cfg["tracking17"]["webhookSecret"]),
                "webhookUrl": f"{self.public_panel_url}/api/webhooks/tracking",
            },
            "micorreo": {
                "enabled": cfg["micorreo"]["enabled"],
                "sandbox": cfg["micorreo"]["sandbox"],
                "username": cfg["micorreo"]["username"],
                "passwordConfigured": bool(cfg["micorreo"]["password"]),
                "passwordHint": mask_secret(cfg["micorreo"]["password"]),
                "customerId": cfg["micorreo"]["customerId"],
                "originZipCode": cfg["micorreo"]["originZipCode"],
                "pedidosYaFlatPrice": cfg["micorreo"]["pedidosYaFlatPrice"],
            },
            "transferBank": cfg["transferBank"],
        }

    def quote_shipping(self, payload, catalog, store_config):
        cfg = self.load_integrations_raw()
        free_threshold = int((store_config or {}).get("freeShippingThreshold") or 120000)
        pedidosya_price = int((cfg.get("micorreo") or {}).get("pedidosYaFlatPrice") or 4900)
        return quote_shipping_options(
            cfg,
            payload.get("zipCode") or payload.get("shippingZip") or "",
            payload.get("items") or [],
            catalog,
            free_threshold=free_threshold,
            pedidosya_price=pedidosya_price,
        )

    def test_micorreo_connection(self):
        cfg = self.load_integrations_raw()
        mc = cfg.get("micorreo") or {}
        res = validate_micorreo_account(mc)
        cid = res.get("customerId") or mc.get("customerId") or ""
        if cid and cid != mc.get("customerId"):
            self.save_integrations({"micorreo": {"customerId": cid}})
        return {"ok": True, "customerId": cid}

    # ------------------------------------------------------------------
    # Rotación segura de las 4 cuentas de Mercado Pago
    # ------------------------------------------------------------------
    def _get_kv(self, db, key, default=""):
        row = db.execute("SELECT value FROM kv_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def _set_kv(self, db, key, value):
        db.execute(
            "INSERT INTO kv_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def _eligible_mp_accounts(self, cfg, require_token=False):
        out = []
        for acc in cfg["mpAccounts"]:
            if not acc.get("enabled"):
                continue
            if require_token and not acc.get("accessToken"):
                continue
            out.append(acc)
        return out

    def peek_next_mp_account(self, cfg=None):
        cfg = cfg or self.load_integrations_raw()
        eligible = self._eligible_mp_accounts(cfg, require_token=True) or self._eligible_mp_accounts(cfg, require_token=False)
        if not eligible:
            return None
        if cfg.get("mpRotationMode") == "manual_first":
            return eligible[0]
        with closing(sqlite3.connect(self.db_path)) as db:
            last_id = self._get_kv(db, "mp_last_account_id", "")
        ids = [a["id"] for a in eligible]
        if last_id in ids:
            idx = (ids.index(last_id) + 1) % len(eligible)
            return eligible[idx]
        return eligible[0]

    def select_next_mp_account(self, cfg=None):
        """Selecciona y persiste la siguiente cuenta de Mercado Pago en la rotación."""
        cfg = cfg or self.load_integrations_raw()
        with self.lock:
            eligible = self._eligible_mp_accounts(cfg, require_token=True) or self._eligible_mp_accounts(cfg, require_token=False)
            if not eligible:
                return None
            with closing(sqlite3.connect(self.db_path)) as db, db:
                if cfg.get("mpRotationMode") == "manual_first":
                    chosen = eligible[0]
                else:
                    last_id = self._get_kv(db, "mp_last_account_id", "")
                    ids = [a["id"] for a in eligible]
                    if last_id in ids:
                        chosen = eligible[(ids.index(last_id) + 1) % len(eligible)]
                    else:
                        chosen = eligible[0]
                self._set_kv(db, "mp_last_account_id", chosen["id"])
                return chosen

    def toggle_mp_account(self, account_id, enabled):
        return self.save_integrations({"mpAccounts": [{"id": account_id, "enabled": bool(enabled)}]})

    # ------------------------------------------------------------------
    # Notificaciones: Telegram (dueño) + WhatsApp Cloud API (cliente)
    # ------------------------------------------------------------------
    def _notify_owner_telegram(self, text):
        if callable(self.telegram_notifier):
            try:
                self.telegram_notifier(text)
            except Exception as err:
                print(f"[Orders] Error notificando por Telegram: {err}", flush=True)

    def _log_event(self, db, order_id, event_type, detail):
        db.execute(
            "INSERT INTO order_events(order_id, created_at, event_type, detail) VALUES(?, ?, ?, ?)",
            (order_id, now_iso(), event_type, str(detail)[:1000]),
        )

    def send_whatsapp_template(self, to_phone, template_key, body_params):
        cfg = self.load_integrations_raw()["whatsapp"]
        phone = normalize_ar_whatsapp_phone(to_phone)
        template_name = cfg["templates"].get(template_key, template_key)
        if not phone:
            return {"sent": False, "reason": "invalid_phone"}
        if not cfg.get("enabled") or not cfg.get("accessToken") or not cfg.get("phoneNumberId"):
            return {"sent": False, "reason": "whatsapp_not_configured", "template": template_name}

        url = f"https://graph.facebook.com/v21.0/{cfg['phoneNumberId']}/messages"
        payload = {
            "messaging_product": "whatsapp",
            "to": phone,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": cfg.get("languageCode", "es_AR")},
                "components": [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": str(p)} for p in body_params],
                    }
                ],
            },
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {cfg['accessToken']}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return {"sent": True, "template": template_name, "response": data}
        except Exception as err:
            return {"sent": False, "reason": str(err), "template": template_name}

    # ------------------------------------------------------------------
    # Integración Mercado Pago + 17TRACK
    # ------------------------------------------------------------------
    def _create_mp_preference(self, account, order):
        token = account.get("accessToken", "").strip()
        if not token:
            return {"mode": "pending_credentials", "initPoint": None, "preferenceId": None}

        items = []
        for it in order["items"]:
            items.append({
                "id": str(it["id"]),
                "title": str(it["name"])[:250],
                "quantity": int(it["qty"]),
                "currency_id": "ARS",
                "unit_price": float(it["unitPrice"]),
            })
        if order["shippingCost"] > 0:
            items.append({
                "id": "shipping",
                "title": f"Envío ({order['shippingMethod']})",
                "quantity": 1,
                "currency_id": "ARS",
                "unit_price": float(order["shippingCost"]),
            })

        body = {
            "items": items,
            "external_reference": order["id"],
            "payer": {
                "name": order["customerName"],
                "email": order["customerEmail"] or "cliente@misswapas.com.ar",
            },
            "notification_url": f"{self.public_panel_url}/api/webhooks/mercadopago/{account['id']}",
            "back_urls": {
                "success": f"{self.store_url}/pago?order={order['orderNumber']}&status=approved",
                "pending": f"{self.store_url}/pago?order={order['orderNumber']}&status=pending",
                "failure": f"{self.store_url}/pago?order={order['orderNumber']}&status=failure",
            },
            "auto_return": "approved",
            "statement_descriptor": "MISS WAPAS",
        }
        req = urllib.request.Request(
            "https://api.mercadopago.com/checkout/preferences",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return {
                    "mode": "live",
                    "preferenceId": data.get("id"),
                    "initPoint": data.get("init_point"),
                    "sandboxInitPoint": data.get("sandbox_init_point"),
                }
        except Exception as err:
            return {"mode": "error", "error": str(err), "initPoint": None, "preferenceId": None}

    def _register_17track(self, tracking_code, carrier="Correo Argentino"):
        t17 = self.load_integrations_raw()["tracking17"]
        if not t17.get("enabled") or not t17.get("apiKey"):
            return {"registered": False, "reason": "17track_not_configured"}
        # 17TRACK carrier code 1021 = Correo Argentino (si no coincide, 17TRACK auto-detecta)
        item = {"number": str(tracking_code).strip()}
        if "correo" in str(carrier or "").lower():
            item["carrier"] = 1021
        req = urllib.request.Request(
            "https://api.17track.net/track/v2.2/register",
            data=json.dumps([item]).encode("utf-8"),
            headers={
                "17token": t17["apiKey"],
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return {"registered": True, "response": data}
        except Exception as err:
            return {"registered": False, "reason": str(err)}

    # ------------------------------------------------------------------
    # CRUD y Ciclo de Vida de Pedidos
    # ------------------------------------------------------------------
    def _row_to_order(self, row, events=None):
        return {
            "id": row[0],
            "orderNumber": row[1],
            "createdAt": row[2],
            "updatedAt": row[3],
            "status": row[4],
            "paymentMethod": row[5],
            "paymentStatus": row[6],
            "mpAccountId": row[7],
            "mpPreferenceId": row[8],
            "mpPaymentId": row[9],
            "customerName": row[10],
            "customerPhone": row[11],
            "customerEmail": row[12],
            "shippingCity": row[13],
            "shippingProvince": row[14],
            "shippingAddress": row[15],
            "shippingMethod": row[16],
            "carrier": row[17],
            "trackingCode": row[18],
            "trackingUrl": row[19],
            "subtotal": row[20],
            "discount": row[21],
            "shippingCost": row[22],
            "total": row[23],
            "items": json.loads(row[24] or "[]"),
            "notifiedFlags": json.loads(row[25] or "{}"),
            "events": events or [],
        }

    def list_orders(self, limit=50):
        with closing(sqlite3.connect(self.db_path)) as db:
            rows = db.execute(
                "SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
            out = []
            for r in rows:
                ev_rows = db.execute(
                    "SELECT created_at, event_type, detail FROM order_events WHERE order_id=? ORDER BY id DESC LIMIT 10",
                    (r[0],),
                ).fetchall()
                events = [{"createdAt": e[0], "type": e[1], "detail": e[2]} for e in ev_rows]
                out.append(self._row_to_order(r, events))
            return out

    def get_order(self, order_ref):
        ref = str(order_ref or "").strip()
        with closing(sqlite3.connect(self.db_path)) as db:
            row = db.execute(
                "SELECT * FROM orders WHERE id=? OR UPPER(order_number)=UPPER(?)",
                (ref, ref),
            ).fetchone()
            if not row:
                return None
            ev_rows = db.execute(
                "SELECT created_at, event_type, detail FROM order_events WHERE order_id=? ORDER BY id DESC LIMIT 20",
                (row[0],),
            ).fetchall()
            events = [{"createdAt": e[0], "type": e[1], "detail": e[2]} for e in ev_rows]
            return self._row_to_order(row, events)

    def create_order(self, payload, catalog, store_config):
        """Crea un pedido real recalculando SIEMPRE precios en servidor."""
        raw_items = payload.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("El pedido debe incluir al menos un producto.")

        customer_name = str(payload.get("customerName") or "").strip()
        customer_phone = normalize_ar_whatsapp_phone(payload.get("customerPhone") or "")
        if not customer_name or not customer_phone:
            raise ValueError("Nombre y teléfono de WhatsApp son obligatorios.")

        catalog_by_id = {str(p.get("id")): p for p in (catalog or [])}
        items = []
        subtotal = 0
        for raw in raw_items:
            pid = str(raw.get("id") or "").strip()
            qty = max(1, min(20, int(raw.get("qty") or 1)))
            prod = catalog_by_id.get(pid)
            if not prod:
                raise ValueError(f"Producto no encontrado en el catálogo oficial: {pid}")
            if not prod.get("stock", True):
                raise ValueError(f"El producto '{prod.get('nombre')}' figura sin stock.")
            unit_price = int(prod.get("precio") or 0)
            line_total = unit_price * qty
            subtotal += line_total
            items.append({
                "id": pid,
                "name": prod.get("nombre") or pid,
                "qty": qty,
                "unitPrice": unit_price,
                "lineTotal": line_total,
            })

        payment_method = str(payload.get("paymentMethod") or "mercadopago").strip().lower()
        if payment_method not in ("mercadopago", "transferencia"):
            payment_method = "mercadopago"

        discount_pct = int(store_config.get("transferDiscountPercent") or 15)
        discount = int(round(subtotal * (discount_pct / 100.0))) if payment_method == "transferencia" else 0

        cfg = self.load_integrations_raw()
        free_threshold = int(store_config.get("freeShippingThreshold") or 120000)
        shipping_method = str(payload.get("shippingMethod") or "Correo Argentino").strip()
        shipping_method_id = str(payload.get("shippingMethodId") or "").strip()
        shipping_zip = str(payload.get("shippingZip") or "").strip()

        if shipping_method_id and shipping_zip:
            quote = self.quote_shipping({"zipCode": shipping_zip, "items": raw_items}, catalog, store_config)
            opt = next((o for o in quote["options"] if o["id"] == shipping_method_id), None)
            if opt:
                shipping_cost = int(opt["price"])
                shipping_method = opt["label"]
            else:
                shipping_cost = 0 if subtotal >= free_threshold else int(payload.get("shippingCost") or 0)
        else:
            shipping_cost = 0 if subtotal >= free_threshold else int(payload.get("shippingCost") or 0)
        if shipping_cost < 0 or shipping_cost > 80000:
            shipping_cost = 0
        total = max(0, subtotal - discount + shipping_cost)

        with self.lock:
            with closing(sqlite3.connect(self.db_path)) as db, db:
                seq = int(self._get_kv(db, "order_seq", "1000")) + 1
                self._set_kv(db, "order_seq", str(seq))
                order_number = f"MW-{seq}"
                order_id = f"ord_{seq}_{int(datetime.now().timestamp())}"

        mp_account = self.select_next_mp_account(cfg) if payment_method == "mercadopago" else None
        mp_account_id = mp_account["id"] if mp_account else None

        ts = now_iso()
        initial_status = "pending_transfer" if payment_method == "transferencia" else "pending_payment"
        order_obj = {
            "id": order_id,
            "orderNumber": order_number,
            "createdAt": ts,
            "updatedAt": ts,
            "status": initial_status,
            "paymentMethod": payment_method,
            "paymentStatus": "pending",
            "mpAccountId": mp_account_id,
            "mpPreferenceId": None,
            "mpPaymentId": None,
            "customerName": customer_name,
            "customerPhone": customer_phone,
            "customerEmail": str(payload.get("customerEmail") or "").strip(),
            "shippingCity": str(payload.get("shippingCity") or "").strip(),
            "shippingProvince": str(payload.get("shippingProvince") or "").strip(),
            "shippingAddress": str(payload.get("shippingAddress") or "").strip(),
            "shippingMethod": shipping_method,
            "carrier": "PedidosYa" if "pedidosya" in shipping_method.lower() else "Correo Argentino",
            "trackingCode": "",
            "trackingUrl": "",
            "subtotal": subtotal,
            "discount": discount,
            "shippingCost": shipping_cost,
            "total": total,
            "items": items,
            "notifiedFlags": {},
        }

        mp_result = None
        if payment_method == "mercadopago" and mp_account:
            mp_result = self._create_mp_preference(mp_account, order_obj)
            order_obj["mpPreferenceId"] = mp_result.get("preferenceId")

        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                """
                INSERT INTO orders VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    order_obj["id"], order_obj["orderNumber"], order_obj["createdAt"], order_obj["updatedAt"],
                    order_obj["status"], order_obj["paymentMethod"], order_obj["paymentStatus"],
                    order_obj["mpAccountId"], order_obj["mpPreferenceId"], order_obj["mpPaymentId"],
                    order_obj["customerName"], order_obj["customerPhone"], order_obj["customerEmail"],
                    order_obj["shippingCity"], order_obj["shippingProvince"], order_obj["shippingAddress"],
                    order_obj["shippingMethod"], order_obj["carrier"], order_obj["trackingCode"],
                    order_obj["trackingUrl"], order_obj["subtotal"], order_obj["discount"],
                    order_obj["shippingCost"], order_obj["total"], json.dumps(items, ensure_ascii=False),
                    json.dumps({}, ensure_ascii=False),
                ),
            )
            self._log_event(
                db,
                order_obj["id"],
                "created",
                f"Orden {order_number} ({payment_method}) por ${total:,} ARS"
                + (f" · Cuenta MP: {mp_account['label']} ({mp_account_id})" if mp_account else ""),
            )

        items_txt = ", ".join(f"{it['qty']}x {it['name']}" for it in items)
        if payment_method == "transferencia":
            tb = cfg["transferBank"]
            wa_res = self.send_whatsapp_template(
                customer_phone,
                "transfer_pending",
                [customer_name, order_number, f"${total:,}", tb.get("alias") or "MISS.WAPAS.OK"],
            )
            with closing(sqlite3.connect(self.db_path)) as db, db:
                self._log_event(db, order_obj["id"], "whatsapp_transfer_pending", json.dumps(wa_res, ensure_ascii=False))
            self._notify_owner_telegram(
                f"NUEVO PEDIDO POR TRANSFERENCIA {order_number}\n"
                f"Cliente: {customer_name} (WA: +{customer_phone})\n"
                f"Productos: {items_txt}\n"
                f"Total con 15% OFF: ${total:,} ARS\n"
                f"Envío: {shipping_method} ({order_obj['shippingCity']}, {order_obj['shippingProvince']})\n"
                f"Cuando entre la plata, decime: 'Aprobá el pedido {order_number}'."
            )
        else:
            self._notify_owner_telegram(
                f"NUEVO PEDIDO MERCADO PAGO {order_number} (pendiente de pago)\n"
                f"Cuenta asignada: {mp_account['label'] if mp_account else 'Sin cuenta'}\n"
                f"Cliente: {customer_name} (WA: +{customer_phone})\n"
                f"Productos: {items_txt}\n"
                f"Total: ${total:,} ARS"
            )

        return {
            "order": order_obj,
            "mercadopago": mp_result,
            "transferBank": cfg["transferBank"] if payment_method == "transferencia" else None,
        }

    def confirm_payment(self, order_ref, mp_payment_id=None, source="manual"):
        order = self.get_order(order_ref)
        if not order:
            raise ValueError("Pedido no encontrado.")
        flags = dict(order.get("notifiedFlags") or {})
        if order["paymentStatus"] == "paid" and flags.get("confirmed"):
            return order

        wa_res = self.send_whatsapp_template(
            order["customerPhone"],
            "order_confirmed",
            [order["customerName"], order["orderNumber"], f"${order['total']:,}"],
        )
        flags["confirmed"] = True
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                """
                UPDATE orders
                SET status='paid', payment_status='paid', mp_payment_id=COALESCE(?, mp_payment_id),
                    updated_at=?, notified_flags_json=?
                WHERE id=?
                """,
                (mp_payment_id, now_iso(), json.dumps(flags), order["id"]),
            )
            self._log_event(db, order["id"], "payment_confirmed", f"Origen: {source} · WA: {wa_res.get('sent')} ({wa_res.get('reason', 'ok')})")

        self._notify_owner_telegram(
            f"PAGO CONFIRMADO {order['orderNumber']} ({source})\n"
            f"Cliente: {order['customerName']} · Total: ${order['total']:,} ARS\n"
            f"Ya podés despachar y pasarme el seguimiento con: 'Pedido {order['orderNumber']} tracking ...'"
        )
        return self.get_order(order["id"])

    def attach_tracking(self, order_ref, carrier, tracking_code="", tracking_url=""):
        order = self.get_order(order_ref)
        if not order:
            raise ValueError("Pedido no encontrado.")
        carrier_clean = str(carrier or order.get("carrier") or "Correo Argentino").strip()
        code_clean = str(tracking_code or "").strip()
        url_clean = str(tracking_url or "").strip()
        if not code_clean and not url_clean:
            raise ValueError("Debés indicar un código de seguimiento o un link de seguimiento.")

        if not url_clean and "correo" in carrier_clean.lower() and code_clean:
            url_clean = f"https://www.correoargentino.com.ar/formularios/e-commerce?id={urllib.parse.quote(code_clean)}"

        t17_res = None
        if "correo" in carrier_clean.lower() and code_clean:
            t17_res = self._register_17track(code_clean, carrier_clean)

        wa_res = self.send_whatsapp_template(
            order["customerPhone"],
            "order_shipped",
            [order["customerName"], order["orderNumber"], carrier_clean, url_clean or code_clean],
        )
        flags = dict(order.get("notifiedFlags") or {})
        flags["shipped"] = True
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                """
                UPDATE orders
                SET status='shipped', carrier=?, tracking_code=?, tracking_url=?,
                    updated_at=?, notified_flags_json=?
                WHERE id=?
                """,
                (carrier_clean, code_clean, url_clean, now_iso(), json.dumps(flags), order["id"]),
            )
            self._log_event(
                db,
                order["id"],
                "tracking_attached",
                f"{carrier_clean} · {code_clean or url_clean} · 17TRACK: {t17_res} · WA: {wa_res.get('sent')}",
            )

        self._notify_owner_telegram(
            f"SEGUIMIENTO CARGADO {order['orderNumber']}\n"
            f"Correo: {carrier_clean}\n"
            f"Seguimiento: {url_clean or code_clean}\n"
            f"WhatsApp cliente: {'Enviado' if wa_res.get('sent') else 'Pendiente de credenciales Meta'}"
        )
        return self.get_order(order["id"])

    def update_delivery_milestone(self, order_ref, milestone, detail="", source="manual"):
        """Dispara avisos de 'near_delivery' (pedido cerca) o 'delivered' (entregado) sin duplicados."""
        if milestone not in ("near_delivery", "delivered"):
            raise ValueError("Estado inválido. Usá 'near_delivery' o 'delivered'.")
        order = self.get_order(order_ref)
        if not order:
            raise ValueError("Pedido no encontrado.")
        flags = dict(order.get("notifiedFlags") or {})
        if flags.get(milestone):
            return order

        if milestone == "near_delivery":
            wa_res = self.send_whatsapp_template(
                order["customerPhone"],
                "order_near",
                [order["customerName"], order["orderNumber"], order.get("carrier") or "Correo"],
            )
            owner_msg = (
                f"PEDIDO CERCA / EN REPARTO {order['orderNumber']}\n"
                f"Cliente: {order['customerName']} · {order.get('carrier')}\n"
                f"{detail or 'El correo informó que el paquete está en distribución.'}"
            )
        else:
            wa_res = self.send_whatsapp_template(
                order["customerPhone"],
                "order_delivered",
                [order["customerName"], order["orderNumber"]],
            )
            owner_msg = (
                f"PEDIDO ENTREGADO {order['orderNumber']}\n"
                f"Cliente: {order['customerName']} · {order.get('carrier')}\n"
                f"{detail or 'Alguien recibió el pedido correctamente.'}"
            )

        flags[milestone] = True
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                "UPDATE orders SET status=?, updated_at=?, notified_flags_json=? WHERE id=?",
                (milestone, now_iso(), json.dumps(flags), order["id"]),
            )
            self._log_event(
                db,
                order["id"],
                milestone,
                f"Origen: {source} · {detail} · WA: {wa_res.get('sent')}",
            )

        self._notify_owner_telegram(owner_msg)
        return self.get_order(order["id"])

    # ------------------------------------------------------------------
    # Webhooks entrantes: Mercado Pago (por cuenta) y 17TRACK
    # ------------------------------------------------------------------
    def handle_mp_webhook(self, account_id, headers, query_params, body_dict):
        cfg = self.load_integrations_raw()
        account = next((a for a in cfg["mpAccounts"] if a["id"] == account_id), None)
        if not account:
            return {"ok": False, "status": 404, "error": "Cuenta MP inexistente"}

        data_id = (
            (body_dict.get("data") or {}).get("id")
            or query_params.get("data.id")
            or query_params.get("id")
        )
        if not verify_mp_signature(
            headers.get("X-Signature") or headers.get("x-signature"),
            headers.get("X-Request-Id") or headers.get("x-request-id"),
            data_id,
            account.get("webhookSecret", ""),
        ):
            return {"ok": False, "status": 401, "error": "Firma Mercado Pago inválida"}

        if not data_id or not account.get("accessToken"):
            return {"ok": True, "status": 200, "ignored": True}

        req = urllib.request.Request(
            f"https://api.mercadopago.com/v1/payments/{urllib.parse.quote(str(data_id))}",
            headers={"Authorization": f"Bearer {account['accessToken']}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                payment = json.loads(resp.read().decode("utf-8"))
        except Exception as err:
            return {"ok": False, "status": 502, "error": f"Error consultando pago en MP: {err}"}

        ext_ref = payment.get("external_reference")
        if payment.get("status") == "approved" and ext_ref:
            order = self.get_order(ext_ref)
            if order:
                self.confirm_payment(order["id"], mp_payment_id=str(data_id), source=f"Mercado Pago ({account['label']})")
                return {"ok": True, "status": 200, "orderNumber": order["orderNumber"], "paymentStatus": "approved"}
        return {"ok": True, "status": 200, "paymentStatus": payment.get("status")}

    def handle_17track_webhook(self, headers, raw_body_bytes):
        t17 = self.load_integrations_raw()["tracking17"]
        sign = headers.get("sign") or headers.get("Sign") or ""
        if not verify_17track_signature(raw_body_bytes, sign, t17.get("webhookSecret", "")):
            return {"ok": False, "status": 401, "error": "Firma 17TRACK inválida"}

        try:
            payload = json.loads(raw_body_bytes.decode("utf-8"))
        except Exception:
            return {"ok": False, "status": 400, "error": "JSON inválido"}

        data = payload.get("data") or {}
        number = str(data.get("number") or "").strip()
        track_info = data.get("track_info") or {}
        latest_status = (track_info.get("latest_status") or {}).get("status") or ""
        latest_desc = ((track_info.get("latest_event") or {}).get("description")) or ""
        milestone = map_17track_status(latest_status)

        if not number or milestone not in ("near_delivery", "delivered"):
            return {"ok": True, "status": 200, "ignored": True}

        with closing(sqlite3.connect(self.db_path)) as db:
            row = db.execute("SELECT id FROM orders WHERE tracking_code=?", (number,)).fetchone()
        if not row:
            return {"ok": True, "status": 200, "ignored": "order_not_found"}

        updated = self.update_delivery_milestone(row[0], milestone, detail=latest_desc, source="17TRACK")
        return {"ok": True, "status": 200, "orderNumber": updated["orderNumber"], "statusApplied": milestone}
