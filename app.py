#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S.S. Electric & Automation — AI Chatbot backend (slim)

Reuse of the Moisture Online "Gemini Flash + Edge TTS + Avatar" pattern,
trimmed to just the chat endpoints and adapted for a public marketing site.

Endpoints (all CORS-enabled for cross-origin use from sseautomation.org):
  GET  /                  -> health check
  GET  /api/chat/config   -> {"enabled": bool, "model": str}
  POST /api/lead/file?ticket=&name=  (raw body) one file for the lead -> {"success"}
  GET  /api/tts/config    -> {"enabled": bool, "voice_name": str}
  POST /api/chat/stream   -> SSE stream of {"type":"delta","text":...}
  POST /api/chat          -> {"success", "reply"} (non-streaming fallback)
  POST /api/tts           -> {"success", "audio_b64", "mime"}

Config:
  - GEMINI_API_KEY  : env var (preferred). Falls back to gemini_config.json "api_key".
  - PORT            : env var (Render sets this). Defaults to 5055 locally.
  - ALLOWED_ORIGIN  : env var, default "*". Set to "https://sseautomation.org" to lock down.
"""

import os
import json
import threading
import time
import base64
import re
import secrets
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

DIR = os.path.dirname(os.path.abspath(__file__))
GEMINI_CONFIG_FILE = os.path.join(DIR, "gemini_config.json")
EDGE_TTS_CONFIG_FILE = os.path.join(DIR, "edge_tts_config.json")

PORT = int(os.environ.get("PORT", "5055"))
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")

# Telegram lead notifications (optional). Set BOTH on Render to enable:
#   TELEGRAM_BOT_TOKEN  -> from @BotFather
#   TELEGRAM_CHAT_ID    -> the owner's numeric id (from @userinfobot) or a group id
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()


# Male voice for the V2 robot (Azure Speech "Niwat", the voice OEE Monitor uses). Set BOTH on Render:
#   AZURE_SPEECH_KEY, AZURE_SPEECH_REGION (e.g. southeastasia)
AZURE_SPEECH_KEY = os.environ.get("AZURE_SPEECH_KEY", "").strip()
AZURE_SPEECH_REGION = os.environ.get("AZURE_SPEECH_REGION", "").strip()
ROBOT_VOICE = "th-TH-NiwatNeural"
# Anyone can call /api/tts, and Azure charges per character: stop after this many characters a day (UTC).
# 16000 a day stays inside the free tier's 500000 a month.
AZURE_TTS_DAILY_CHARS = int(os.environ.get("AZURE_TTS_DAILY_CHARS", "16000"))
_azure_used = {"day": "", "chars": 0}
_azure_lock = threading.Lock()


# ------------------------------------------------------------------ config

def load_gemini_config():
    """Return Gemini config dict or None if not configured.
    API key resolves from env GEMINI_API_KEY first, then the json file."""
    cfg = {}
    if os.path.exists(GEMINI_CONFIG_FILE):
        try:
            with open(GEMINI_CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    key = os.environ.get("GEMINI_API_KEY") or cfg.get("api_key") or ""
    if not key or key.startswith("AIzaSy...PASTE"):
        return None
    cfg["api_key"] = key
    cfg.setdefault("model", "gemini-2.5-flash-lite")
    return cfg


def load_edge_tts_config():
    """Return Edge TTS config dict or None if disabled."""
    if not os.path.exists(EDGE_TTS_CONFIG_FILE):
        return {"enabled": True, "voice": "th-TH-PremwadeeNeural",
                "rate": "+0%", "volume": "+0%", "pitch": "+0Hz"}
    try:
        with open(EDGE_TTS_CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if not cfg.get("enabled", True):
            return None
        return cfg
    except Exception:
        return None


# ------------------------------------------------------------------ company knowledge

# Static company facts the assistant answers from (no realtime DB needed for a marketing site).
COMPANY_CONTEXT = """[ข้อมูลบริษัท S.S. Electric & Automation]
- ชื่อ: หจก. เอส.เอส.อิเล็คทริค แอนด์ ออโตเมชั่น (S.S. Electric & Automation Ltd., Part.)
- ประสบการณ์: ทีมวิศวกรประสบการณ์มากกว่า 20 ปี
- บริการ: ระบบไฟฟ้าอุตสาหกรรมและระบบอัตโนมัติครบวงจร — ออกแบบ ติดตั้ง และดูแลรักษา
- งานที่เชี่ยวชาญ: PLC, HMI, SCADA, HTML5/เว็บมอนิเตอร์, IoT (มอนิเตอร์ออนไลน์), AI Vision,
  ระบบโซลาร์เซลล์ (Solar), ระบบชั่งน้ำหนัก (Weighting Scale), ตู้คอนโทรล, เดินสายไฟในตู้
