"""Gestión de cuentas de compradores, sesiones, seguimiento de pedidos y reclamos con fotos."""
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from PIL import Image

from orders_service import normalize_ar_whatsapp_phone

CORDOBA_TZ = ZoneInfo("America/Argentina/Cordoba")
SESSION_DAYS = 30
MAX_CLAIM_IMAGE_BYTES = 10 * 1024 * 1024
MAX_CLAIM_IMAGES = 4


def now_iso():
    return datetime.now(CORDOBA_TZ).isoformat()


def _hash_password(password, salt_hex=None):
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"pbkdf2_sha256${salt.hex()}${dk.hex()}"


def _verify_password(password, stored):
    try:
        algo, salt_hex, hash_hex = str(stored or "").split("$", 2)
        if algo != "pbkdf2_sha256":
            return False
        candidate = _hash_password(password, salt_hex)
        return hmac.compare_digest(candidate, stored)
    except Exception:
        return False


def _hash_token(token):
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _normalize_email(email):
    return str(email or "").strip().lower()


class CustomersService:
    def __init__(self, data_dir, public_panel_url="", telegram_notifier=None):
        self.data_dir = data_dir
        self.public_panel_url = (public_panel_url or "https://ariel.gdtwo.com").rstrip("/")
        self.telegram_notifier = telegram_notifier
        self.db_path = os.path.join(data_dir, "customers.sqlite3")
        self.claim_images_dir = os.path.join(data_dir, "claim_images")
        self.lock = threading.Lock()
        self._init_db()

    def _init_db(self):
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.claim_images_dir, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS customers (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    full_name TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    dni TEXT DEFAULT '',
                    province TEXT DEFAULT '',
                    city TEXT DEFAULT '',
                    address TEXT DEFAULT '',
                    postal_code TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS customer_sessions (
                    token_hash TEXT PRIMARY KEY,
                    customer_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS customer_claims (
                    id TEXT PRIMARY KEY,
                    customer_id TEXT NOT NULL,
                    customer_name TEXT NOT NULL,
                    customer_email TEXT NOT NULL,
                    customer_phone TEXT NOT NULL,
                    order_number TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    description TEXT NOT NULL,
                    images_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'open',
                    admin_note TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def _row_to_customer(self, row):
        return {
            "id": row[0],
            "email": row[1],
            "fullName": row[3],
            "phone": row[4],
            "dni": row[5] or "",
            "province": row[6] or "",
            "city": row[7] or "",
            "address": row[8] or "",
            "postalCode": row[9] or "",
            "createdAt": row[10],
            "updatedAt": row[11],
        }

    def _row_to_claim(self, row):
        return {
            "id": row[0],
            "customerId": row[1],
            "customerName": row[2],
            "customerEmail": row[3],
            "customerPhone": row[4],
            "orderNumber": row[5],
            "reason": row[6],
            "description": row[7],
            "images": json.loads(row[8] or "[]"),
            "status": row[9],
            "adminNote": row[10] or "",
            "createdAt": row[11],
            "updatedAt": row[12],
        }

    def _create_session(self, db, customer_id):
        raw_token = secrets.token_urlsafe(32)
        now = datetime.now(CORDOBA_TZ)
        expires = now + timedelta(days=SESSION_DAYS)
        db.execute(
            "INSERT INTO customer_sessions(token_hash, customer_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (_hash_token(raw_token), customer_id, now.isoformat(), expires.isoformat()),
        )
        return raw_token

    def register(self, payload):
        email = _normalize_email(payload.get("email"))
        password = str(payload.get("password") or "")
        full_name = str(payload.get("fullName") or "").strip()
        phone = normalize_ar_whatsapp_phone(payload.get("phone") or "")

        if not email or "@" not in email or "." not in email.split("@")[-1]:
            raise ValueError("Ingresá un email válido.")
        if len(password) < 6:
            raise ValueError("La contraseña debe tener al menos 6 caracteres.")
        if len(full_name) < 2:
            raise ValueError("Ingresá tu nombre y apellido.")
        if not phone:
            raise ValueError("Ingresá un número de WhatsApp válido.")

        cid = "cust_" + uuid.uuid4().hex[:12]
        ts = now_iso()
        pw_hash = _hash_password(password)

        with self.lock:
            with closing(sqlite3.connect(self.db_path)) as db, db:
                existing = db.execute("SELECT id FROM customers WHERE email=?", (email,)).fetchone()
                if existing:
                    raise ValueError("Ya existe una cuenta registrada con ese email. Iniciá sesión.")
                db.execute(
                    """
                    INSERT INTO customers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        email,
                        pw_hash,
                        full_name,
                        phone,
                        str(payload.get("dni") or "").strip(),
                        str(payload.get("province") or "").strip(),
                        str(payload.get("city") or "").strip(),
                        str(payload.get("address") or "").strip(),
                        str(payload.get("postalCode") or "").strip(),
                        ts,
                        ts,
                    ),
                )
                token = self._create_session(db, cid)
                row = db.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        return {"customer": self._row_to_customer(row), "token": token}

    def login(self, email, password):
        norm_email = _normalize_email(email)
        pw = str(password or "")
        if not norm_email or not pw:
            raise ValueError("Ingresá tu email y contraseña.")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            row = db.execute("SELECT * FROM customers WHERE email=?", (norm_email,)).fetchone()
            if not row or not _verify_password(pw, row[2]):
                raise ValueError("Email o contraseña incorrectos.")
            token = self._create_session(db, row[0])
        return {"customer": self._row_to_customer(row), "token": token}

    def logout(self, token):
        if not token:
            return
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("DELETE FROM customer_sessions WHERE token_hash=?", (_hash_token(token),))

    def get_customer_by_token(self, token):
        if not token:
            return None
        th = _hash_token(token)
        with closing(sqlite3.connect(self.db_path)) as db:
            sess = db.execute(
                "SELECT customer_id, expires_at FROM customer_sessions WHERE token_hash=?", (th,)
            ).fetchone()
            if not sess:
                return None
            if datetime.fromisoformat(sess[1]) < datetime.now(CORDOBA_TZ):
                return None
            row = db.execute("SELECT * FROM customers WHERE id=?", (sess[0],)).fetchone()
            return self._row_to_customer(row) if row else None

    def update_profile(self, customer_id, payload):
        with self.lock:
            with closing(sqlite3.connect(self.db_path)) as db, db:
                row = db.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
                if not row:
                    raise ValueError("Cuenta no encontrada.")

                full_name = str(payload.get("fullName") or row[3]).strip()
                phone_raw = payload.get("phone")
                phone = normalize_ar_whatsapp_phone(phone_raw) if phone_raw is not None and str(phone_raw).strip() else row[4]
                if len(full_name) < 2:
                    raise ValueError("El nombre no puede quedar vacío.")
                if not phone:
                    raise ValueError("Ingresá un teléfono de WhatsApp válido.")

                new_email = _normalize_email(payload.get("email") or row[1])
                if not new_email or "@" not in new_email:
                    raise ValueError("Email inválido.")
                if new_email != row[1]:
                    dup = db.execute("SELECT id FROM customers WHERE email=? AND id!=?", (new_email, customer_id)).fetchone()
                    if dup:
                        raise ValueError("Ese email ya está usado por otra cuenta.")

                pw_hash = row[2]
                new_password = str(payload.get("newPassword") or "")
                if new_password:
                    if len(new_password) < 6:
                        raise ValueError("La nueva contraseña debe tener al menos 6 caracteres.")
                    current_pw = str(payload.get("currentPassword") or "")
                    if not _verify_password(current_pw, row[2]):
                        raise ValueError("Tu contraseña actual es incorrecta.")
                    pw_hash = _hash_password(new_password)

                db.execute(
                    """
                    UPDATE customers
                    SET email=?, password_hash=?, full_name=?, phone=?, dni=?, province=?, city=?, address=?, postal_code=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        new_email,
                        pw_hash,
                        full_name,
                        phone,
                        str(payload.get("dni") if "dni" in payload else (row[5] or "")).strip(),
                        str(payload.get("province") if "province" in payload else (row[6] or "")).strip(),
                        str(payload.get("city") if "city" in payload else (row[7] or "")).strip(),
                        str(payload.get("address") if "address" in payload else (row[8] or "")).strip(),
                        str(payload.get("postalCode") if "postalCode" in payload else (row[9] or "")).strip(),
                        now_iso(),
                        customer_id,
                    ),
                )
                updated = db.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
        return self._row_to_customer(updated)

    def delete_account(self, customer_id, password):
        with self.lock:
            with closing(sqlite3.connect(self.db_path)) as db, db:
                row = db.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
                if not row:
                    raise ValueError("Cuenta no encontrada.")
                if not _verify_password(str(password or ""), row[2]):
                    raise ValueError("Contraseña incorrecta. No se eliminó la cuenta.")
                db.execute("DELETE FROM customer_sessions WHERE customer_id=?", (customer_id,))
                db.execute("DELETE FROM customer_claims WHERE customer_id=?", (customer_id,))
                db.execute("DELETE FROM customers WHERE id=?", (customer_id,))
        return {"deleted": True}

    def list_customer_orders(self, customer, orders_service):
        if not customer or not orders_service:
            return []
        all_orders = orders_service.list_orders(limit=200)
        email = _normalize_email(customer.get("email"))
        phone = normalize_ar_whatsapp_phone(customer.get("phone"))
        matched = []
        for o in all_orders:
            o_email = _normalize_email(o.get("customerEmail"))
            o_phone = normalize_ar_whatsapp_phone(o.get("customerPhone"))
            if (email and o_email == email) or (phone and o_phone == phone):
                matched.append(o)
        return matched

    def _save_claim_image(self, filename, raw_bytes):
        if not raw_bytes or len(raw_bytes) > MAX_CLAIM_IMAGE_BYTES:
            raise ValueError("Cada imagen debe pesar menos de 10 MB.")
        try:
            img = Image.open(io.BytesIO(raw_bytes))
            img.load()
        except Exception:
            raise ValueError("Una de las fotos adjuntas no es una imagen válida (usá JPG, PNG o WebP).")
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        img.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
        out_name = f"claim-{uuid.uuid4().hex[:12]}.webp"
        img.save(os.path.join(self.claim_images_dir, out_name), format="WEBP", quality=84, method=4)
        rel = f"/api/public/claim-images/{out_name}"
        return f"{self.public_panel_url}{rel}" if self.public_panel_url else rel

    def create_claim(self, customer, order_number, reason, description, image_bytes_list):
        order_num = str(order_number or "").strip().upper()
        reason_clean = str(reason or "Producto con falla o dañado").strip()
        desc_clean = str(description or "").strip()
        if not order_num:
            raise ValueError("Indicá el número de pedido (ej: MW-1001).")
        if len(desc_clean) < 5:
            raise ValueError("Contanos brevemente qué falla o problema tiene el producto.")

        saved_urls = []
        for idx, item in enumerate((image_bytes_list or [])[:MAX_CLAIM_IMAGES]):
            fname, raw = item
            saved_urls.append(self._save_claim_image(fname or f"foto_{idx+1}.jpg", raw))

        claim_id = "clm_" + uuid.uuid4().hex[:10]
        ts = now_iso()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                """
                INSERT INTO customer_claims VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', '', ?, ?)
                """,
                (
                    claim_id,
                    customer["id"],
                    customer["fullName"],
                    customer["email"],
                    customer["phone"],
                    order_num,
                    reason_clean,
                    desc_clean,
                    json.dumps(saved_urls),
                    ts,
                    ts,
                ),
            )
            row = db.execute("SELECT * FROM customer_claims WHERE id=?", (claim_id,)).fetchone()

        if callable(self.telegram_notifier):
            try:
                self.telegram_notifier(
                    f"RECLAMO / PRODUCTO FALLADO — Pedido {order_num}\n"
                    f"Cliente: {customer['fullName']} (WA: +{customer['phone']})\n"
                    f"Motivo: {reason_clean}\n"
                    f"Detalle: {desc_clean}\n"
                    f"Fotos adjuntas: {len(saved_urls)} (podés verlas en Ariel → Pedidos y Envíos)."
                )
            except Exception:
                pass
        return self._row_to_claim(row)

    def list_customer_claims(self, customer_id):
        with closing(sqlite3.connect(self.db_path)) as db:
            rows = db.execute(
                "SELECT * FROM customer_claims WHERE customer_id=? ORDER BY created_at DESC LIMIT 30",
                (customer_id,),
            ).fetchall()
        return [self._row_to_claim(r) for r in rows]

    def list_all_claims(self, limit=50):
        with closing(sqlite3.connect(self.db_path)) as db:
            rows = db.execute(
                "SELECT * FROM customer_claims ORDER BY created_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [self._row_to_claim(r) for r in rows]

    def update_claim(self, claim_id, status, admin_note=""):
        if status not in ("open", "in_review", "resolved"):
            raise ValueError("Estado de reclamo inválido.")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            row = db.execute("SELECT id FROM customer_claims WHERE id=?", (claim_id,)).fetchone()
            if not row:
                raise ValueError("Reclamo no encontrado.")
            db.execute(
                "UPDATE customer_claims SET status=?, admin_note=?, updated_at=? WHERE id=?",
                (status, str(admin_note or "").strip(), now_iso(), claim_id),
            )
            updated = db.execute("SELECT * FROM customer_claims WHERE id=?", (claim_id,)).fetchone()
        return self._row_to_claim(updated)
