"""Herramientas de carga individual, imágenes públicas y carga masiva (CSV / Excel XLSX) del catálogo."""
import csv
import io
import os
import re
import unicodedata
import uuid
import xml.etree.ElementTree as ET
import zipfile
from PIL import Image


DEFAULT_PRODUCT_IMAGE = "/images/productos/almohada-visco-equilibrio-media.jpg"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_DIM = 1400


def strip_accents(text):
    return "".join(
        ch for ch in unicodedata.normalize("NFD", str(text or "")) if unicodedata.category(ch) != "Mn"
    )


def slugify_product_id(name):
    base = strip_accents(name).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", base).strip("-")
    return slug[:60] or f"prod-{uuid.uuid4().hex[:8]}"


def parse_ars_int(value, default=0):
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return max(0, int(round(value)))
    s = str(value).strip().replace("$", "").replace("ARS", "").replace(" ", "")
    if not s:
        return default
    # Formato argentino: 34.900 o 34.900,00
    if "," in s and "." in s:
        s = s.replace(".", "").split(",")[0]
    elif "," in s:
        parts = s.split(",")
        s = parts[0] if len(parts[-1]) <= 2 else s.replace(",", "")
    elif "." in s:
        parts = s.split(".")
        if all(len(p) == 3 for p in parts[1:]):
            s = "".join(parts)
        else:
            s = parts[0]
    digits = re.sub(r"[^\d]", "", s)
    return max(0, int(digits)) if digits else default


def parse_bool_stock(value, default=True):
    if isinstance(value, bool):
        return value
    if value is None or str(value).strip() == "":
        return default
    norm = strip_accents(str(value).strip().lower())
    if norm in ("0", "no", "false", "sin stock", "agotado", "off", "n"):
        return False
    return True


def save_product_image(images_dir, filename, raw_bytes, public_base_url=""):
    if not raw_bytes:
        raise ValueError("El archivo de imagen está vacío.")
    if len(raw_bytes) > MAX_IMAGE_BYTES:
        raise ValueError("La imagen supera el máximo permitido de 10 MB.")

    os.makedirs(images_dir, exist_ok=True)
    try:
        img = Image.open(io.BytesIO(raw_bytes))
        img.load()
    except Exception:
        raise ValueError("El archivo no es una imagen válida (usá JPG, PNG o WebP).")

    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGB")
    img.thumbnail((MAX_IMAGE_DIM, MAX_IMAGE_DIM), Image.Resampling.LANCZOS)

    base = slugify_product_id(os.path.splitext(os.path.basename(filename or "producto"))[0])[:32]
    out_name = f"{base}-{uuid.uuid4().hex[:8]}.webp"
    out_path = os.path.join(images_dir, out_name)
    img.save(out_path, format="WEBP", quality=86, method=4)

    base_url = (public_base_url or "").rstrip("/")
    rel = f"/api/public/product-images/{out_name}"
    full_url = f"{base_url}{rel}" if base_url else rel
    return {"filename": out_name, "relativeUrl": rel, "url": full_url}


HEADER_ALIASES = {
    "id": "id",
    "sku": "id",
    "codigo": "id",
    "nombre": "nombre",
    "producto": "nombre",
    "titulo": "nombre",
    "title": "nombre",
    "name": "nombre",
    "categoria": "categoria",
    "rubro": "categoria",
    "category": "categoria",
    "subtitulo": "subtitulo",
    "precio": "precio",
    "precio_lista": "precio",
    "precio lista": "precio",
    "price": "precio",
    "precio_anterior": "precioAnterior",
    "precio anterior": "precioAnterior",
    "precio_tachado": "precioAnterior",
    "precio tachado": "precioAnterior",
    "densidad": "densidad",
    "calidad": "densidad",
    "material": "densidad",
    "plazas": "plazas",
    "medidas": "plazas",
    "tamano": "plazas",
    "stock": "stock",
    "disponible": "stock",
    "descripcion": "descripcion",
    "description": "descripcion",
    "uso": "uso",
    "uso_recomendado": "uso",
    "uso recomendado": "uso",
    "recomendaciones": "recomendaciones",
    "cuidados": "recomendaciones",
    "imagen": "imagen",
    "imagen_url": "imagen",
    "imagen url": "imagen",
    "foto": "imagen",
    "image": "imagen",
    "badge": "badge",
    "etiqueta": "badge",
}