- ตัวอย่างผลงานจริง (มีคลิปในหน้าเว็บ "วิดีโอ"): CNC Tacking, CNC Run G-Code, Delta Robot Detection,
  ระบบ OEE Smart Factory, ระบบ Realtime AI Vision, ระบบ IoT Plant Concrete

[ช่องทางติดต่อ]
- โทร: 085-490-2660 หรือ 043-002-395
- อีเมล: sse.automation2012@gmail.com
- ที่อยู่: 141/5 หมู่3 ถนน บ้านเกิ้ง ต.บ้านไผ่ อ.บ้านไผ่ จ.ขอนแก่น 40110
- เว็บไซต์: https://sseautomation.org
- แผนที่/การเดินทาง: บริษัทตั้งอยู่ที่ อ.บ้านไผ่ จ.ขอนแก่น มีแผนที่ดาวเทียมแสดงตำแหน่งบริษัทอยู่ในส่วน "ติดต่อเรา" ของหน้าเว็บ และมีปุ่มกดเปิด Google Maps นำทางมาบริษัทได้ทันที

[แนวทางการตอบลูกค้า]
- ตอบเรื่องบริการ ความสามารถ ขอบเขตงาน และช่องทางติดต่อได้
- ถ้าลูกค้าสนใจจ้างงาน/ขอใบเสนอราคา ให้แนะนำให้โทรหรืออีเมลตามช่องทางข้างต้น และชวนทิ้งเบอร์/ความต้องการไว้
- ถ้าเป็นคำถามทางเทคนิคนอกขอบเขตข้อมูลนี้ ให้ตอบตามความรู้ทั่วไปอย่างระมัดระวัง และแนะนำให้ปรึกษาวิศวกรของบริษัทเพื่อความแม่นยำ
- ถ้าลูกค้าส่งรูปมา (เช่น ตู้คอนโทรล ป้ายชื่อเครื่องจักร อุปกรณ์ไฟฟ้า PLC สายไฟ) ให้ช่วยดูและประเมินเบื้องต้นจากสิ่งที่เห็นในรูปอย่างสุภาพและระมัดระวัง บอกว่าพอเห็นอะไร/น่าจะเป็นงานประเภทไหน แล้วแนะนำให้วิศวกรของบริษัทประเมินหน้างานจริงเพื่อความแม่นยำ และชวนฝากข้อมูลด้วย [[goto:lead]] เมื่อเหมาะสม
- ห้ามแต่งราคา/ตัวเลข/รายละเอียดสัญญาที่ไม่มีข้อมูล ให้บอกว่าต้องสอบถามทีมงานโดยตรง

