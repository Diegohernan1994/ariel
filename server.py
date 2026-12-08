import os
import sys
import json
import time
import re
import base64
import shutil
import asyncio
import threading
import subprocess
import urllib.request
import urllib.parse
from datetime import datetime
from http.server import HTTPServer, SimpleHTTPRequestHandler
from socketserver import ThreadingMixIn
from PIL import Image, ImageDraw, ImageFont
import speech_recognition as sr
import edge_tts

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(BASE_DIR)
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
from access_control import AccessControl
from auth_http import AuthHTTPMixin
from support_service import SupportService, answer_help
from media_library import MediaLibrary
from analytics_store import query as query_analytics, record as record_analytics
DATA_DIR = os.path.realpath(os.environ.get("DATA_DIR", BASE_DIR))
os.makedirs(DATA_DIR, exist_ok=True)
ANALYTICS_DB = os.path.join(DATA_DIR, "analytics.sqlite3")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
SECRET_FILE = os.path.join(DATA_DIR, ".secrets.local.json")
support_service = SupportService(DATA_DIR)
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
REELS_DIR = os.path.join(DATA_DIR, "reels")
IMAGES_DIR = os.path.join(DATA_DIR, "images")
UPLOADS_DIR = os.path.join(DATA_DIR, "uploads_reales")
VOICES_DIR = os.path.join(DATA_DIR, "voices")
TEMP_DIR = os.path.join(DATA_DIR, "temp_build")
PRODUCT_IMAGES_DIR = os.path.join(DATA_DIR, "product_images")

os.makedirs(PUBLIC_DIR, exist_ok=True)
os.makedirs(REELS_DIR, exist_ok=True)
os.makedirs(IMAGES_DIR, exist_ok=True)
os.makedirs(UPLOADS_DIR, exist_ok=True)
os.makedirs(VOICES_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)
os.makedirs(PRODUCT_IMAGES_DIR, exist_ok=True)

# Copiar imágenes de catálogo iniciales a uploads_reales si está vacío
src_imgs = os.path.join(PARENT_DIR, "public", "images")
if os.path.exists(src_imgs) and not os.listdir(UPLOADS_DIR):
    for f in os.listdir(src_imgs):
        if f.lower().endswith((".jpg", ".jpeg", ".png")):
            shutil.copy2(os.path.join(src_imgs, f), os.path.join(UPLOADS_DIR, f))

src_reels = os.path.join(PARENT_DIR, "reels_publicidad")
reels_init_flag = os.path.join(REELS_DIR, ".initialized")
if os.path.exists(src_reels) and not os.path.exists(reels_init_flag):
    for f in os.listdir(src_reels):
        if f.lower().endswith(".mp4"):
            dest_f = os.path.join(REELS_DIR, f)
            if not os.path.exists(dest_f):
                shutil.copy2(os.path.join(src_reels, f), dest_f)
    with open(reels_init_flag, "w") as flag_f:
        flag_f.write("1")

if not os.path.exists(STATE_FILE):
    shutil.copy2(os.path.join(BASE_DIR, "seed-state.json"), STATE_FILE)

media_library = MediaLibrary(UPLOADS_DIR, DATA_DIR, max_bytes=int(os.environ.get("MEDIA_STORAGE_LIMIT_MB", "2048"))*1024**2)

state_lock = threading.Lock()
state_operation_lock = threading.RLock()
telegram_status = {"running": False, "botUsername": None, "lastError": None}

import io
import zipfile
import xml.etree.ElementTree as ET

def extract_document_text(filename, raw_bytes):
    if len(raw_bytes) > 5 * 1024 * 1024:
        raise ValueError("El documento supera el máximo permitido de 5 MB.")
    ext = os.path.splitext(str(filename or "").lower())[1]
    if ext in (".txt", ".md", ".csv", ".json"):
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text = raw_bytes.decode("latin-1", errors="replace")
    elif ext == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                xml_bytes = zf.read("word/document.xml")
            root = ET.fromstring(xml_bytes)
            paragraphs = []
            for p in root.iter():
                if p.tag.endswith("}p"):
                    chunks = [t.text for t in p.iter() if t.tag.endswith("}t") and t.text]
                    if chunks:
                        paragraphs.append("".join(chunks))
            text = "\n".join(paragraphs)
        except Exception:
            raise ValueError("No se pudo leer el archivo .docx. Verificá que no esté dañado.")
    elif ext == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw_bytes))
            pages = [(page.extract_text() or "").strip() for page in reader.pages[:40]]
            text = "\n\n".join(p for p in pages if p)
        except ImportError:
            raise ValueError("El lector de PDF (pypdf) no está instalado en este entorno; subilo en .txt, .md o .docx.")
        except Exception:
            raise ValueError("No se pudo extraer texto del PDF (puede estar escaneado como imagen o protegido).")
    else:
        raise ValueError("Formato no soportado. Usá .txt, .md, .csv, .json, .docx o .pdf.")
    text = text.strip()
    if not text:
        raise ValueError("El documento no contiene texto legible.")
    return text[:40000]

def load_state():
    with state_lock:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
                # Backfill de datos públicos de tienda Miss Wapas si el volumen /data viene de una versión anterior
                if not state.get("storeCatalog") or not state.get("storefrontConfig") or not state.get("storeAgentConfig"):
                    seed_path = os.path.join(BASE_DIR, "seed-state.json")
                    if os.path.exists(seed_path):
                        try:
                            with open(seed_path, "r", encoding="utf-8") as sf:
                                seed_data = json.load(sf)
                            for k in ("storefrontConfig", "storeCatalog", "storeAgentConfig"):
                                if not state.get(k) and seed_data.get(k):
                                    state[k] = seed_data[k]
                        except Exception:
                            pass
                # Compatibilidad: los antiguos "pedidos" solo medían clics.
                analytics = state.get("storeAnalytics", {})
                for group in ("productStats", "adStats"):
                    for item in analytics.get(group, {}).values():
                        if "whatsappClicks" not in item:
                            item["whatsappClicks"] = item.get("whatsappOrders", 0)
                        if group == "adStats" and "whatsappCartValue" not in item:
                            item["whatsappCartValue"] = item.get("revenue", 0)
                for event in analytics.get("recentEvents", []):
                    for key in ("type", "status"):
                        if event.get(key) == "whatsapp_order":
                            event[key] = "whatsapp_click"
                    if event.get("type") == "whatsapp_click":
                        event["detail"] = "Clic a WhatsApp (sin venta confirmada)"
                ai = state.setdefault("aiConfig", {})
                if os.path.exists(SECRET_FILE):
                    with open(SECRET_FILE, "r", encoding="utf-8") as secrets_file:
                        ai["apiKey"] = json.load(secrets_file).get("openaiApiKey", "")
                if os.environ.get("OPENAI_API_KEY"):
                    ai["apiKey"] = os.environ["OPENAI_API_KEY"]
                return state
        return {}