def _map_row_dict(headers, row_values):
    item = {}
    for idx, raw_h in enumerate(headers):
        key_norm = strip_accents(str(raw_h or "").strip().lower()).replace("-", "_")
        canonical = HEADER_ALIASES.get(key_norm)
        if not canonical:
            continue
        val = row_values[idx] if idx < len(row_values) else ""
        item[canonical] = str(val).strip() if val is not None else ""
    return item


def parse_bulk_csv_or_tsv(text):
    clean = str(text or "").lstrip("\ufeff").strip()
    if not clean:
        return []
    first_line = clean.splitlines()[0]
    if "\t" in first_line:
        delimiter = "\t"
    elif first_line.count(";") >= first_line.count(","):
        delimiter = ";"
    else:
        delimiter = ","
    reader = csv.reader(io.StringIO(clean), delimiter=delimiter)
    rows = [r for r in reader if any(str(c).strip() for c in r)]
    if len(rows) < 2:
        return []
    headers = rows[0]
    items = []
    for row in rows[1:]:
        mapped = _map_row_dict(headers, row)
        if mapped.get("nombre"):
            items.append(mapped)
    return items


def _col_letters_to_index(ref):
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def parse_bulk_xlsx(raw_bytes):
    """Lee la primera hoja de un archivo Excel .xlsx sin dependencias externas."""
    if not raw_bytes:
        return []
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        shared = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    parts = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
                    shared.append("".join(parts))

        sheet_candidates = [n for n in zf.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)]
        if not sheet_candidates:
            raise ValueError("El archivo Excel no contiene hojas de cálculo.")
        sheet_candidates.sort()
        sheet_root = ET.fromstring(zf.read(sheet_candidates[0]))

        rows = []
        for row_el in sheet_root.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            vals = {}
            max_col = -1
            for cell in row_el:
                if not (cell.tag.endswith("}c") or cell.tag == "c"):
                    continue
                ref = cell.attrib.get("r", "")
                cidx = _col_letters_to_index(ref) if ref else (max_col + 1)
                max_col = max(max_col, cidx)
                ctype = cell.attrib.get("t", "")
                val = ""
                if ctype == "inlineStr":
                    val = "".join(t.text or "" for t in cell.iter() if t.tag.endswith("}t") or t.tag == "t")
                else:
                    v_el = next((ch for ch in cell if ch.tag.endswith("}v") or ch.tag == "v"), None)
                    if v_el is not None and v_el.text is not None:
                        if ctype == "s":
                            si_idx = int(v_el.text)
                            val = shared[si_idx] if 0 <= si_idx < len(shared) else ""
                        else:
                            val = v_el.text
                vals[cidx] = val.strip()
            if max_col >= 0:
                row_list = [vals.get(i, "") for i in range(max_col + 1)]
                if any(row_list):
                    rows.append(row_list)

    if len(rows) < 2:
        return []
    headers = rows[0]
    items = []
    for row in rows[1:]:
        mapped = _map_row_dict(headers, row)
        if mapped.get("nombre"):
            items.append(mapped)
    return items