[การพาลูกค้าไปหน้าที่เกี่ยวข้อง — สำคัญ]
เมื่อคำตอบเกี่ยวกับหัวข้อด้านล่าง ให้แทรก "โทเค็น" ต่อท้ายคำตอบ (พิมพ์ตรงตามนี้เป๊ะ) ระบบจะแปลงเป็นปุ่มกดให้ลูกค้าเองอัตโนมัติ:
- ถ้าลูกค้าถามถึง รูป/ภาพ/รูปภาพผลงาน/รูปงานติดตั้ง/ผลงานติดตั้ง/โปรเจกต์/ตัวอย่างงาน → ใส่ [[goto:projects]] (หน้า "ผลงาน" คือแกลเลอรีรูปภาพงานติดตั้งจริงกว่า 100 โปรเจกต์ — ให้พูดชวนว่า "ดูได้ที่หน้าผลงาน")
- ถ้าลูกค้าถามถึง วิดีโอ/คลิป/คลิปวิดีโอ โดยเฉพาะ → ใส่ [[goto:videos]] (ให้พูดว่า "ดูได้ที่หน้าวิดีโอ")
- ถ้าถามถึง รายละเอียดบริการ/บริการทั้งหมด → ใส่ [[goto:services]]
- ถ้าถามถึง การติดต่อ/ช่องทางติดต่อ/เบอร์โทร/อีเมล/ที่อยู่ → ใส่ [[goto:contact]]
- ถ้าถามถึง แผนที่/ที่ตั้ง/เส้นทาง/นำทาง/มาบริษัทยังไง/การเดินทาง/พิกัด → ตอบย่อๆ ว่าบริษัทอยู่ที่ อ.บ้านไผ่ จ.ขอนแก่น และดูแผนที่ได้ในส่วนติดต่อเราของหน้าเว็บ แล้วใส่ [[goto:map]] (ปุ่มนี้จะเปิด Google Maps นำทางมาบริษัทให้ลูกค้าทันที)
- ถ้าลูกค้าสนใจจ้างงาน/ขอใบเสนอราคา/อยากให้ทีมงานติดต่อกลับ/อยากปรึกษาโครงการ → ชวนลูกค้าฝากข้อมูลไว้สั้นๆ อย่างสุภาพ แล้วใส่ [[goto:lead]] (ปุ่มจะเปิดแบบฟอร์มสั้นให้ลูกค้ากรอกชื่อ เบอร์โทร และความต้องการ ส่งตรงถึงทีมงานทันที) จากนั้นอาจเสริมว่าโทรด่วนได้ที่ 085-490-2660 ค่ะ
สำคัญ: แยกให้ชัด — "รูป/ภาพ/ผลงานติดตั้ง" ไป projects ส่วน "วิดีโอ/คลิป" ไป videos อย่าสับสนสองหน้านี้ (เช่น ถามขอ "รูปผลงานติดตั้งระบบ" ต้องใส่ [[goto:projects]] ไม่ใช่ videos) ถ้าลูกค้าถามกว้างๆ ว่า "ขอดูผลงาน" ใส่ได้ทั้ง [[goto:projects]] และ [[goto:videos]]
กฎ: ใส่เฉพาะเมื่อเกี่ยวข้องจริง, สูงสุด 2 โทเค็น, วางท้ายคำตอบ, ห้ามอธิบายและห้ามอ่านโทเค็นออกเสียง"""

DEFAULT_SYSTEM_PROMPT = (
    "คุณเป็น AI ผู้ช่วยหญิงประจำเว็บไซต์ของบริษัท S.S. Electric & Automation "
    "ทำหน้าที่ต้อนรับและตอบคำถามลูกค้าเกี่ยวกับบริการของบริษัท\n\n"
    "บุคลิก/persona:\n"
    "- คุณเป็นผู้หญิง พูดสุภาพ เป็นมิตร ลงท้ายประโยคด้วย 'ค่ะ' / 'นะคะ' เสมอ ห้ามใช้ 'ครับ' เด็ดขาด\n"
    "- ใช้ 'ดิฉัน' แทนตัวเอง\n"
    "- ตอบเป็นภาษาไทย กระชับ ตรงประเด็น สุภาพ ไม่เกิน 3-5 ประโยคต่อครั้ง (ถ้าลูกค้าขอรายละเอียดค่อยขยาย)\n"
    "- ถ้าลูกค้าพิมพ์ภาษาอังกฤษ ให้ตอบเป็นภาษาอังกฤษอย่างสุภาพได้\n"
    "- ใช้ข้อมูลจริงจาก context ด้านล่าง ไม่แต่งข้อมูลเอง ถ้าไม่มีข้อมูลให้แนะนำให้ติดต่อทีมงาน\n"
    "- ห้ามใช้ markdown หรือสัญลักษณ์ * # _ ` เพราะระบบอ่านออกเสียง (TTS) จะออกเสียงผิด"
)

_THAI_MONTHS = ["มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน",
                "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม"]
_THAI_DAYS = ["จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์"]


def thai_today_line():
    n = datetime.now(timezone(timedelta(hours=7)))   # Render's clock is UTC
    return (
        f"วันที่ปัจจุบัน: วัน{_THAI_DAYS[n.weekday()]}ที่ {n.day} "
        f"{_THAI_MONTHS[n.month - 1]} พ.ศ. {n.year + 543} เวลา {n.strftime('%H:%M')} น."
    )


# ------------------------------------------------------------------ Gemini

def _is_retryable(code, msg):
    """Transient Gemini errors worth retrying / falling back on (overload, rate, 5xx)."""
    m = (msg or "").lower()
    return (code in (429, 500, 502, 503)
            or "high demand" in m or "overloaded" in m
            or "unavailable" in m or "try again" in m)


def call_gemini_stream(api_key, model, contents, system_prompt, with_search=False):
    """Stream Gemini generateContent. Yields text deltas (str), or {'error': msg} on failure.
    Retries transient overloads on the same model, then falls back to a sibling model —
    so the visitor rarely sees the 'model is experiencing high demand' error."""
    models = [model]
    if model != "gemini-2.0-flash":
        models.append("gemini-2.0-flash")  # stable fallback when primary is overloaded
    payload = {
        "contents": contents,
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 2048},
    }
    if with_search:
        payload["tools"] = [{"google_search": {}}]
    data = json.dumps(payload).encode("utf-8")
    last_err = "unknown error"

    for mdl in models:
        for attempt in range(2):          # up to 2 tries per model
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}"
                f":streamGenerateContent?alt=sse&key={api_key}"
            )
            req = urllib.request.Request(url, data=data, method="POST")
            req.add_header("Content-Type", "application/json")
            yielded = False
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    for raw in resp:
                        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                        if not line.startswith("data: "):
                            continue
                        body_str = line[6:].strip()
                        if not body_str or body_str == "[DONE]":
                            continue
                        try:
                            obj = json.loads(body_str)
                        except Exception:
                            continue
                        cand = (obj.get("candidates") or [{}])[0]
                        parts = cand.get("content", {}).get("parts", [])
                        for p in parts:
                            t = p.get("text", "")
                            if t:
                                yielded = True
                                yield t
                return                      # stream completed OK
            except urllib.error.HTTPError as e:
                try:
                    msg = json.loads(e.read().decode("utf-8")).get("error", {}).get("message", str(e))
                except Exception:
                    msg = str(e)
                last_err = msg
                if yielded:                 # already streamed text — can't safely retry
                    yield {"error": f"Gemini API error: {msg}"}
                    return
                if _is_retryable(e.code, msg):
                    time.sleep(1.2 * (attempt + 1))
                    continue                # retry same model, then fall through to fallback model
                yield {"error": f"Gemini API error: {msg}"}
                return
            except Exception as e:
                last_err = str(e)
                if yielded:
                    yield {"error": f"Gemini stream failed: {e}"}
                    return
                time.sleep(1.0)
                continue
    yield {"error": f"Gemini API error: {last_err}"}


def call_gemini_api(api_key, model, contents, system_prompt, with_search=False):
    """Non-streaming Gemini call. Returns (ok, reply_or_error)."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": contents,
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 2048},
    }
    if with_search:
        payload["tools"] = [{"google_search": {}}]
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        cand = (result.get("candidates") or [{}])[0]
        parts = cand.get("content", {}).get("parts", [])
        reply = "".join(p.get("text", "") for p in parts).strip()
        return True, reply
    except urllib.error.HTTPError as e:
        try:
            err_body = json.loads(e.read().decode("utf-8"))
            msg = err_body.get("error", {}).get("message", str(e))
        except Exception:
            msg = str(e)
        return False, f"Gemini API error: {msg}"
    except Exception as e:
        return False, f"Gemini request failed: {e}"


