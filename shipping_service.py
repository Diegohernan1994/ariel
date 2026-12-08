"""Cotizador de envíos para Miss Wapas: MiCorreo API (/micorreo/v1) + tarifario de referencia por peso/zona + PedidosYa Córdoba."""
import base64
import json
import math
import re
import urllib.error
import urllib.request


MICORREO_PROD_URL = "https://api.correoargentino.com.ar/micorreo/v1"
MICORREO_TEST_URL = "https://apitest.correoargentino.com.ar/micorreo/v1"


def normalize_zip(zip_code):
    digits = re.sub(r"\D+", "", str(zip_code or ""))
    return digits[:4]


def is_cordoba_capital_zip(zip_code):
    z = normalize_zip(zip_code)
    if len(z) != 4:
        return False
    n = int(z)
    return 5000 <= n <= 5023


def classify_ar_zone(zip_code):
    """Clasifica CP argentino en 1 (Regional/Córdoba), 2 (Centro/AMBA/Cuyo/Litoral) o 3 (NOA/NEA/Patagonia)."""
    z = normalize_zip(zip_code)
    if len(z) != 4:
        return 2
    n = int(z)
    if 5000 <= n <= 5999:
        return 1
    if (1000 <= n <= 3699) or (6000 <= n <= 8299):
        return 2
    return 3


def estimate_item_parcel(product):
    """Estima peso (g) y dimensiones (cm) por producto o categoría."""
    if not isinstance(product, dict):
        return {"weight": 1200, "length": 40, "width": 30, "height": 14}
    if product.get("weightGrams"):
        return {
            "weight": max(200, int(product.get("weightGrams") or 1200)),
            "length": max(10, int(product.get("lengthCm") or 40)),
            "width": max(10, int(product.get("widthCm") or 30)),
            "height": max(5, int(product.get("heightCm") or 14)),
        }
    cat = str(product.get("categoria") or "").lower()
    name = str(product.get("nombre") or "").lower()
    if "pack" in name or "combo" in cat:
        return {"weight": 4200, "length": 52, "width": 42, "height": 24}
    if "acolchado" in cat or "topper" in cat or "edred" in name or "nordic" in name:
        return {"weight": 2400, "length": 48, "width": 38, "height": 18}
    if "sabana" in cat or "sábana" in cat or "toalla" in cat or "cover" in cat or "cubrecolch" in cat:
        return {"weight": 1150, "length": 36, "width": 28, "height": 8}
    return {"weight": 1200, "length": 45, "width": 34, "height": 14}


def consolidate_cart_parcel(items, catalog):
    """Consolida los bultos del carrito para cotizar en Correo Argentino."""
    by_id = {str(p.get("id")): p for p in (catalog or [])}
    total_weight = 0
    max_len = 25
    max_wid = 20
    total_height = 0
    for raw in items or []:
        pid = str(raw.get("id") or "")
        qty = max(1, min(20, int(raw.get("qty") or 1)))
        parcel = estimate_item_parcel(by_id.get(pid))
        total_weight += parcel["weight"] * qty
        max_len = max(max_len, parcel["length"])
        max_wid = max(max_wid, parcel["width"])
        total_height += parcel["height"] * qty

    total_weight = max(500, min(25000, total_weight or 1200))
    total_height = max(8, min(60, total_height or 14))
    max_len = min(70, max_len)
    max_wid = min(60, max_wid)
    vol_kg = (max_len * max_wid * total_height) / 6000.0
    billable_kg = max(total_weight / 1000.0, vol_kg)
    return {
        "weight": int(total_weight),
        "length": int(max_len),
        "width": int(max_wid),
        "height": int(total_height),
        "billableKg": round(billable_kg, 2),
    }


def fallback_micorreo_rates(dest_zip, billable_kg):
    """Tarifario de referencia PAQ.AR Clásico (MiCorreo) por zona y peso facturable."""
    zone = classify_ar_zone(dest_zip)
    z_idx = zone - 1  # 0, 1, 2
    if billable_kg <= 1.0:
        suc = [7200, 7500, 7900][z_idx]
        dom = [10500, 10900, 11400][z_idx]
    elif billable_kg <= 3.0:
        suc = [10800, 12400, 14200][z_idx]
        dom = [13900, 15600, 17400][z_idx]
    elif billable_kg <= 5.0:
        suc = [14200, 16800, 19800][z_idx]
        dom = [16900, 18950, 20900][z_idx]
    elif billable_kg <= 10.0:
        suc = [19500, 23200, 26900][z_idx]
        dom = [22900, 26500, 30400][z_idx]
    else:
        suc = [25900, 30900, 35900][z_idx]
        dom = [29900, 34900, 39900][z_idx]
    return {"sucursal": suc, "domicilio": dom, "zone": zone}


def _micorreo_base_url(cfg):
    return MICORREO_TEST_URL if cfg.get("sandbox") else MICORREO_PROD_URL