def upsert_bulk_products(existing_catalog, raw_items):
    """Agrega productos nuevos o actualiza si coincide el ID o nombre exacto."""
    catalog = [dict(p) for p in (existing_catalog or [])]
    by_id = {str(p.get("id", "")).strip().lower(): i for i, p in enumerate(catalog)}
    by_name = {strip_accents(p.get("nombre", "")).strip().lower(): i for i, p in enumerate(catalog)}

    created = 0
    updated = 0
    skipped = []

    for idx, raw in enumerate(raw_items or []):
        if not isinstance(raw, dict):
            continue
        nombre = str(raw.get("nombre") or "").strip()
        if not nombre:
            skipped.append({"row": idx + 1, "reason": "Falta nombre del producto"})
            continue

        precio = parse_ars_int(raw.get("precio"), default=0)
        if precio <= 0:
            skipped.append({"row": idx + 1, "nombre": nombre, "reason": "Precio inválido o en cero"})
            continue

        precio_ant = parse_ars_int(raw.get("precioAnterior"), default=0)
        if precio_ant <= 0:
            precio_ant = int(round(precio * 1.15))

        raw_id = str(raw.get("id") or "").strip()
        match_idx = None
        if raw_id and raw_id.lower() in by_id:
            match_idx = by_id[raw_id.lower()]
        elif strip_accents(nombre).lower() in by_name:
            match_idx = by_name[strip_accents(nombre).lower()]

        recs = raw.get("recomendaciones")
        if isinstance(recs, str):
            recs_list = [x.strip() for x in re.split(r"[|\n]+", recs) if x.strip()]
        elif isinstance(recs, list):
            recs_list = [str(x).strip() for x in recs if str(x).strip()]
        else:
            recs_list = []

        stock_val = parse_bool_stock(raw.get("stock"), default=True)
        imagen_val = str(raw.get("imagen") or "").strip()

        if match_idx is not None:
            current = catalog[match_idx]
            current["nombre"] = nombre
            if raw.get("categoria"):
                current["categoria"] = str(raw["categoria"]).strip()
            if raw.get("subtitulo"):
                current["subtitulo"] = str(raw["subtitulo"]).strip()
            current["precio"] = precio
            current["precioAnterior"] = precio_ant
            if raw.get("densidad"):
                current["densidad"] = str(raw["densidad"]).strip()
            if raw.get("plazas"):
                current["plazas"] = str(raw["plazas"]).strip()
            current["stock"] = stock_val
            if raw.get("badge"):
                current["badge"] = str(raw["badge"]).strip()
            else:
                current["badge"] = "En Stock" if stock_val else "Sin Stock"
            if imagen_val:
                current["imagen"] = imagen_val
            if raw.get("descripcion"):
                current["descripcion"] = str(raw["descripcion"]).strip()
            if raw.get("uso"):
                current["uso"] = str(raw["uso"]).strip()
            if recs_list:
                current["recomendaciones"] = recs_list
            updated += 1
        else:
            pid = slugify_product_id(raw_id or nombre)
            while pid.lower() in by_id:
                pid = f"{pid[:52]}-{uuid.uuid4().hex[:4]}"
            new_prod = {
                "id": pid,
                "categoria": str(raw.get("categoria") or "Almohadas Viscoelásticas").strip(),
                "nombre": nombre,
                "subtitulo": str(raw.get("subtitulo") or raw.get("categoria") or "Blanquería Miss Wapas").strip(),
                "precio": precio,
                "precioAnterior": precio_ant,
                "densidad": str(raw.get("densidad") or "Calidad Premium").strip(),
                "plazas": str(raw.get("plazas") or "Estándar").strip(),
                "stock": stock_val,
                "badge": str(raw.get("badge") or ("En Stock" if stock_val else "Sin Stock")).strip(),
                "rating": 5.0,
                "reviews": 12,
                "imagen": imagen_val or DEFAULT_PRODUCT_IMAGE,
                "descripcion": str(raw.get("descripcion") or "").strip(),
                "uso": str(raw.get("uso") or "").strip(),
                "recomendaciones": recs_list,
                "alternativas": [],
            }
            catalog.append(new_prod)
            by_id[pid.lower()] = len(catalog) - 1
            by_name[strip_accents(nombre).lower()] = len(catalog) - 1
            created += 1

    return {
        "catalog": catalog,
        "created": created,
        "updated": updated,
        "skipped": skipped,
    }