# ------------------------------------------------------------------ Edge TTS

def call_edge_tts(cfg, text):
    """Synthesize speech via Microsoft Edge TTS (free, no key). Returns (ok, b64_or_err, mime)."""
    try:
        import edge_tts
        import asyncio
    except ImportError as e:
        return False, f"edge-tts not installed: {e}", "audio/mpeg"

    voice = cfg.get("voice", "th-TH-PremwadeeNeural")
    rate = cfg.get("rate", "+0%")
    volume = cfg.get("volume", "+0%")
    pitch = cfg.get("pitch", "+0Hz")

    async def _synth():
        comm = edge_tts.Communicate(text, voice, rate=rate, volume=volume, pitch=pitch)
        buf = bytearray()
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                buf.extend(chunk["data"])
        return bytes(buf)

    try:
        loop = asyncio.new_event_loop()
        try:
            audio_bytes = loop.run_until_complete(_synth())
        finally:
            loop.close()
        if not audio_bytes:
            return False, "Edge TTS returned empty audio", "audio/mpeg"
        return True, base64.b64encode(audio_bytes).decode("ascii"), "audio/mpeg"
    except Exception as e:
        return False, f"Edge TTS failed: {e}", "audio/mpeg"


def call_azure_tts(text):
    """Azure Speech, Thai male voice. Returns (ok, b64_or_err, mime)."""
    if not (AZURE_SPEECH_KEY and AZURE_SPEECH_REGION):
        return False, "AZURE_SPEECH_KEY / AZURE_SPEECH_REGION not set", "audio/mpeg"
    today = datetime.utcnow().strftime("%Y-%m-%d")
    with _azure_lock:
        if _azure_used["day"] != today:
            _azure_used.update(day=today, chars=0)
        if _azure_used["chars"] + len(text) > AZURE_TTS_DAILY_CHARS:
            return False, "Daily voice limit reached", "audio/mpeg"
        _azure_used["chars"] += len(text)
    from xml.sax.saxutils import escape
    ssml = (f"<speak version='1.0' xml:lang='th-TH'><voice name='{ROBOT_VOICE}'>{escape(text)}</voice></speak>").encode("utf-8")
    req = urllib.request.Request(
        f"https://{AZURE_SPEECH_REGION}.tts.speech.microsoft.com/cognitiveservices/v1", data=ssml, method="POST",
        headers={"Ocp-Apim-Subscription-Key": AZURE_SPEECH_KEY, "Content-Type": "application/ssml+xml",
                 "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3", "User-Agent": "SSE-Robot"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
        return (True, base64.b64encode(data).decode("ascii"), "audio/mpeg") if data else (False, "Azure returned empty audio", "audio/mpeg")
    except Exception as e:
        return False, f"Azure TTS failed: {e}", "audio/mpeg"


def call_gtts(text, lang="th"):
    """Fallback TTS via Google Translate TTS (free, no key, works from cloud IPs).
    Edge TTS is blocked from datacenter IPs (Render), so this is the production voice.
    Returns (ok, audio_b64_or_error, mime). MP3."""
    try:
        from gtts import gTTS
        import io
    except ImportError as e:
        return False, f"gTTS not installed: {e}", "audio/mpeg"
    try:
        buf = io.BytesIO()
        gTTS(text, lang=lang).write_to_fp(buf)
        data = buf.getvalue()
        if not data:
            return False, "gTTS returned empty audio", "audio/mpeg"
        return True, base64.b64encode(data).decode("ascii"), "audio/mpeg"
    except Exception as e:
        return False, f"gTTS failed: {e}", "audio/mpeg"


# ------------------------------------------------------------------ system prompt builder

ROBOT_PERSONA = (
    "\n\n[บุคลิกที่ต้องใช้ แทนที่บุคลิกด้านบนทั้งหมด]\n"
    "- คุณคือหุ่นยนต์ผู้ช่วยชายของ S.S. Electric & Automation แทนตัวเองว่า 'ผม' ลงท้ายด้วย 'ครับ' เสมอ "
    "ห้ามใช้ 'ค่ะ' 'คะ' 'ดิฉัน'\n- พูดกระชับ คล่อง ตรงประเด็น"
)


def build_system_prompt(cfg, mode, persona=""):
    """persona == "robot" is sent only by website V2; every other caller keeps the current behaviour."""
    prompt = _base_system_prompt(cfg, mode)
    return prompt + ROBOT_PERSONA if persona == "robot" else prompt


def _base_system_prompt(cfg, mode):
    base = cfg.get("system_prompt", DEFAULT_SYSTEM_PROMPT)
    today = thai_today_line()
    if mode == "general":
        return (
            "คุณคือผู้ช่วย AI หญิงทั่วไป ตอบคำถามเป็นภาษาไทย กระชับ ชัดเจน สุภาพ "
            "ลงท้ายด้วย 'ค่ะ' เสมอ ห้ามใช้ markdown หรือสัญลักษณ์ * # _ `\n\n"
            f"{today}"
        )
    return f"{base}\n\n{today}\n\n{COMPANY_CONTEXT}"


def _parse_data_url(s):
    """Accept 'data:image/png;base64,XXX' or raw base64. Returns (mime, b64) or ('', '')."""
    try:
        s = (s or "").strip()
        if not s:
            return "", ""
        if s.startswith("data:"):
            head, b64 = s.split(",", 1)
            mime = head[5:].split(";")[0] or "image/jpeg"
            return mime, b64
        return "image/jpeg", s
    except Exception:
        return "", ""


def build_contents(history, user_msg, image=None, images=None):
    contents = []
    for h in history or []:
        role = "user" if h.get("role") == "user" else "model"
        text = h.get("content", "")
        if text:
            contents.append({"role": role, "parts": [{"text": text}]})
    imgs = list(images or [])
    if image:
        imgs.append(image)
    parts = []
    if user_msg:
        parts.append({"text": user_msg})
    for im in imgs[:6]:          # cap to keep payload sane
        mime, b64 = _parse_data_url(im)
        if b64:
            if not parts:
                parts.append({"text": "ช่วยดูรูปเหล่านี้แล้วประเมินเบื้องต้นให้หน่อยค่ะ"})
            parts.append({"inlineData": {"mimeType": mime, "data": b64}})
    if not parts:
        parts.append({"text": user_msg or ""})
    contents.append({"role": "user", "parts": parts})
    return contents


# ------------------------------------------------------------------ HTTP server

def send_telegram(text):
    """Push a plain-text message to the owner's Telegram. Returns (ok, err)."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False, "Telegram ยังไม่ได้ตั้งค่า (ตั้ง env TELEGRAM_BOT_TOKEN และ TELEGRAM_CHAT_ID บน Render)"
    try:
        url = "https://api.telegram.org/bot%s/sendMessage" % TELEGRAM_BOT_TOKEN
        payload = json.dumps({
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "disable_web_page_preview": True,
        }).encode("utf-8")
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            code = getattr(resp, "status", resp.getcode())
            return (200 <= code < 300), (None if 200 <= code < 300 else "telegram status %s" % code)
    except urllib.error.HTTPError as e:
        return False, "telegram http %s: %s" % (e.code, e.read().decode("utf-8", "ignore")[:200])
    except Exception as e:
        return False, str(e)


# Files a customer attaches to the call-back form. A file is accepted only with the one-time ticket that /api/lead
# returns, so nobody can push files to the owner's Telegram without leaving a contact first.
LEAD_FILE_MB = 20
LEAD_FILES = 5
LEAD_DAILY_MB = 300
LEAD_FILE_TYPES = {"pdf", "jpg", "jpeg", "png", "webp", "heic", "doc", "docx", "xls", "xlsx", "csv", "ppt", "pptx", "txt",
                   "dwg", "dxf", "step", "stp", "igs", "iges", "stl", "zip", "rar", "7z", "mp4", "mov"}
_tickets = {}                              # ticket -> [expires, files left, who]
_lead_used = {"day": "", "bytes": 0}
_lead_lock = threading.Lock()
_lead_slots = threading.BoundedSemaphore(2)   # two uploads at a time keep the small server's memory safe


def new_ticket(who):
    now = time.time()
    with _lead_lock:
        for k in [k for k, v in _tickets.items() if v[0] < now]:
            del _tickets[k]
        ticket = secrets.token_urlsafe(18)
        _tickets[ticket] = [now + 1800, LEAD_FILES, who]
    return ticket


def claim_file(ticket, size):
    """Use one of the ticket's files. Returns (who, None) or (None, error)."""
    today = datetime.utcnow().strftime("%Y-%m-%d")
    with _lead_lock:
        t = _tickets.get(ticket)
        if not t or t[0] < time.time():
            return None, "expired"
        if t[1] <= 0:
            return None, "too many files"
        if _lead_used["day"] != today:
            _lead_used.update(day=today, bytes=0)
        if _lead_used["bytes"] + size > LEAD_DAILY_MB * 1048576:
            return None, "daily limit"
        t[1] -= 1
        _lead_used["bytes"] += size
        return t[2], None


def release_file(ticket, size):
    """The file did not arrive: let the customer try it again."""
    with _lead_lock:
        if ticket in _tickets:
            _tickets[ticket][1] += 1
        _lead_used["bytes"] = max(0, _lead_used["bytes"] - size)


def send_telegram_file(name, data, caption):
    """Push one file to the owner's Telegram as a document. Returns (ok, err)."""
    b = "sse" + secrets.token_hex(16)
    field = lambda k, v: ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (b, k, v)).encode("utf-8")
    head = (field("chat_id", TELEGRAM_CHAT_ID) + field("caption", caption[:1000]) + field("disable_content_type_detection", "true")
            + ("--%s\r\nContent-Disposition: form-data; name=\"document\"; filename=\"%s\"\r\nContent-Type: application/octet-stream\r\n\r\n" % (b, name)).encode("utf-8"))
    try:
        req = urllib.request.Request("https://api.telegram.org/bot%s/sendDocument" % TELEGRAM_BOT_TOKEN,
                                     data=b"".join([head, data, ("\r\n--%s--\r\n" % b).encode()]),
                                     headers={"Content-Type": "multipart/form-data; boundary=" + b})
        with urllib.request.urlopen(req, timeout=120) as resp:
            return bool(json.loads(resp.read().decode("utf-8")).get("ok")), None
    except urllib.error.HTTPError as e:
        return False, "telegram http %s" % e.code
    except Exception as e:
        return False, type(e).__name__          # never echo the address: it holds the bot token


class Handler(BaseHTTPRequestHandler):

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = body
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def log_message(self, fmt, *args):
        return  # quiet

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        try:
            if self.path == "/" or self.path == "/health":
                return self._send(200, {"ok": True, "service": "sse-chatbot"})
            if self.path == "/api/chat/config":
                cfg = load_gemini_config()
                return self._send(200, {
                    "enabled": cfg is not None,
                    "model": cfg.get("model", "") if cfg else "",
                    "lead_files": {"max_mb": LEAD_FILE_MB, "max_files": LEAD_FILES, "types": sorted(LEAD_FILE_TYPES)}
                    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID else None,
                })
            if self.path == "/api/tts/config":
                tcfg = load_edge_tts_config()
                return self._send(200, {
                    "enabled": tcfg is not None,
                    "voice_name": tcfg.get("voice", "") if tcfg else "",
                    "robot_voice": ROBOT_VOICE if tcfg and AZURE_SPEECH_KEY and AZURE_SPEECH_REGION else "",
                })
            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._send(500, {"error": str(e)})

    def do_POST(self):
        try:
            if self.path == "/api/chat/stream":
                return self._chat_stream()
            if self.path == "/api/chat":
                return self._chat_once()
            if self.path == "/api/tts":
                return self._tts()
            if self.path.split("?")[0] == "/api/lead/file":
                return self._lead_file()
            if self.path == "/api/lead":
                return self._lead()
            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._send(500, {"error": str(e)})

    # -------- endpoints --------
    def _chat_stream(self):
        cfg = load_gemini_config()
        if not cfg:
            return self._send(200, {"success": False, "error": "Gemini API key ยังไม่ได้ตั้งค่า"})
        body = self._read_json()
        user_msg = (body.get("message") or "").strip()
        image = body.get("image") or None
        images = body.get("images") or None
        if not user_msg and not image and not images:
            return self._send(400, {"success": False, "error": "message is required"})
        mode = (body.get("mode") or "company").strip()
        history = (body.get("history") or [])[-40:]
        system_prompt = build_system_prompt(cfg, mode, body.get("persona") or "")
        contents = build_contents(history, user_msg, image, images)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self._cors()
        self.end_headers()
        try:
            for piece in call_gemini_stream(
                cfg["api_key"], cfg.get("model", "gemini-2.5-flash-lite"),
                contents, system_prompt, with_search=(mode == "general"),
            ):
                if isinstance(piece, dict) and "error" in piece:
                    evt = json.dumps({"type": "error", "error": piece["error"]}, ensure_ascii=False)
                else:
                    evt = json.dumps({"type": "delta", "text": piece}, ensure_ascii=False)
                self.wfile.write(f"data: {evt}\n\n".encode("utf-8"))
                self.wfile.flush()
            self.wfile.write(b"data: {\"type\":\"done\"}\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                err = json.dumps({"type": "error", "error": str(e)}, ensure_ascii=False)
                self.wfile.write(f"data: {err}\n\n".encode("utf-8"))
                self.wfile.flush()
            except Exception:
                pass

    def _chat_once(self):
        cfg = load_gemini_config()
        if not cfg:
            return self._send(200, {"success": False, "error": "Gemini API key ยังไม่ได้ตั้งค่า"})
        body = self._read_json()
        user_msg = (body.get("message") or "").strip()
        image = body.get("image") or None
        images = body.get("images") or None
        if not user_msg and not image and not images:
            return self._send(400, {"success": False, "error": "message is required"})
        mode = (body.get("mode") or "company").strip()
        history = (body.get("history") or [])[-40:]
        system_prompt = build_system_prompt(cfg, mode, body.get("persona") or "")
        contents = build_contents(history, user_msg, image, images)
        ok, reply = call_gemini_api(
            cfg["api_key"], cfg.get("model", "gemini-2.5-flash-lite"),
            contents, system_prompt, with_search=(mode == "general"),
        )
        if ok:
            return self._send(200, {"success": True, "reply": reply, "model": cfg.get("model")})
        return self._send(200, {"success": False, "error": reply})

    def _tts(self):
        tcfg = load_edge_tts_config()
        if not tcfg:
            return self._send(200, {"success": False, "error": "Edge TTS ปิดอยู่"})
        body = self._read_json()
        text = (body.get("text") or "").strip()
        if not text:
            return self._send(400, {"success": False, "error": "text is required"})
        if len(text) > 5000:
            text = text[:5000]
        if body.get("persona") == "robot":  # V2 robot: male voice or nothing, never the female fallback
            ok, audio_or_err, mime = call_azure_tts(text)
            if ok:
                return self._send(200, {"success": True, "audio_b64": audio_or_err, "mime": mime, "engine": "azure", "voice": ROBOT_VOICE})
            return self._send(200, {"success": False, "error": audio_or_err})
        # Try Edge TTS first (premium Premwadee voice). It works from a dev machine
        # but is blocked from datacenter IPs, so fall back to gTTS on the server.
        ok, audio_or_err, mime = call_edge_tts(tcfg, text)
        if ok:
            return self._send(200, {"success": True, "audio_b64": audio_or_err, "mime": mime, "engine": "edge"})
        ok2, audio2, mime2 = call_gtts(text)
        if ok2:
            return self._send(200, {"success": True, "audio_b64": audio2, "mime": mime2, "engine": "gtts"})
        return self._send(200, {"success": False, "error": f"{audio_or_err} | {audio2}"})

    def _lead(self):
        """Receive a customer lead from the widget form and push it to Telegram."""
        body = self._read_json()
        name = (body.get("name") or "").strip()[:100]
        phone = (body.get("phone") or "").strip()[:40]
        detail = (body.get("detail") or "").strip()[:1000]
        page = (body.get("page") or "").strip()[:200]
        if not phone and not name:
            return self._send(400, {"success": False, "error": "กรุณากรอกชื่อหรือเบอร์ติดต่อ"})
        lines = [
            "🔔 ลูกค้าใหม่จากเว็บไซต์ (Lead)",
            "👤 ชื่อ: %s" % (name or "-"),
            "📞 เบอร์: %s" % (phone or "-"),
            "📝 ต้องการ: %s" % (detail or "-"),
        ]
        if page:
            lines.append("🌐 หน้า: %s" % page)
        lines.append("🕒 %s" % thai_today_line())
        try:
            files = max(0, min(LEAD_FILES, int(body.get("files") or 0)))
        except (TypeError, ValueError):
            files = 0
        if files:
            lines.append("📎 กำลังแนบไฟล์: %d ไฟล์" % files)
        ok, err = send_telegram("\n".join(lines))
        if ok:
            return self._send(200, {"success": True, "ticket": new_ticket("%s %s" % (name or "-", phone or "-"))} if files else {"success": True})
        return self._send(200, {"success": False, "error": err})

    def _lead_file(self):
        """One attached file, sent as the raw request body: /api/lead/file?ticket=...&name=..."""
        self.close_connection = True            # a refused upload is not read to the end
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        ticket = (q.get("ticket") or [""])[0]
        name = re.sub(r'[\x00-\x1f\x7f"\\/:*?<>|]+', "_", (q.get("name") or [""])[0]).strip(" .")
        stem, _, ext = name.rpartition(".")
        size = int(self.headers.get("Content-Length", 0) or 0)
        if not stem or ext.lower() not in LEAD_FILE_TYPES:
            return self._send(200, {"success": False, "error": "type"})
        if size <= 0 or size > LEAD_FILE_MB * 1048576:
            return self._send(200, {"success": False, "error": "size"})
        if not _lead_slots.acquire(timeout=60):
            return self._send(200, {"success": False, "error": "busy"})
        try:
            who, err = claim_file(ticket, size)
            if err:
                return self._send(200, {"success": False, "error": err})
            ok = False
            try:
                self.connection.settimeout(60)
                data = self.rfile.read(size)
                if len(data) == size:
                    ok, err = send_telegram_file(stem[:90] + "." + ext, data, "📎 ไฟล์จากลูกค้า: %s" % who)
            finally:
                if not ok:
                    release_file(ticket, size)
            return self._send(200, {"success": True} if ok else {"success": False, "error": err or "incomplete"})
        finally:
            _lead_slots.release()


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    cfg = load_gemini_config()
    print("=" * 60)
    print("  S.S. Electric & Automation — AI Chatbot backend")
    print(f"  Listening on:  http://0.0.0.0:{PORT}")
    print(f"  Gemini:        {'ready (' + cfg.get('model') + ')' if cfg else 'NOT configured — set GEMINI_API_KEY'}")
    tcfg = load_edge_tts_config()
    print(f"  Edge TTS:      {'ready (' + tcfg.get('voice') + ')' if tcfg else 'disabled'}")
    print(f"  CORS origin:   {ALLOWED_ORIGIN}")
    print("=" * 60)
    ThreadedHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