def fetch_micorreo_token(cfg):
    user = str(cfg.get("username") or "").strip()
    pw = str(cfg.get("password") or "").strip()
    if not user or not pw:
        raise ValueError("Faltan usuario y contraseña de MiCorreo.")
    creds = base64.b64encode(f"{user}:{pw}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        f"{_micorreo_base_url(cfg)}/token",
        data=b"{}",
        headers={
            "Authorization": f"Basic {creds}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    token = data.get("token") or (data.get("data") or {}).get("token")
    if not token:
        raise ValueError("MiCorreo no devolvió token de sesión.")
    return token


def validate_micorreo_account(cfg):
    """Obtiene token y valida usuario para recuperar customerId desde MiCorreo."""
    token = fetch_micorreo_token(cfg)
    email = str(cfg.get("username") or "").strip()
    req = urllib.request.Request(
        f"{_micorreo_base_url(cfg)}/users/validate",
        data=json.dumps({"email": email}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    cid = data.get("customerId") or (data.get("data") or {}).get("customerId") or ""
    return {"token": token, "customerId": str(cid).strip(), "raw": data}


def fetch_micorreo_rates_live(cfg, dest_zip, parcel):
    token = fetch_micorreo_token(cfg)
    customer_id = str(cfg.get("customerId") or "").strip()
    if not customer_id:
        val = validate_micorreo_account(cfg)
        customer_id = val.get("customerId", "")
    if not customer_id:
        raise ValueError("Falta customerId de MiCorreo.")

    origin_zip = normalize_zip(cfg.get("originZipCode") or "5000") or "5000"
    payload = {
        "customerId": customer_id,
        "postalCodeOrigin": origin_zip,
        "postalCodeDestination": normalize_zip(dest_zip),
        "dimensions": [
            {
                "length": int(parcel["length"]),
                "width": int(parcel["width"]),
                "height": int(parcel["height"]),
                "weight": int(parcel["weight"]),
            }
        ],
    }
    req = urllib.request.Request(
        f"{_micorreo_base_url(cfg)}/rates",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    rates_list = data if isinstance(data, list) else (data.get("rates") or data.get("data") or [])
    suc_price = None
    dom_price = None
    for item in rates_list:
        if not isinstance(item, dict):
            continue
        dtype = str(item.get("deliveredType") or "").upper()
        ptype = str(item.get("productType") or "CP").upper()
        price = item.get("price")
        if price is None:
            continue
        rounded = int(math.ceil(float(price)))
        # Priorizar Clásico (CP) frente a Expreso
        if dtype == "S" and (suc_price is None or ptype == "CP"):
            suc_price = rounded
        elif dtype == "D" and (dom_price is None or ptype == "CP"):
            dom_price = rounded
    return {"sucursal": suc_price, "domicilio": dom_price, "raw": rates_list}


def quote_shipping_options(cfg, dest_zip, items, catalog, free_threshold=120000, pedidosya_price=4900):
    """Devuelve opciones de envío reales (MiCorreo API o tarifario de referencia) + envío gratis."""
    clean_zip = normalize_zip(dest_zip)
    by_id = {str(p.get("id")): p for p in (catalog or [])}
    subtotal = 0
    for raw in items or []:
        prod = by_id.get(str(raw.get("id") or ""))
        if prod:
            qty = max(1, min(20, int(raw.get("qty") or 1)))
            subtotal += int(prod.get("precio") or 0) * qty

    parcel = consolidate_cart_parcel(items, catalog)
    ref = fallback_micorreo_rates(clean_zip or "1000", parcel["billableKg"])

    mode = "referencia_micorreo"
    suc_cost = ref["sucursal"]
    dom_cost = ref["domicilio"]

    mc_cfg = (cfg or {}).get("micorreo") or {}
    if clean_zip and mc_cfg.get("enabled") and mc_cfg.get("username") and mc_cfg.get("password"):
        try:
            live = fetch_micorreo_rates_live(mc_cfg, clean_zip, parcel)
            if live.get("sucursal") is not None:
                suc_cost = live["sucursal"]
                mode = "micorreo_live"
            if live.get("domicilio") is not None:
                dom_cost = live["domicilio"]
                mode = "micorreo_live"
        except Exception:
            mode = "referencia_micorreo"

    free_applied = subtotal >= int(free_threshold or 120000) and subtotal > 0
    cba_capital = is_cordoba_capital_zip(clean_zip)

    options = []
    if cba_capital:
        py_cost = int(pedidosya_price or 4900)
        options.append({
            "id": "pedidosya-cordoba",
            "carrier": "PedidosYa",
            "label": "PedidosYa Envíos (Solo Ciudad de Córdoba)",
            "eta": "Entrega en el día (2 a 4 hs)",
            "basePrice": py_cost,
            "price": 0 if free_applied else py_cost,
            "free": free_applied,
        })

    options.extend([
        {
            "id": "correo-domicilio",
            "carrier": "Correo Argentino",
            "label": "Correo Argentino a Domicilio (PAQ.AR Clásico)",
            "eta": "Dentro de los 7 días hábiles según correo",
            "basePrice": dom_cost,
            "price": 0 if free_applied else dom_cost,
            "free": free_applied,
        },
        {
            "id": "correo-sucursal",
            "carrier": "Correo Argentino",
            "label": "Retiro en Sucursal Correo Argentino (PAQ.AR)",
            "eta": "2 a 5 días hábiles",
            "basePrice": suc_cost,
            "price": 0 if free_applied else suc_cost,
            "free": free_applied,
        },
    ])

    return {
        "ok": True,
        "mode": mode,
        "zipCode": clean_zip,
        "zone": ref["zone"],
        "isCordobaCapital": cba_capital,
        "freeShippingApplied": free_applied,
        "parcel": parcel,
        "options": options,
    }