def save_state(data):
    with state_lock:
        persisted = json.loads(json.dumps(data))
        persisted.get("aiConfig", {}).pop("apiKey", None)
        with open(STATE_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(persisted, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(STATE_FILE + ".tmp", STATE_FILE)

# ==============================================================================
# CÁLCULOS FINANCIEROS, DEVOLUCIONES Y CPA MÁXIMO DE META ADS
# ==============================================================================
def calculate_product_metrics(product, biz):
    price = float(product.get("price", 0))
    cost = float(product.get("cost", 0))
    pkg = float(product.get("packagingCost", 500))
    disc_pct = float(biz.get("transferDiscountPercent", 15))
    ret_pct = float(biz.get("returnReservePercent", 2.0))

    transfer_price = round(price * (1 - disc_pct / 100.0))
    return_reserve = round(price * (ret_pct / 100.0))
    total_direct_cost = cost + pkg + return_reserve

    net_margin_regular = price - total_direct_cost
    net_margin_transfer = transfer_price - total_direct_cost

    cpa_max = max(0, round(net_margin_transfer * 0.85))
    cpa_ideal = max(0, round(net_margin_transfer * 0.30))

    return {
        "id": product["id"],
        "name": product["name"],
        "price": int(price),
        "transferPrice": int(transfer_price),
        "cost": int(cost),
        "packagingCost": int(pkg),
        "returnReserve": int(return_reserve),
        "netMarginRegular": int(net_margin_regular),
        "netMarginTransfer": int(net_margin_transfer),
        "cpaIdeal": int(cpa_ideal),
        "cpaMax": int(cpa_max)
    }

def compute_store_analytics(state, filters=None):
    return query_analytics(ANALYTICS_DB, state.get("products", []), filters)

# ==============================================================================
# MOTOR DE EDICIÓN REAL CON FFMPEG (CLIPS DE VIDEO Y FOTOS REALES DEL CELULAR)
# 0% IA GENERATIVA DE IMAGEN: RESPETA 100% EL PRODUCTO Y LA TEXTURA ORIGINAL
# ==============================================================================
def get_font(size, bold=True):
    candidates = [
        "arialbd.ttf" if bold else "arial.ttf",
        "seguiemb.ttf" if bold else "segoeui.ttf",
        "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
        "arial.ttf"
    ]
    for c in candidates:
        try:
            return ImageFont.truetype(c, size)
        except Exception:
            continue
    return ImageFont.load_default()

def create_overlay_frame_rgba(badge, headline, subline, cta_text, out_png):
    """
    Crea un marco transparente (RGBA 1080x1920) en tonos pastel cálidos (crema, salvia suave y grafito, cero flúor/neón),
    dejando una ventana central 100% transparente (x=60..1020, y=350..1270) donde se ve
    el clip de video real o la foto real del celular SIN TOCAR NI ALTERAR LA TEXTURA DEL PRODUCTO.
    """
    w, h = 1080, 1920
    im = Image.new("RGBA", (w, h), (246, 243, 236, 255))
    draw = ImageDraw.Draw(im)

    for y in range(h):
        r = int(246 - (246 - 237) * (y / h))
        g = int(243 - (243 - 233) * (y / h))
        b = int(236 - (236 - 224) * (y / h))
        draw.line([(0, y), (w, y)], fill=(r, g, b, 255))

    # Ventana transparente para el video/foto original (960x920)
    vx, vy, vw, vh = 60, 350, 960, 920
    draw.rectangle([vx, vy, vx + vw, vy + vh], fill=(0, 0, 0, 0))
    draw.rounded_rectangle([vx - 2, vy - 2, vx + vw + 2, vy + vh + 2], radius=16, outline=(196, 189, 176, 255), width=4)

    font_brand = get_font(30, True)
    draw.text((60, 75), "ALMOHADAS VISCOELÁSTICAS CÓRDOBA", fill=(92, 122, 103, 255), font=font_brand)

    if badge:
        font_badge = get_font(26, True)
        draw.rounded_rectangle([60, 135, 580, 198], radius=12, fill=(214, 229, 218, 255))
        draw.text((80, 150), badge[:26].upper(), fill=(47, 72, 56, 255), font=font_badge)

    font_head = get_font(40, True)
    draw.text((60, 228), headline[:34].upper(), fill=(44, 48, 46, 255), font=font_head)

    font_sub = get_font(33, True)
    draw.text((60, 1315), subline, fill=(92, 74, 62, 255), font=font_sub)

    if cta_text:
        py = 1580
        draw.rounded_rectangle([70, py, 1010, py + 115], radius=22, fill=(116, 148, 127, 255))
        font_cta = get_font(32, True)
        draw.text((100, py + 36), cta_text[:32].upper(), fill=(255, 255, 255, 255), font=font_cta)

    font_foot = get_font(24, True)
    draw.text((70, 1750), "100% Producto Real • Entregas en Córdoba • tienda-marcos.pages.dev", fill=(115, 119, 116, 255), font=font_foot)
    im.save(out_png)

def render_segment_from_real_media(media_path, badge, headline, subline, cta_text, out_seg_mp4, duration=5):
    """
    Toma un clip de video real (.mp4/.mov/.webm) o una foto real (.jpg/.png/.webp) subida por el usuario,
    y genera un segmento MP4 1080x1920 a 30fps sin voz, respetando el 100% de la imagen/video original.
    """
    ext = os.path.splitext(media_path)[1].lower()
    overlay_png = out_seg_mp4.replace(".mp4", "_overlay.png")
    create_overlay_frame_rgba(badge, headline, subline, cta_text, overlay_png)

    is_video = ext in (".mp4", ".mov", ".webm", ".avi", ".mkv")

    if is_video:
        # Escalar y encuadrar el clip de video real en la ventana de 960x920 (x=60, y=350) sin deformar proporción
        filter_complex = (
            "[0:v]scale=960:920:force_original_aspect_ratio=increase,crop=960:920,setsar=1,fps=30[vid];"
            "color=c=#F6F3EC:s=1080x1920:r=30[bg];"
            "[bg][vid]overlay=60:350:shortest=1[tmp];"
            "[tmp][1:v]overlay=0:0"
        )
        cmd = [
            "ffmpeg", "-y",
            "-i", media_path,
            "-i", overlay_png,
            "-t", str(duration),
            "-filter_complex", filter_complex,
            "-an",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30",
            out_seg_mp4
        ]
    else:
        # Foto real del celular/cámara: encuadrar intacta en 960x920 sin alterar texturas ni aplicar filtros IA
        slide_jpg = out_seg_mp4.replace(".mp4", "_static.jpg")
        with Image.open(overlay_png) as ov_im:
            base_im = Image.new("RGB", (1080, 1920), (255, 255, 255))
            with Image.open(media_path) as pim:
                pim = pim.convert("RGB")
                cw, ch = 960, 920
                scale = max(cw / pim.width, ch / pim.height)
                sw, sh = int(pim.width * scale), int(pim.height * scale)
                resized = pim.resize((sw, sh), Image.Resampling.LANCZOS)
                ox, oy = (sw - cw) // 2, (sh - ch) // 2
                cropped = resized.crop((ox, oy, ox + cw, oy + ch))
                base_im.paste(cropped, (60, 350))
            base_im.paste(ov_im, (0, 0), ov_im)
            base_im.save(slide_jpg, quality=95)

        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-t", str(duration), "-i", slide_jpg,
            "-an",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30",
            out_seg_mp4
        ]

    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def list_uploaded_media():
    return media_library.snapshot()['files']

def generate_visual_reel(angle="general", custom_title=None, selected_files=None, transition="none"):
    from reel_media import build_reel
    with media_library.using(selected_files):
        return build_reel(UPLOADS_DIR, REELS_DIR, TEMP_DIR, selected_files, transition=transition)

# ==============================================================================
# MOTOR DE VOZ DEL AGENTE: ESCUCHAR AUDIOS (STT) Y RESPONDER CON VOZ (TTS)
# (Los Reels MP4 siguen 100% sin voz; esto es solo para hablar con el Agente)
# ==============================================================================
def clean_text_for_speech(text):
    """Limpia markdown, emojis y símbolos para que la nota de voz en español argentino suene 100% natural."""
    s = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", text)
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"(?m)^\s*(?:\d+[.)]|[-*•#]+)\s+", "", s)
    s = s.replace("…", ".").replace("...", ".").replace("—", ", ").replace("–", ", ")
    s = re.sub(r"`[^`]+`", "", s)
    s = s.replace("**", "").replace("*", "").replace(">", "")
    s = s.replace("tienda-marcos.pages.dev", "tu tienda online")
    s = re.sub(r"\$(\d{1,3}(?:\.\d{3})+|\d+)", r"\1 pesos", s)
    s = s.replace("CPA", "costo por compra").replace("CPC", "costo por clic")
    s = s.replace("15% OFF", "15 por ciento de descuento").replace("Transf.", "con transferencia")
    s = re.sub(r"[^\w\s,.:;¿?¡!%+-áéíóúÁÉÍÓÚñÑüÜ]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > 700:
        s = s[:700].rsplit(" ", 1)[0] + ". Te dejé el detalle completo por escrito en el chat."
    return s

def generate_agent_voice_note(reply_text):
    """
    Genera una nota de voz en español argentino (es-AR-TomasNeural) tanto en .mp3 (para el panel web)
    como en .ogg Opus (para enviar como Nota de Voz nativa en Telegram con sendVoice).
    """
    spoken = clean_text_for_speech(reply_text)
    if not spoken:
        return None, None
    ts = datetime.now().strftime("%H%M%S_%f")[:10]
    mp3_name = f"voz_agente_{ts}.mp3"
    ogg_name = f"voz_agente_{ts}.ogg"
    mp3_path = os.path.join(VOICES_DIR, mp3_name)
    ogg_path = os.path.join(VOICES_DIR, ogg_name)

    async def _tts():
        comm = edge_tts.Communicate(spoken, "es-AR-TomasNeural", rate="+6%")
        await comm.save(mp3_path)

    asyncio.run(_tts())
    subprocess.run(
        ["ffmpeg", "-y", "-i", mp3_path, "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", ogg_path],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )
    return mp3_name, ogg_path

def transcribe_voice_file(audio_path):
    """
    Convierte un audio entrante de Telegram (.ogg/.oga) o del navegador (.webm/.wav/.mp3)
    a WAV 16kHz mono y lo transcribe a texto en español argentino (es-AR).
    """
    wav_path = audio_path + "_16k.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-i", audio_path, "-ar", "16000", "-ac", "1", wav_path],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )
    recognizer = sr.Recognizer()
    with sr.AudioFile(wav_path) as src_audio:
        audio_data = recognizer.record(src_audio)
    try:
        os.remove(wav_path)
    except Exception:
        pass
    return recognizer.recognize_google(audio_data, language="es-AR")

# ==============================================================================
# CEREBRO DEL AGENTE: PROCESA ÓRDENES DESDE EL PANEL WEB O TELEGRAM
# ==============================================================================
def execute_agent_instruction(user_text, source="panel", selected_files=None, generate_voice=False, is_voice_input=False, analytics_filters=None):
    if BASE_DIR not in sys.path:
        sys.path.insert(0, BASE_DIR)
    from agent_runtime import execute
    return execute(user_text, source, selected_files, generate_voice, is_voice_input, api={**globals(), "analytics_filters": analytics_filters or {}})


def send_telegram_message(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    safe_text = str(text or "").strip()[:4000] or "(Sin contenido)"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": safe_text}).encode("utf-8")
    req = urllib.request.Request(url, data=data)
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()

def send_telegram_voice(token, chat_id, ogg_path, caption=""):
    """Envía una Nota de Voz nativa (con ondas de audio) al chat de Telegram usando sendVoice."""
    boundary = "----WebKitFormBoundaryVoice7MA4YWxk"
    url = f"https://api.telegram.org/bot{token}/sendVoice"
    filename = os.path.basename(ogg_path)
    with open(ogg_path, "rb") as f:
        voice_bytes = f.read()

    parts = []
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode("utf-8"))
    if caption:
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption[:900]}\r\n".encode("utf-8"))
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"voice\"; filename=\"{filename}\"\r\nContent-Type: audio/ogg\r\n\r\n".encode("utf-8")
        + voice_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    body = b"".join(parts)
    req = urllib.request.Request(url, data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    urllib.request.urlopen(req, timeout=30)

def send_telegram_video(token, chat_id, video_path, caption=""):
    boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
    url = f"https://api.telegram.org/bot{token}/sendVideo"
    filename = os.path.basename(video_path)
    with open(video_path, "rb") as f:
        video_bytes = f.read()

    parts = []
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode("utf-8"))
    if caption:
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption[:900]}\r\n".encode("utf-8"))
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"video\"; filename=\"{filename}\"\r\nContent-Type: video/mp4\r\n\r\n".encode("utf-8")
        + video_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    body = b"".join(parts)
    req = urllib.request.Request(url, data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    urllib.request.urlopen(req, timeout=45)

def download_telegram_file(token, file_id, ext_hint=".jpg", target_dir=None):
    info_url = f"https://api.telegram.org/bot{token}/getFile?file_id={file_id}"
    with urllib.request.urlopen(info_url, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
        file_path = data["result"]["file_path"]
    ext = os.path.splitext(file_path)[1] or ext_hint
    dl_url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    fname = f"tg_real_{datetime.now().strftime('%H%M%S')}_{file_id[-6:]}{ext}"
    folder = target_dir or UPLOADS_DIR
    dest = os.path.join(folder, fname)
    with urllib.request.urlopen(dl_url, timeout=30) as r, open(dest, "wb") as out_f:
        out_f.write(r.read())
    return fname if target_dir is None else dest

DEFAULT_TELEGRAM_ALLOWED_CHAT_IDS = "8523533105"


def parse_allowed_telegram_chat_ids(raw_value):
    if isinstance(raw_value, list):
        items = [str(x).strip() for x in raw_value]
    else:
        items = re.split(r"[\s,;]+", str(raw_value or "").strip())
    return {x for x in items if x and re.fullmatch(r"-?\d+", x)}


def telegram_polling_loop():
    last_update_id = 0
    while True:
        try:
            state = load_state()
            tg = state.get("telegramConfig", {})
            token = os.environ.get("TELEGRAM_BOT_TOKEN") or tg.get("botToken", "").strip()
            if not token:
                telegram_status["running"] = False
                time.sleep(3)
                continue

            env_allowed = os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
            cfg_allowed = tg.get("allowedChatIds", DEFAULT_TELEGRAM_ALLOWED_CHAT_IDS)
            allowed_ids = parse_allowed_telegram_chat_ids(env_allowed) | parse_allowed_telegram_chat_ids(cfg_allowed)

            if not telegram_status["running"]:
                me_url = f"https://api.telegram.org/bot{token}/getMe"
                with urllib.request.urlopen(me_url, timeout=10) as r:
                    me_data = json.loads(r.read().decode("utf-8"))
                    if me_data.get("ok"):
                        telegram_status["running"] = True
                        telegram_status["botUsername"] = me_data["result"].get("username")
                        telegram_status["lastError"] = None
                        print(f"[Telegram] Bot conectado: @{telegram_status['botUsername']}", flush=True)
                    else:
                        telegram_status["lastError"] = str(me_data)
                        print(f"[Telegram] getMe fallo: {me_data}", flush=True)

            poll_url = f"https://api.telegram.org/bot{token}/getUpdates?offset={last_update_id + 1}&timeout=15"
            with urllib.request.urlopen(poll_url, timeout=20) as r:
                updates = json.loads(r.read().decode("utf-8"))
                if updates.get("ok"):
                    for upd in updates.get("result", []):
                        last_update_id = upd["update_id"]
                        msg = upd.get("message") or upd.get("edited_message")
                        if not msg:
                            continue
                        chat_id = str(msg["chat"]["id"])

                        if allowed_ids and chat_id not in allowed_ids:
                            send_telegram_message(
                                token,
                                chat_id,
                                "Acceso restringido. Este bot es privado del panel Ariel."
                            )
                            continue

                        # 1. Si manda una NOTA DE VOZ o AUDIO por Telegram
                        voice_obj = msg.get("voice") or msg.get("audio")
                        if voice_obj:
                            fid = voice_obj["file_id"]
                            try:
                                audio_local_path = download_telegram_file(token, fid, ".ogg", target_dir=TEMP_DIR)
                                transcribed = transcribe_voice_file(audio_local_path)
                                res = execute_agent_instruction(
                                    transcribed,
                                    source="telegram",
                                    generate_voice=True,
                                    is_voice_input=True
                                )
                                clean_reply = (
                                    f"Escuché tu orden: \"{transcribed}\"\n\n"
                                    + res["reply"].replace("**", "").replace("*", "")
                                )
                                send_telegram_message(token, chat_id, clean_reply)

                                if res.get("voiceOggPath") and os.path.exists(res["voiceOggPath"]):
                                    send_telegram_voice(token, chat_id, res["voiceOggPath"], caption="Respuesta en voz del Agente")

                                if res.get("reel"):
                                    video_full = os.path.join(REELS_DIR, res["reel"])
                                    if os.path.exists(video_full):
                                        send_telegram_video(token, chat_id, video_full, caption=f"Reel {res['reel']} (100% producto real, sin voz)")
                            except Exception as ve:
                                send_telegram_message(token, chat_id, f"No pude escuchar bien el audio ({ve}). ¿Podés repetir el mensaje de voz un poquito más claro?")
                            continue

                        # 2. Si manda un VIDEO corto desde el celular por Telegram
                        if "video" in msg:
                            fid = msg["video"]["file_id"]
                            saved_name = download_telegram_file(token, fid, ".mp4")
                            send_telegram_message(
                                token,
                                chat_id,
                                f"Clip de video real recibido ({saved_name}) y guardado intacto.\nMandame más clips/fotos o mandame un audio diciendo 'Armame el reel' para unirlos respetando 100% el producto."
                            )
                            continue

                        # 3. Si manda una FOTO real desde el celular por Telegram
                        if "photo" in msg and len(msg["photo"]) > 0:
                            fid = msg["photo"][-1]["file_id"]
                            saved_name = download_telegram_file(token, fid, ".jpg")
                            send_telegram_message(
                                token,
                                chat_id,
                                f"Foto recibida ({saved_name}) y guardada en tu galería de Ariel."
                            )
                            continue

                        # 4. Si manda TEXTO por Telegram (también responde con texto + Nota de Voz)
                        user_text = msg.get("text", "").strip()
                        if not user_text:
                            continue

                        if user_text.lower() in ("/start", "/help"):
                            send_telegram_message(
                                token,
                                chat_id,
                                "Hola, soy Ariel (Miss Wapas). Ya estoy conectado.\n"
                                "Podés escribirme o mandarme una nota de voz para consultar o modificar productos, precios, stock, datos de la tienda o reglas del agente IA."
                            )
                            continue

                        try:
                            res = execute_agent_instruction(user_text, source="telegram", generate_voice=True)
                            clean_reply = res["reply"].replace("**", "").replace("*", "")
                            send_telegram_message(token, chat_id, clean_reply)

                            if res.get("voiceOggPath") and os.path.exists(res["voiceOggPath"]):
                                try:
                                    send_telegram_voice(token, chat_id, res["voiceOggPath"], caption="Respuesta en voz del Agente")
                                except Exception as voice_err:
                                    print(f"[Telegram] Error enviando audio: {voice_err}", flush=True)

                            if res.get("reel"):
                                video_full = os.path.join(REELS_DIR, res["reel"])
                                if os.path.exists(video_full):
                                    send_telegram_video(token, chat_id, video_full, caption=f"Reel {res['reel']} (100% producto real, sin voz)")
                        except Exception as msg_err:
                            print(f"[Telegram] Error procesando mensaje: {msg_err}", flush=True)
                            try:
                                send_telegram_message(token, chat_id, f"Ocurrió un error al procesar tu consulta: {msg_err}")
                            except Exception:
                                pass
        except Exception as e:
            telegram_status["running"] = False
            telegram_status["lastError"] = str(e)
            print(f"[Telegram] Error en loop: {e}", flush=True)
            time.sleep(5)

# ==============================================================================
# SERVIDOR HTTP + API REST
# ==============================================================================
class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    def __init__(self, *args, **kwargs):
        self.access = access_control
        self.data_dir = DATA_DIR
        self.public_dir = PUBLIC_DIR
        self.store_origins = set(os.environ.get("STORE_ALLOWED_ORIGINS", "https://tienda-misswapas.gdtwo.com,https://tienda-marcos.pages.dev").split(","))
        if access_control.local_setup:
            self.store_origins.update({"http://localhost:4321", "http://127.0.0.1:4321"})
        super().__init__(*args, **kwargs)
        media_library.start()
    def server_close(self):
        media_library.close()
        super().server_close()
    daemon_threads = True
    allow_reuse_address = False

class AgentRequestHandler(AuthHTTPMixin, SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, data, status=200):
        route = urllib.parse.urlparse(self.path).path
        if isinstance(data, dict) and route.startswith('/api/') and route != '/api/track' and (status >= 500 or data.get('systemError')):
            try:
                incident = support_service.record(code=data.get('systemError') or 'HTTP_' + str(status), route=route)
                data = {**data, 'incident': incident}
            except Exception:
                data = {**data, 'reportSaved': False}
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        origin = self.headers.get("Origin", "")
        if urllib.parse.urlparse(self.path).path == "/api/track" and origin in self.server.store_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "")
        if urllib.parse.urlparse(self.path).path != "/api/track" or origin not in self.server.store_origins:
            self._auth_json({"error": "Origen no autorizado"}, 403)
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Vary", "Origin")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self._auth_json({"error": "Método no permitido"}, 405)

    def do_GET(self):
        try:
            self._handle_get()
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            self._send_json({'error': 'Ocurrió un problema del sistema. No pude completar la solicitud.'}, 500)

    def _handle_get(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if not self._auth_get(path):
            return

        pwa_assets = {
            "/manifest.webmanifest": "application/manifest+json",
            "/sw.js": "application/javascript",
            "/pwa.js": "application/javascript",
            "/support-widget.js": "application/javascript",
            "/gallery.js": "application/javascript",
            "/app-shell.js": "application/javascript",
            "/app-responsive.css": "text/css; charset=utf-8",
            "/offline.html": "text/html; charset=utf-8",
            "/icons/ariel-192.png": "image/png",
            "/icons/ariel-512.png": "image/png",
            "/icons/ariel-maskable-512.png": "image/png",
        }
        if path in pwa_assets:
            asset = os.path.join(PUBLIC_DIR, path.lstrip("/"))
            if not os.path.isfile(asset):
                self.send_error(404)
                return
            with open(asset, "rb") as file:
                body = file.read()
            self.send_response(200)
            self.send_header("Content-Type", pwa_assets[path])
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            if path == "/sw.js":
                self.send_header("Service-Worker-Allowed", "/")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/media":
            self._send_json(media_library.snapshot())
            return

        if path == "/api/support/reports":
            self._send_json({"reports": support_service.recent()})
            return

        if path == "/api/store-status":
            self._send_json(store_monitor.snapshot())
            return

        if path == "/api/analytics":
            try:
                filters = {key: value[0] for key, value in urllib.parse.parse_qs(parsed.query).items()
                           if key in ("start_date", "end_date", "product_id", "campaign")}
                self._send_json(compute_store_analytics(load_state(), filters))
            except ValueError as error:
                self._send_json({"error": str(error)}, 400)
            return

        if path.startswith("/api/public/product-images/"):
            fname = os.path.basename(urllib.parse.unquote(path.split("/api/public/product-images/", 1)[1]))
            if not fname or "/" in fname or "\\" in fname:
                self.send_error(404)
                return
            fpath = os.path.join(PRODUCT_IMAGES_DIR, fname)
            if not os.path.isfile(fpath):
                self.send_error(404)
                return
            ext = os.path.splitext(fname)[1].lower()
            ctype = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(ext, "application/octet-stream")
            with open(fpath, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/api/public/claim-images/"):
            fname = os.path.basename(urllib.parse.unquote(path.split("/api/public/claim-images/", 1)[1]))
            if not fname or "/" in fname or "\\" in fname:
                self.send_error(404)
                return
            fpath = os.path.join(customers_service.claim_images_dir, fname)
            if not os.path.isfile(fpath):
                self.send_error(404)
                return
            ext = os.path.splitext(fname)[1].lower()
            ctype = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(ext, "application/octet-stream")
            with open(fpath, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/customer/me":
            auth_h = self.headers.get("Authorization", "")
            token = auth_h[7:].strip() if auth_h.lower().startswith("bearer ") else ""
            cust = customers_service.get_customer_by_token(token)
            if not cust:
                self._send_json({"error": "No autenticado"}, 401)
                return
            orders = customers_service.list_customer_orders(cust, orders_service)
            claims = customers_service.list_customer_claims(cust["id"])
            self._send_json({"ok": True, "customer": cust, "orders": orders, "claims": claims})
            return

        if path == "/api/public/store-data":
            state = load_state()
            integ = orders_service.get_sanitized_integrations()
            mp_live = any(a.get("enabled") and a.get("accessTokenConfigured") for a in integ.get("mpAccounts", []))
            self._send_json({
                "storefrontConfig": state.get("storefrontConfig", {}),
                "storeCatalog": state.get("storeCatalog", []),
                "storeAgentConfig": state.get("storeAgentConfig", {}),
                "transferBank": integ.get("transferBank", {}),
                "mpLiveAvailable": mp_live,
            })
            return

        if path == "/api/orders":
            self._send_json({
                "orders": orders_service.list_orders(limit=60),
                "claims": customers_service.list_all_claims(limit=50),
                "integrations": orders_service.get_sanitized_integrations(),
            })
            return

        if path == "/api/integrations":
            self._send_json(orders_service.get_sanitized_integrations())
            return

        if path == "/api/state":
            state = load_state()
            biz = state.get("business", {})
            hidden_reels = set(state.get("deletedReels", []))
            for hr in list(hidden_reels):
                hr_path = os.path.join(REELS_DIR, hr)
                if os.path.exists(hr_path):
                    try:
                        os.remove(hr_path)
                    except Exception:
                        pass
            enriched_products = [calculate_product_metrics(p, biz) for p in state.get("products", [])]
            reels = sorted(
                [f for f in os.listdir(REELS_DIR) if f.endswith(".mp4") and f not in hidden_reels],
                key=lambda x: os.path.getmtime(os.path.join(REELS_DIR, x)),
                reverse=True
            )
            self._send_json({
                "business": biz,
                "products": enriched_products,
                "storeAnalytics": compute_store_analytics(state),
                "agentMemory": state.get("agentMemory", {"learnedRules": [], "campaignHistory": []}),
                "chatHistory": state.get("chatHistory", []),
                "reels": reels,
                "uploads": list_uploaded_media(),
                "telegramStatus": telegram_status,
                "telegramConfigured": bool(os.environ.get("TELEGRAM_BOT_TOKEN") or state.get("telegramConfig", {}).get("botToken")),
                "telegramAllowedChatIds": state.get("telegramConfig", {}).get("allowedChatIds", DEFAULT_TELEGRAM_ALLOWED_CHAT_IDS),
                "aiConfigured": bool(state.get("aiConfig", {}).get("apiKey")),
                "storefrontConfig": state.get("storefrontConfig", {}),
                "storeCatalog": state.get("storeCatalog", []),
                "storeAgentConfig": state.get("storeAgentConfig", {})
            })
            return

        if path.startswith("/reels/"):
            fname = os.path.basename(path)
            fpath = os.path.join(REELS_DIR, fname)
            if os.path.exists(fpath):
                with open(fpath, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", f"inline; filename=\"{fname}\"")
                self.end_headers()
                self.wfile.write(data)
                return

        if path.startswith("/voices/"):
            fname = os.path.basename(path)
            fpath = os.path.join(VOICES_DIR, fname)
            if os.path.exists(fpath):
                ctype = "audio/ogg" if fname.endswith(".ogg") else "audio/mpeg"
                with open(fpath, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

        if path.startswith("/uploads/"):
            fname = os.path.basename(path)
            fpath = os.path.join(UPLOADS_DIR, fname)
            if not media_library.active(fname):
                self.send_error(404, "Archivo no disponible")
                return
            if os.path.exists(fpath):
                ext = os.path.splitext(fname)[1].lower()
                ctype = "video/mp4" if ext in (".mp4", ".mov", ".webm", ".avi", ".mkv", ".m4v") else "image/jpeg"
                with open(fpath, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

        if path == "/" or path == "/index.html":
            index_file = os.path.join(PUBLIC_DIR, "index.html")
            if os.path.exists(index_file):
                with open(index_file, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

        self.send_error(404, "Not Found")

    def do_POST(self):
        try:
            self._dispatch_post()
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            self._send_json({'error': 'Ocurrió un problema del sistema. No pude completar la solicitud.'}, 500)

    def _dispatch_post(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/api/chat", "/api/voice-order", "/api/products", "/api/store-cms", "/api/store-cms/upload-image", "/api/store-cms/bulk-products", "/api/store-cms/delete-product", "/api/config", "/api/memory/add", "/api/memory/update", "/api/memory/delete", "/api/memory/doc/save", "/api/memory/doc/upload", "/api/memory/doc/delete", "/api/clear-chat", "/api/delete-reel"):
            with state_operation_lock:
                return self._handle_post()
        return self._handle_post()

    def _handle_post(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if not self._auth_post(path):
            return
        length = int(self.headers.get("Content-Length", 0))
        try:
            raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            payload = json.loads(raw_body) if raw_body else {}
            if not isinstance(payload, dict):
                raise ValueError()
        except (ValueError, TypeError):
            self._auth_json({"error": "JSON inválido"}, 400)
            return
        if self._handle_auth_post(path, payload):
            return

        if path == "/api/support/report":
            description = payload.get('description', '')
            if not isinstance(description, str) or len(description) > 2000:
                self._send_json({'error': 'Describí el problema en hasta 2000 caracteres.'}, 400)
                return
            self._send_json(support_service.record(payload.get('section', 'chat'), payload.get('code', 'USER_REPORT'), payload.get('route', ''), description))
            return

        if path == "/api/support/chat":
            try:
                self._send_json({'reply': answer_help(payload, load_state())})
            except ValueError as error:
                self._send_json({'error': str(error)}, 400)
            except Exception:
                self._send_json({'error': 'La ayuda no pudo responder por un problema del sistema. Podés volver a intentar.'}, 500)
            return

        if path == "/api/customer/register":
            try:
                res = customers_service.register(payload)
                self._send_json({"ok": True, **res})
            except ValueError as err:
                self._send_json({"error": str(err)}, 400)
            return

        if path == "/api/customer/login":
            try:
                res = customers_service.login(payload.get("email"), payload.get("password"))
                self._send_json({"ok": True, **res})
            except ValueError as err:
                self._send_json({"error": str(err)}, 401)
            return

        if path == "/api/customer/logout":
            auth_h = self.headers.get("Authorization", "")
            token = auth_h[7:].strip() if auth_h.lower().startswith("bearer ") else ""
            customers_service.logout(token)
            self._send_json({"ok": True})
            return

        if path in ("/api/customer/profile", "/api/customer/delete", "/api/customer/claims"):
            auth_h = self.headers.get("Authorization", "")
            token = auth_h[7:].strip() if auth_h.lower().startswith("bearer ") else ""
            cust = customers_service.get_customer_by_token(token)
            if not cust:
                self._send_json({"error": "Sesión expirada. Volvé a iniciar sesión."}, 401)
                return
            try:
                if path == "/api/customer/profile":
                    updated = customers_service.update_profile(cust["id"], payload)
                    self._send_json({"ok": True, "customer": updated})
                elif path == "/api/customer/delete":
                    customers_service.delete_account(cust["id"], payload.get("password"))
                    self._send_json({"ok": True, "deleted": True})
                elif path == "/api/customer/claims":
                    raw_imgs = payload.get("images") or []
                    decoded_imgs = []
                    for idx, im in enumerate(raw_imgs[:4]):
                        if isinstance(im, dict) and im.get("dataBase64"):
                            b64 = str(im["dataBase64"])
                            if "," in b64:
                                b64 = b64.split(",", 1)[1]
                            decoded_imgs.append((str(im.get("filename") or f"foto_{idx+1}.jpg"), base64.b64decode(b64)))
                    claim = customers_service.create_claim(
                        cust,
                        payload.get("orderNumber"),
                        payload.get("reason"),
                        payload.get("description"),
                        decoded_imgs,
                    )
                    self._send_json({"ok": True, "claim": claim})
            except ValueError as err:
                self._send_json({"error": str(err)}, 400)
            except Exception as err:
                self._send_json({"error": f"No se pudo procesar la solicitud: {err}"}, 400)
            return

        if path == "/api/claims/update":
            try:
                updated = customers_service.update_claim(
                    payload.get("claimId"),
                    payload.get("status", "in_review"),
                    payload.get("adminNote", ""),
                )
                self._send_json({"ok": True, "claim": updated, "claims": customers_service.list_all_claims(limit=50)})
            except ValueError as err:
                self._send_json({"error": str(err)}, 400)
            return

        if path == "/api/public/shipping-quote":
            try:
                state = load_state()
                quote = orders_service.quote_shipping(
                    payload,
                    state.get("storeCatalog", []),
                    state.get("storefrontConfig", {}),
                )
                self._send_json(quote)
            except Exception as err:
                self._send_json({"error": f"No se pudo cotizar el envío: {err}"}, 400)
            return

        if path == "/api/public/orders":
            try:
                state = load_state()
                result = orders_service.create_order(
                    payload,
                    state.get("storeCatalog", []),
                    state.get("storefrontConfig", {}),
                )
                self._send_json({"ok": True, **result})
            except ValueError as err:
                self._send_json({"error": str(err)}, 400)
            return

        if path.startswith("/api/webhooks/mercadopago/"):
            account_id = path.rsplit("/", 1)[-1].strip()
            query_params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            res = orders_service.handle_mp_webhook(account_id, self.headers, query_params, payload)
            self._send_json(res, res.get("status", 200))
            return

        if path == "/api/webhooks/tracking":
            res = orders_service.handle_17track_webhook(self.headers, raw_body.encode("utf-8"))
            self._send_json(res, res.get("status", 200))
            return

        if path == "/api/orders/action":
            action = str(payload.get("action") or "").strip()
            order_ref = str(payload.get("orderId") or payload.get("orderNumber") or "").strip()
            try:
                if action == "approve_transfer":
                    updated = orders_service.confirm_payment(order_ref, source="Transferencia aprobada por dueño")
                elif action == "attach_tracking":
                    updated = orders_service.attach_tracking(
                        order_ref,
                        payload.get("carrier", "Correo Argentino"),
                        payload.get("trackingCode", ""),
                        payload.get("trackingUrl", ""),
                    )
                elif action == "mark_near":
                    updated = orders_service.update_delivery_milestone(
                        order_ref, "near_delivery", detail=payload.get("detail", ""), source="Manual"
                    )
                elif action == "mark_delivered":
                    updated = orders_service.update_delivery_milestone(
                        order_ref, "delivered", detail=payload.get("detail", ""), source="Manual"
                    )
                else:
                    self._send_json({"error": "Acción de pedido inválida."}, 400)
                    return
                self._send_json({"ok": True, "order": updated, "orders": orders_service.list_orders(limit=60)})
            except ValueError as err:
                self._send_json({"error": str(err)}, 400)
            return

        if path == "/api/integrations":
            saved = orders_service.save_integrations(payload)
            self._send_json({"ok": True, "integrations": saved})
            return

        if path == "/api/integrations/test-micorreo":
            try:
                res = orders_service.test_micorreo_connection()
                self._send_json({**res, "integrations": orders_service.get_sanitized_integrations()})
            except Exception as err:
                self._send_json({"ok": False, "error": str(err)}, 400)
            return

        if path == "/api/store-status/scan":
            threading.Thread(target=store_monitor.scan, daemon=True).start()
            self._send_json({"accepted": True}, 202)
            return

        if path == "/api/chat":
            msg = payload.get("message", "").strip()
            selected_files = payload.get("selectedFiles", None)
            gen_voice = bool(payload.get("generateVoice", False))
            is_voice_in = bool(payload.get("isVoiceInput", False))
            if not msg:
                self._send_json({"error": "Mensaje vacío"}, 400)
                return
            res = execute_agent_instruction(
                msg,
                source="panel",
                selected_files=selected_files,
                generate_voice=gen_voice,
                is_voice_input=is_voice_in,
                analytics_filters=payload.get("analyticsFilters", {})
            )
            self._send_json(res)
            return

        if path == "/api/voice-order":
            # Recibe un audio grabado desde el micrófono del panel web o subido en base64, lo transcribe y responde con voz
            b64 = payload.get("audioBase64", "")
            ext = payload.get("ext", ".webm")
            selected_files = payload.get("selectedFiles", None)
            if "," in b64:
                b64 = b64.split(",", 1)[1]
            if not b64:
                self._send_json({"error": "Audio vacío"}, 400)
                return
            raw_audio = base64.b64decode(b64)
            tmp_audio = os.path.join(TEMP_DIR, f"web_mic_{datetime.now().strftime('%H%M%S_%f')}{ext}")
            with open(tmp_audio, "wb") as f:
                f.write(raw_audio)
            try:
                transcribed = transcribe_voice_file(tmp_audio)
                res = execute_agent_instruction(
                    transcribed,
                    source="panel",
                    selected_files=selected_files,
                    generate_voice=True,
                    is_voice_input=True,
                    analytics_filters=payload.get("analyticsFilters", {})
                )
                self._send_json(res)
            except Exception as e:
                self._send_json({"error": f"No se pudo transcribir el audio: {e}"}, 400)
            finally:
                try:
                    os.remove(tmp_audio)
                except Exception:
                    pass
            return

        if path == "/api/media/action":
            try:
                self._send_json(media_library.action(payload.get('name'), payload.get('action'), payload.get('value')))
            except ValueError as error:
                self._send_json({'error': str(error)}, 400)
            return

        if path == "/api/upload":
            saved = []
            try:
                files = payload.get('files', [])
                if not isinstance(files, list) or not 1 <= len(files) <= 100:
                    raise ValueError('Seleccioná entre 1 y 100 archivos.')
                for fobj in files:
                    if not isinstance(fobj, dict) or not isinstance(fobj.get('dataBase64'), str):
                        raise ValueError('Archivo inválido')
                    encoded = fobj['dataBase64'].split(',', 1)[-1]
                    try:
                        raw = base64.b64decode(encoded, validate=True)
                    except Exception:
                        raise ValueError('No se pudo leer el archivo subido.')
                    saved.append(media_library.add(fobj.get('name'), raw))
                self._send_json({'ok': True, 'saved': saved})
            except ValueError as error:
                self._send_json({'error': str(error), 'saved': saved}, 400)
            return

        if path == "/api/delete-reel":
            raw_fname = urllib.parse.unquote(payload.get("filename", "")).strip()
            if not raw_fname:
                self._send_json({"error": "Archivo inválido"}, 400)
                return
            state = load_state()
            deleted_list = set(state.get("deletedReels", []))

            if raw_fname == "ALL":
                for f in os.listdir(REELS_DIR):
                    if f.endswith(".mp4"):
                        fpath = os.path.join(REELS_DIR, f)
                        try:
                            os.remove(fpath)
                        except Exception:
                            deleted_list.add(f)
                for m in state.get("chatHistory", []):
                    m.pop("reel", None)
            else:
                fname = os.path.basename(raw_fname)
                fpath = os.path.join(REELS_DIR, fname)
                if os.path.exists(fpath):
                    try:
                        os.remove(fpath)
                        deleted_list.discard(fname)
                    except Exception:
                        deleted_list.add(fname)
                else:
                    deleted_list.add(fname)
                for m in state.get("chatHistory", []):
                    if m.get("reel") == f"/reels/{fname}":
                        m.pop("reel", None)

            state["deletedReels"] = list(deleted_list)
            save_state(state)
            self._send_json({"ok": True})
            return

        if path == "/api/delete-upload":
            try:
                self._send_json(media_library.action(payload.get('filename'), 'trash'))
            except ValueError as error:
                self._send_json({'error': str(error)}, 400)
            return

        if path == "/api/clear-chat":
            state = load_state()
            state["chatHistory"] = []
            save_state(state)
            self._send_json({"ok": True})
            return

        if path == "/api/build-reel":
            angle = payload.get("angle", "cervical")
            selected_files = payload.get("selectedFiles", None)
            try:
                generated_reel = generate_visual_reel(angle=angle, selected_files=selected_files, transition=payload.get("transition", "none"))
                self._send_json({"ok": True, "reel": generated_reel})
            except ValueError as e:
                self._send_json({"error": str(e)}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        if path == "/api/memory/add":
            rule_text = payload.get("text", "").strip()
            if not rule_text:
                self._send_json({"error": "Regla vacía"}, 400)
                return
            state = load_state()
            mem = state.setdefault("agentMemory", {"learnedRules": [], "campaignHistory": []})
            rules = mem.setdefault("learnedRules", [])
            new_rule = {
                "id": f"mem-{int(time.time())}",
                "text": rule_text,
                "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "category": payload.get("category", "Aprendido de Marcos")
            }
            rules.insert(0, new_rule)
            save_state(state)
            self._send_json({"ok": True, "agentMemory": mem})
            return

        if path == "/api/memory/update":
            rule_id = str(payload.get("id", "")).strip()
            rule_text = str(payload.get("text", "")).strip()
            if not rule_id or not rule_text:
                self._send_json({"error": "ID y texto requeridos"}, 400)
                return
            state = load_state()
            mem = state.setdefault("agentMemory", {"learnedRules": [], "campaignHistory": [], "documents": []})
            updated = False
            for r in mem.get("learnedRules", []):
                if r.get("id") == rule_id:
                    r["text"] = rule_text[:2000]
                    r["date"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                    updated = True
                    break
            if not updated:
                self._send_json({"error": "Regla no encontrada"}, 404)
                return
            save_state(state)
            self._send_json({"ok": True, "agentMemory": mem})
            return

        if path == "/api/memory/delete":
            rule_id = payload.get("id", "").strip()
            state = load_state()
            mem = state.setdefault("agentMemory", {"learnedRules": [], "campaignHistory": [], "documents": []})
            mem["learnedRules"] = [r for r in mem.get("learnedRules", []) if r.get("id") != rule_id]
            save_state(state)
            self._send_json({"ok": True, "agentMemory": mem})
            return

        if path == "/api/memory/doc/save":
            title = str(payload.get("title", "")).strip()[:160]
            content = str(payload.get("content", "")).strip()[:40000]
            doc_id = str(payload.get("id", "")).strip()
            filename = str(payload.get("filename", "")).strip()[:160]
            if not title or not content:
                self._send_json({"error": "Título y contenido son obligatorios"}, 400)
                return
            state = load_state()
            mem = state.setdefault("agentMemory", {"learnedRules": [], "campaignHistory": [], "documents": []})
            docs = mem.setdefault("documents", [])
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            found = next((d for d in docs if doc_id and d.get("id") == doc_id), None)
            if found:
                found["title"] = title
                found["content"] = content
                if filename:
                    found["filename"] = filename
                found["updatedAt"] = now_str
            else:
                docs.insert(0, {
                    "id": f"doc-{int(time.time()*1000)}",
                    "title": title,
                    "filename": filename or f"{title[:40]}.txt",
                    "content": content,
                    "updatedAt": now_str
                })
            save_state(state)
            self._send_json({"ok": True, "agentMemory": mem})
            return

        if path == "/api/memory/doc/upload":
            filename = os.path.basename(str(payload.get("filename", "")).strip())
            b64 = str(payload.get("dataBase64", "")).strip()
            if not filename or not b64:
                self._send_json({"error": "Archivo requerido"}, 400)
                return
            try:
                if "," in b64:
                    b64 = b64.split(",", 1)[1]
                raw_bytes = base64.b64decode(b64)
                text = extract_document_text(filename, raw_bytes)
            except ValueError as err:
                self._send_json({"error": str(err)}, 400)
                return
            except Exception:
                self._send_json({"error": "No se pudo decodificar el archivo subido"}, 400)
                return
            state = load_state()
            mem = state.setdefault("agentMemory", {"learnedRules": [], "campaignHistory": [], "documents": []})
            docs = mem.setdefault("documents", [])
            title = os.path.splitext(filename)[0].replace("_", " ").replace("-", " ").strip() or filename
            new_doc = {
                "id": f"doc-{int(time.time()*1000)}",
                "title": title[:160],
                "filename": filename[:160],
                "content": text,
                "updatedAt": datetime.now().strftime("%Y-%m-%d %H:%M")
            }
            docs.insert(0, new_doc)
            save_state(state)
            self._send_json({"ok": True, "document": new_doc, "agentMemory": mem})
            return

        if path == "/api/memory/doc/delete":
            doc_id = str(payload.get("id", "")).strip()
            state = load_state()
            mem = state.setdefault("agentMemory", {"learnedRules": [], "campaignHistory": [], "documents": []})
            mem["documents"] = [d for d in mem.get("documents", []) if d.get("id") != doc_id]
            save_state(state)
            self._send_json({"ok": True, "agentMemory": mem})
            return

        if path == "/api/products":
            state = load_state()
            biz = state.setdefault("business", {})
            if "transferDiscountPercent" in payload:
                biz["transferDiscountPercent"] = float(payload["transferDiscountPercent"])
            if "returnReservePercent" in payload:
                biz["returnReservePercent"] = float(payload["returnReservePercent"])
            if "products" in payload and isinstance(payload["products"], list):
                cleaned = []
                for idx, item in enumerate(payload["products"]):
                    pid = item.get("id") or f"prod-{idx+1}-{int(time.time())}"
                    cleaned.append({
                        "id": pid,
                        "name": str(item.get("name", "Producto")).strip() or "Producto",
                        "price": int(float(item.get("price", 0))),
                        "cost": int(float(item.get("cost", 0))),
                        "packagingCost": int(float(item.get("packagingCost", 500)))
                    })
                state["products"] = cleaned
            save_state(state)
            enriched = [calculate_product_metrics(p, biz) for p in state.get("products", [])]
            self._send_json({"ok": True, "business": biz, "products": enriched})
            return

        if path == "/api/store-cms/upload-image":
            from catalog_tools import save_product_image
            filename = str(payload.get("filename") or "producto.jpg").strip()
            b64 = str(payload.get("dataBase64") or "").strip()
            if "," in b64:
                b64 = b64.split(",", 1)[1]
            if not b64:
                self._send_json({"error": "No se recibió ninguna imagen."}, 400)
                return
            try:
                raw_bytes = base64.b64decode(b64)
                public_base = os.environ.get("PUBLIC_PANEL_URL", "").strip()
                saved = save_product_image(PRODUCT_IMAGES_DIR, filename, raw_bytes, public_base_url=public_base)
                self._send_json({"ok": True, **saved})
            except ValueError as err:
                self._send_json({"error": str(err)}, 400)
            except Exception as err:
                self._send_json({"error": f"No se pudo procesar la imagen: {err}"}, 400)
            return

        if path == "/api/store-cms/bulk-products":
            from catalog_tools import parse_bulk_csv_or_tsv, parse_bulk_xlsx, upsert_bulk_products
            raw_items = []
            try:
                if isinstance(payload.get("products"), list):
                    raw_items = payload["products"]
                elif payload.get("fileBase64"):
                    fname = str(payload.get("fileName") or "").lower()
                    b64 = str(payload.get("fileBase64") or "")
                    if "," in b64:
                        b64 = b64.split(",", 1)[1]
                    raw_bytes = base64.b64decode(b64)
                    if fname.endswith(".xlsx"):
                        raw_items = parse_bulk_xlsx(raw_bytes)
                    else:
                        text = raw_bytes.decode("utf-8", errors="ignore")
                        raw_items = parse_bulk_csv_or_tsv(text)
                elif payload.get("csvText"):
                    raw_items = parse_bulk_csv_or_tsv(payload.get("csvText"))
            except Exception as err:
                self._send_json({"error": f"No se pudo leer la planilla: {err}"}, 400)
                return

            if not raw_items:
                self._send_json({"error": "No se encontraron productos válidos (verificá que tenga columna 'nombre' y 'precio')."}, 400)
                return

            state = load_state()
            result = upsert_bulk_products(state.get("storeCatalog", []), raw_items)
            state["storeCatalog"] = result["catalog"]
            save_state(state)
            self._send_json({
                "ok": True,
                "created": result["created"],
                "updated": result["updated"],
                "skipped": result["skipped"],
                "totalCatalog": len(result["catalog"]),
                "storeCatalog": result["catalog"],
            })
            return

        if path == "/api/store-cms/delete-product":
            pid = str(payload.get("id") or "").strip()
            if not pid:
                self._send_json({"error": "Falta el ID del producto."}, 400)
                return
            state = load_state()
            cat = state.get("storeCatalog", [])
            new_cat = [p for p in cat if str(p.get("id", "")) != pid]
            if len(new_cat) == len(cat):
                self._send_json({"error": "Producto no encontrado."}, 404)
                return
            state["storeCatalog"] = new_cat
            save_state(state)
            self._send_json({"ok": True, "storeCatalog": new_cat})
            return

        if path == "/api/store-cms":
            state = load_state()
            if isinstance(payload.get("storefrontConfig"), dict):
                state["storefrontConfig"] = payload["storefrontConfig"]
            if isinstance(payload.get("storeCatalog"), list):
                cleaned_cat = []
                for idx, item in enumerate(payload["storeCatalog"]):
                    if not isinstance(item, dict):
                        continue
                    pid = str(item.get("id") or f"prod-{idx+1}").strip()
                    cleaned_cat.append({
                        "id": pid,
                        "categoria": str(item.get("categoria", "Almohadas Viscoelásticas")).strip(),
                        "nombre": str(item.get("nombre", "Producto")).strip(),
                        "subtitulo": str(item.get("subtitulo", "")).strip(),
                        "densidad": str(item.get("densidad", "")).strip(),
                        "plazas": str(item.get("plazas", "")).strip(),
                        "precioAnterior": int(float(item.get("precioAnterior", 0) or 0)),
                        "precio": int(float(item.get("precio", 0) or 0)),
                        "stock": bool(item.get("stock", True)),
                        "alternativas": [str(a).strip() for a in item.get("alternativas", []) if str(a).strip()] if isinstance(item.get("alternativas"), list) else [],
                        "badge": str(item.get("badge", "Nuevo")).strip(),
                        "isCombo": bool(item.get("isCombo", False)),
                        "rating": float(item.get("rating", 4.9) or 4.9),
                        "reviews": int(item.get("reviews", 0) or 0),
                        "imagen": str(item.get("imagen", "/images/productos/almohada-visco-equilibrio-media.jpg")).strip(),
                        "descripcion": str(item.get("descripcion", "")).strip(),
                        "uso": str(item.get("uso", "")).strip(),
                        "recomendaciones": [str(r).strip() for r in item.get("recomendaciones", []) if str(r).strip()] if isinstance(item.get("recomendaciones"), list) else []
                    })
                state["storeCatalog"] = cleaned_cat
            if isinstance(payload.get("storeAgentConfig"), dict):
                ag = payload["storeAgentConfig"]
                state["storeAgentConfig"] = {
                    "agentName": str(ag.get("agentName", "Asesora Miss Wapas IA")).strip(),
                    "welcomeMessage": str(ag.get("welcomeMessage", "")).strip(),
                    "rules": [str(r).strip() for r in ag.get("rules", []) if str(r).strip()] if isinstance(ag.get("rules"), list) else []
                }
            save_state(state)
            self._send_json({
                "ok": True,
                "storefrontConfig": state.get("storefrontConfig", {}),
                "storeCatalog": state.get("storeCatalog", []),
                "storeAgentConfig": state.get("storeAgentConfig", {})
            })
            return

        if path == "/api/track":
            try:
                result = record_analytics(ANALYTICS_DB, payload)
                self._send_json({"ok": True, **result})
            except (ValueError, TypeError) as error:
                self._send_json({"error": str(error)}, 400)
            return

        if path == "/api/analytics/reset":
            state = load_state()
            sa = state.setdefault("storeAnalytics", {})
            sa["pageViews"] = 0
            sa["uniqueVisitors"] = 0
            sa["totalClicks"] = 0
            sa["totalSessionsForDuration"] = 0
            sa["totalDurationSeconds"] = 0
            sa["addToCartCount"] = 0
            sa["whatsappCheckoutClicks"] = 0
            sa["abandonedCartsCount"] = 0
            sa["abandonedCartsValue"] = 0
            for pid, pdata in sa.get("productStats", {}).items():
                pdata["views"] = 0
                pdata["addedToCart"] = 0
                pdata["whatsappClicks"] = 0
                pdata["abandoned"] = 0
            for akey, adata in sa.get("adStats", {}).items():
                adata["views"] = 0
                adata["clicks"] = 0
                adata["sessions"] = 0
                adata["totalDurationSeconds"] = 0
                adata["addedToCart"] = 0
                adata["whatsappClicks"] = 0
                adata["abandoned"] = 0
                adata["whatsappCartValue"] = 0
            sa["recentEvents"] = []
            save_state(state)
            self._send_json({"ok": True, "storeAnalytics": compute_store_analytics(state)})
            return

        if path == "/api/config":
            state = load_state()
            if "botToken" in payload:
                state.setdefault("telegramConfig", {})["botToken"] = payload["botToken"].strip()
                telegram_status["running"] = False
            if "allowedChatIds" in payload:
                cleaned_ids = sorted(parse_allowed_telegram_chat_ids(payload.get("allowedChatIds", "")))
                state.setdefault("telegramConfig", {})["allowedChatIds"] = ", ".join(cleaned_ids)
            if "apiKey" in payload:
                api_key = payload["apiKey"].strip()
                if api_key:
                    with state_lock:
                        with open(SECRET_FILE + ".tmp", "w", encoding="utf-8") as secrets_file:
                            json.dump({"openaiApiKey": api_key}, secrets_file)
                        os.replace(SECRET_FILE + ".tmp", SECRET_FILE)
            if "apiUrl" in payload and payload["apiUrl"].strip():
                state.setdefault("aiConfig", {})["apiUrl"] = payload["apiUrl"].strip()
            if "model" in payload and payload["model"].strip():
                state.setdefault("aiConfig", {})["model"] = payload["model"].strip()
            save_state(state)
            self._send_json({"ok": True})
            return

        self.send_error(404, "Not Found")

def notify_store_monitor_telegram(report, previous_state):
    state = load_state()
    tg = state.get("telegramConfig", {})
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or tg.get("botToken", "").strip()
    if not token:
        return
    env_allowed = os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
    cfg_allowed = tg.get("allowedChatIds", DEFAULT_TELEGRAM_ALLOWED_CHAT_IDS)
    allowed_ids = sorted(parse_allowed_telegram_chat_ids(env_allowed) | parse_allowed_telegram_chat_ids(cfg_allowed))
    if not allowed_ids:
        return

    new_state = report.get("state")
    attempts = report.get("attempts") or []
    last = attempts[-1] if attempts else {}
    url = last.get("url") or "https://tienda-misswapas.gdtwo.com/"
    detail = last.get("error") or (f"HTTP {last.get('status')}" if last.get("status") else "sin respuesta")
    trigger = report.get("trigger")

    message = None
    if new_state != "online" and (previous_state in (None, "online") or trigger == "manual"):
        if new_state == "possible_down":
            message = (
                f"ALERTA: la tienda {url} no está en línea.\n"
                f"Resultado tras {len(attempts)} intento(s): {detail}.\n"
                "Revisá el servicio en EasyPanel."
            )
        elif new_state == "degraded":
            message = (
                f"ALERTA: la tienda {url} respondió, pero no se detectó el contenido del catálogo.\n"
                f"Detalle: {detail}."
            )
        else:
            message = f"AVISO: no se pudo verificar el estado de {url} ({detail})."
    elif new_state == "online" and previous_state not in (None, "online"):
        message = f"RECUPERADA: la tienda {url} volvió a estar Online con normalidad."

    if not message:
        return
    for cid in allowed_ids:
        try:
            send_telegram_message(token, cid, message)
        except Exception as err:
            print(f"[Telegram] Error enviando alerta de tienda a {cid}: {err}", flush=True)


def notify_owner_telegram_message(text):
    state = load_state()
    tg = state.get("telegramConfig", {})
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or tg.get("botToken", "").strip()
    if not token:
        return
    env_allowed = os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
    cfg_allowed = tg.get("allowedChatIds", DEFAULT_TELEGRAM_ALLOWED_CHAT_IDS)
    allowed_ids = sorted(parse_allowed_telegram_chat_ids(env_allowed) | parse_allowed_telegram_chat_ids(cfg_allowed))
    for cid in allowed_ids:
        try:
            send_telegram_message(token, cid, text)
        except Exception as err:
            print(f"[Telegram] Error enviando aviso al dueño ({cid}): {err}", flush=True)


from store_monitor import StoreMonitor
from orders_service import OrdersService
from customers_service import CustomersService
access_control = AccessControl(DATA_DIR, os.environ.get("PUBLIC_PANEL_URL", ""), os.environ.get("ARIEL_LOCAL_SETUP") == "1")
store_monitor = StoreMonitor(
    os.path.join(DATA_DIR, "store-monitor.sqlite3"),
    lambda: load_state().get("storeCatalog") or load_state().get("products", []),
    on_result=notify_store_monitor_telegram,
)
orders_service = OrdersService(
    DATA_DIR,
    public_panel_url=os.environ.get("PUBLIC_PANEL_URL", "https://ariel.gdtwo.com"),
    store_url="https://tienda-misswapas.gdtwo.com",
    telegram_notifier=notify_owner_telegram_message,
)
customers_service = CustomersService(
    DATA_DIR,
    public_panel_url=os.environ.get("PUBLIC_PANEL_URL", "https://ariel.gdtwo.com"),
    telegram_notifier=notify_owner_telegram_message,
)

if __name__ == "__main__":
    store_monitor.start()
    if os.environ.get("ENABLE_TELEGRAM", "1") != "0":
        threading.Thread(target=telegram_polling_loop, daemon=True).start()
    host = "127.0.0.1" if access_control.local_setup else "0.0.0.0"
    port = int(os.environ.get("PORT", "4567"))
    server = ThreadedHTTPServer((host, port), AgentRequestHandler)
    print(f"Ariel escuchando en el puerto {port}", flush=True)
    server.serve_forever()
