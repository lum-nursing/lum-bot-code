# -*- coding: utf-8 -*-
"""
LUM Nursing bot - Telegram bot for Mohamed's nursing class.

Sections:
  1. المذاكرة: study any indexed file -> ask questions (page-cited from the
     file itself) or take an auto-corrected MCQ quiz. Ships with NO built-in
     content: subjects appear as students upload files and the admin approves.
  2. أدوات PDF: merge, split/extract pages, compress, pages->images.
  3. المكتبة المشتركة: any student uploads -> admin approves -> everyone can
     download it AND study it (approved PDFs are auto-indexed).
  4. 🤖 ذكاء اصطناعي: general AI chat (Gemini free tier), daily per-user quota.

Brain modes: Gemini key present -> generated Egyptian-colloquial answers/quizzes;
otherwise exact file passages + heuristic MCQs. Works fully without the key.

Admin: /admin <claim_code> (config.admin_claim_code), then /stats /reload.
"""
import asyncio
import hashlib
import json
import logging
import os
import random
import re
import time
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo
import io
try:
    from gtts import gTTS
    GTTS_OK = True
except Exception:
    GTTS_OK = False

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import hf_sync
import llm
import pdf_tools
import quiz_engine
import translate as tr_mod
from ar_terms import expand_query
from exams import parse_exam_date, reminder_text
from ingest import index_pdf_into
from search_engine import SearchEngine

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
STATE_PATH = os.path.join(DATA, "state.json")
INDEX_PATH = os.path.join(DATA, "index.json")
CONFIG_PATH = os.path.join(BASE, "config.json")
LIB_DIR = os.path.join(DATA, "library")
LIB_PENDING = os.path.join(LIB_DIR, "pending")
LIB_APPROVED = os.path.join(LIB_DIR, "approved")
LIB_META = os.path.join(LIB_DIR, "library.json")
TMP_DIR = os.path.join(DATA, "tmp")
for d in (LIB_PENDING, LIB_APPROVED, TMP_DIR):
    os.makedirs(d, exist_ok=True)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs full request URLs (token!) at INFO - keep it quiet
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("lum-nursing")


# ---------- config / state ----------

def load_config():
    """config.json is optional (cloud host): secrets come from env vars."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


CFG = load_config()
for _env_k, _cfg_k in [("GEMINI_API_KEY", "gemini_api_key"),
                       ("CLAUDE_API_KEY", "claude_api_key"),
                       ("ADMIN_CLAIM_CODE", "admin_claim_code")]:
    _v = os.environ.get(_env_k)
    if _v:
        CFG[_cfg_k] = _v

# Restore state from the HF backup before STATE/LIB/ENGINE load below.
try:
    import hf_sync
    _hr = hf_sync.restore()
    if _hr != "disabled":
        log.info("hf restore: %s", _hr)
except Exception as _he:  # noqa: BLE001
    log.warning("hf restore skipped: %s", _he)

STATE_MIRRORS = [STATE_PATH,
                 "/downloads/pdf-bot-backup/state.json",
                 os.path.expanduser("~/lum-state-backup.json")]


def load_state_resilient():
    """Newest parseable copy wins; sandbox reverts can roll back any single path."""
    default = {"users": {}, "admins": [],
               "stats": {"questions": 0, "quizzes": 0, "uploads": 0, "ai": 0}}
    best, best_mtime = None, -1
    for p in STATE_MIRRORS:
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                m = os.path.getmtime(p)
                if m > best_mtime and isinstance(data, dict) and "users" in data:
                    best, best_mtime = data, m
            except (json.JSONDecodeError, OSError):
                continue
    return best if best is not None else default


STATE = load_state_resilient()
LIB = load_json(LIB_META, {"next_id": 1, "files": []})
ENGINE = SearchEngine.load(INDEX_PATH) if os.path.exists(INDEX_PATH) else SearchEngine()

LAST_UPDATE_TS = 0.0
START_TS = time.time()


def start_health_server():
    """Tiny HTTP endpoint so hosts (Render) and keep-alive pings can check liveness."""
    import http.server
    import threading
    port = int(os.environ.get("PORT", "7860"))

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            age = int(time.time() - LAST_UPDATE_TS) if LAST_UPDATE_TS else None
            body = json.dumps({"ok": True,
                               "uptime_s": int(time.time() - START_TS),
                               "last_update_age_s": age}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("health server listening on :%s", port)


async def _heartbeat(update: Update, ctx):
    """Catch-all (last group): proves the updates queue is being consumed."""
    global LAST_UPDATE_TS
    LAST_UPDATE_TS = time.time()


async def hf_backup_job(ctx):
    try:
        import asyncio
        import hf_sync
        r = await asyncio.to_thread(hf_sync.backup)
        if r != "disabled":
            log.info("hf backup: %s", r)
    except Exception as e:  # noqa: BLE001
        log.warning("hf backup job failed: %s", e)

GEMINI_KEY = llm.get_key(CFG)

AI_NOTICE = ("🔒 ملحوظة خصوصية (بتظهر مرة واحدة): البوت بيستخدم الذكاء الاصطناعي المجاني "
             "من جوجل (Gemini) عشان يجاوب ويلخص ويعمل كويزات. اللي بتكتبه أو تسجّله بيتبعت "
             "لجوجل وممكن يتراجع عندهم لتحسين الخدمة، فمتبعتش بيانات شخصية أو سرية "
             "(أسماء مرضى، أرقام تليفونات، نتايج تحاليل…). إحنا بنمسح الإيميلات وأرقام "
             "التليفونات تلقائيًا قبل أي إرسال 🙏")
AI_NOTICE_VOICE = ("🔒 قبل أول فويس: صوتك نفسه بيتبعت لجوجل (Gemini المجاني) عشان يتحوّل "
                   "لنص، وممكن يتراجع عندهم لتحسين الخدمة. متقولش في الفويس أي حاجة شخصية "
                   "أو سرية. دوس «فهمت» مرة واحدة وكمّل عادي بعدها.")


async def maybe_ai_notice(msg, u):
    """One-time privacy note before a student's first AI-bound interaction.
    Non-blocking: the answer still goes through; the flag marks it shown."""
    if u.get("ai_notice_ok"):
        return
    u["ai_notice_ok"] = True
    save_state()
    await msg.reply_text(AI_NOTICE)

DAILY_LLM_LIMIT = int(CFG.get("daily_llm_limit_per_user", 30))
AUTO_APPROVE = bool(CFG.get("library_auto_approve", False))


def save_state():
    for p in STATE_MIRRORS:
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            save_json(p, STATE)
        except OSError:
            pass


_state_sync_busy = False


def bg_state_sync():
    """Fire-and-forget commit of the small state JSON to the HF backup.

    Keeps quiz/flashcard progress safe across Render restarts (ephemeral
    disk) without waiting for the 10-minute full backup. At most one
    sync in flight; extra calls during a sync are dropped safely because
    the next event will sync again.
    """
    global _state_sync_busy
    if _state_sync_busy or not hf_sync.enabled():
        return
    _state_sync_busy = True

    async def _run():
        global _state_sync_busy
        try:
            r = await asyncio.to_thread(hf_sync.backup_state)
            log.info("bg state sync: %s", r)
        except Exception as e:  # noqa: BLE001
            log.warning("bg state sync failed: %s", e)
        finally:
            _state_sync_busy = False

    try:
        asyncio.get_running_loop().create_task(_run())
    except RuntimeError:
        _state_sync_busy = False


def save_lib():
    save_json(LIB_META, LIB)


# ---------- dynamic course list ----------

def all_courses():
    """Subjects the study section can use: config courses with files present
    (none in the public build) + approved indexed library files."""
    out = []
    for c in CFG.get("courses", []):
        out.append({"id": c["id"], "name": c["name"],
                    "emoji": c.get("emoji", "📚"), "pages": c.get("pages")})
    for f in LIB["files"]:
        if f["status"] == "approved" and f.get("indexed"):
            out.append({"id": f"lib_{f['id']}", "name": os.path.splitext(f["name"])[0],
                        "emoji": "📄", "pages": f.get("pages"),
                        "by": f.get("by", "")})
    return out


CAIRO = ZoneInfo("Africa/Cairo")


def course_by_id(cid):
    for c in all_courses():
        if c["id"] == cid:
            return c
    return None


def user_rec(uid):
    return STATE["users"].setdefault(str(uid), {})


def is_admin(uid):
    return uid in STATE.get("admins", []) or uid in CFG.get("admin_ids", [])


def llm_quota_ok(uid):
    u = user_rec(uid)
    today = time.strftime("%Y-%m-%d")
    if u.get("llm_day") != today:
        u["llm_day"], u["llm_used"] = today, 0
    return u.get("llm_used", 0) < DAILY_LLM_LIMIT


def llm_quota_bump(uid):
    u = user_rec(uid)
    u["llm_used"] = u.get("llm_used", 0) + 1


def md_escape(text):
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, "\\" + ch)
    return text


async def need_gemini(msg):
    await msg.reply_text(
        "الميزة دي محتاجة مفتاح الـ AI - لسه مش متوصل 🔑\n"
        "(مفتاح Gemini المجاني بيتوصل في دقيقتين وكل حاجة هتشتغل).")


# tool key -> (button label, needs param prompt or None, accepts images/office)
TOOLS_META = {
    "merge":    ("🔗 دمج ملفات PDF", "multi_pdf"),
    "img2pdf":  ("🖼 صور إلى PDF", "multi_img"),
    "office2pdf": ("🔄 أوفيس إلى PDF", "office"),
    "split":    ("✂️ تقسيم/استخراج صفحات", "ابعت ملف الـ PDF"),
    "delpages": ("🗑 حذف صفحات", "ابعت ملف الـ PDF"),
    "reorder":  ("🔀 ترتيب الصفحات", "ابعت ملف الـ PDF"),
    "rotate":   ("🔄 تدوير الصفحات", "ابعت ملف الـ PDF"),
    "pagenum":  ("🔢 ترقيم الصفحات", None),
    "watermark": ("💧 علامة مائية", "ابعت ملف الـ PDF"),
    "lock":     ("🔐 قفل برمز سري", "ابعت ملف الـ PDF"),
    "unlock":   ("🔓 فك القفل", "ابعت ملف الـ PDF"),
    "compress": ("🗜 ضغط حجم PDF", None),
    "toword":   ("📝 PDF إلى وورد", None),
    "toppt":    ("📊 PDF إلى بوربوينت", None),
    "totext":   ("📄 استخراج النص", None),
    "toimg":    ("🖼 PDF إلى صور", "ابعت ملف الـ PDF"),
}

PARAM_PROMPTS = {
    "split": "اكتب الصفحات اللي عايزها (مثال: 1-5 أو 3,7,10-12):",
    "delpages": "اكتب الصفحات اللي عايز تمسحها (مثال: 2,5-7):",
    "reorder": "اكتب الترتيب الجديد كاملًا (مثال: 3,1,2,4-8 - لازم يغطي كل الصفحات):",
    "rotate": "اكتب الصفحات والزاوية (مثال: 1-3 90 أو all 180 - الزوايا: 90/180/270):",
    "watermark": "اكتب نص العلامة المائية (مثال: LUM Nursing):",
    "lock": "اكتب الرمز السري اللي هيقفل الملف 🔐:",
    "unlock": "اكتب الرمز السري عشان أفك القفل 🔓:",
    "toimg": "اكتب الصفحات اللي تتحول لصور (حد أقصى 5، مثال: 1-3):",
}


def fmt_size(n):
    return f"{n/1024/1024:.1f}MB" if n >= 1024 * 1024 else f"{n/1024:.0f}KB"


# ---------- keyboards ----------

CONV_MAX_MSGS = 8          # memory cap per conversation (limited, useful memory)
CONV_MAX_KEEP = 12         # conversations kept per user (saved ones never dropped by pruning)


def get_convs(u):
    return u.setdefault("convs", {})


def conv_ctx_label(cv):
    t = cv.get("ctx", {}).get("type", "general")
    if t == "course":
        c = course_by_id(cv["ctx"].get("cid"))
        return f"داخل مادة: {c['name']}" if c else "داخل مادة (اتحذفت)"
    return "محادثة عامة"


def conv_prune(u):
    convs = get_convs(u)
    if len(convs) <= CONV_MAX_KEEP:
        return
    saved = {k: v for k, v in convs.items() if v.get("saved")}
    rest = sorted((v for k, v in convs.items() if not v.get("saved")),
                  key=lambda v: v.get("updated", 0), reverse=True)
    keep = dict(saved)
    for v in rest[:max(0, CONV_MAX_KEEP - len(saved))]:
        keep[v["id"]] = v
    u["convs"] = keep
    cur = u.get("current_conv")
    if cur and cur not in keep:
        u["current_conv"] = None
        if u.get("pending", {}).get("kind") == "conv":
            u["pending"] = None


def conv_new(u, ctx_type, cid=None):
    cv = {"id": hashlib.sha1(f"{time.time()}{random.random()}".encode()).hexdigest()[:8],
          "title": "", "saved": False, "msgs": [],
          "ctx": {"type": ctx_type, "cid": cid}, "updated": time.time()}
    get_convs(u)[cv["id"]] = cv
    u["current_conv"] = cv["id"]
    conv_prune(u)
    return cv


def conv_title(cv):
    if cv.get("title"):
        return cv["title"]
    first = next((m["text"] for m in cv.get("msgs", []) if m["role"] == "user"), "")
    return (first[:28] + "…") if len(first) > 28 else (first or "محادثة جديدة")


def convs_text_kb(u):
    convs = sorted(get_convs(u).values(), key=lambda v: v.get("updated", 0), reverse=True)
    rows = [[InlineKeyboardButton("➕ محادثة عامة جديدة", callback_data="cv:n:g")]]
    if u.get("course") and course_by_id(u["course"]):
        rows.append([InlineKeyboardButton("➕ محادثة في المادة الحالية", callback_data="cv:n:c")])
    for cv in convs[:5]:
        star = "⭐ " if cv.get("saved") else ""
        rows.append([InlineKeyboardButton(
            f"{star}📂 {conv_title(cv)[:36]} ({len(cv.get('msgs', [])) // 2})",
            callback_data=f"cv:o:{cv['id']}")])
    rows.append([InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")])
    txt = "💬 *محادثاتك مع دكتور المادة*\nافتح محادثة تكمّلها أو ابدأ واحدة جديدة."
    return txt, InlineKeyboardMarkup(rows)


def conv_open_text_kb(u, cv):
    last = ""
    for m in cv.get("msgs", [])[-2:]:
        who = "👤 إنت" if m["role"] == "user" else "👨‍🏫 دكتور المادة"
        last += f"{who}: {m['text'][:200]}\n\n"
    txt = (f"💬 *{md_escape(conv_title(cv))}*\n📌 {md_escape(conv_ctx_label(cv))}\n\n"
           f"{last}اكتب رسالتك دلوقتي… ولو خلصت دوس «كل المحادثات» أو «الرئيسية».")
    save_lbl = "📌 إلغاء الحفظ" if cv.get("saved") else "💾 حفظ المحادثة"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ إعادة تسمية", callback_data=f"cv:r:{cv['id']}"),
         InlineKeyboardButton(save_lbl, callback_data=f"cv:s:{cv['id']}")],
        [InlineKeyboardButton("🗑 حذف المحادثة", callback_data=f"cv:d:{cv['id']}")],
        [InlineKeyboardButton("⬅️ كل المحادثات", callback_data="cv:l")],
        nav_home_row()])
    return txt, kb


def home_keyboard():
    rows = []
    for c in all_courses()[:22]:
        rows.append([InlineKeyboardButton(f"{c['emoji']} {c['name'][:44]}",
                                          callback_data=f"c:{c['id']}")])
    rows.append([InlineKeyboardButton("🛠 أدوات PDF", callback_data="tools"),
                 InlineKeyboardButton("📂 المكتبة", callback_data="lib")])
    rows.append([InlineKeyboardButton("⏳ امتحاناتي", callback_data="exams"),
                 InlineKeyboardButton("🃏 فلاش كاردز", callback_data="flash")])
    rows.append([InlineKeyboardButton("⚡ ترجمة Google", callback_data="trg")])
    rows.append([InlineKeyboardButton("🌐 أوضاع الترجمة", callback_data="tr"),
                 InlineKeyboardButton("💬 محادثات AI", callback_data="ai")])
    rows.append([InlineKeyboardButton("⚙️ إعداداتي", callback_data="settings"),
                 InlineKeyboardButton("🔗 ادعُ زمايلك", callback_data="ref")])
    return InlineKeyboardMarkup(rows)


EXP_LEVELS = ["مختصر", "متوسط", "تفصيلي", "من الصفر"]


# ---------- navigation helpers ----------
# Mohamed (tg 30766123): every screen must let you go back, cancel, or bail
# home - nobody should get trapped inside a flow.

# Menu callbacks that abandon any pending input flow when they render.
NAV_RESET = {"home", "settings", "ntf:cfg", "exams", "flash", "ai", "cv:l",
             "tr", "tools", "lib", "saved:list"}


def nav_home_row():
    return [InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")]


def cancel_kbd(back):
    """One-tap exit from a pending input prompt: back to the parent screen
    (which clears the pending state) or straight home."""
    if back == "home":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ إلغاء", callback_data="home")]])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ إلغاء", callback_data=back)],
        nav_home_row()])


def is_english_course(course):
    """The English subject (tg 30770338): flashcards stay English Q&A."""
    name = (course or {}).get("name", "")
    return bool(re.search(r"english|انجليزي|إنجليزي|انجلش", name, re.I))
LANG_MODES = {"ar": "عربي (مصري)", "en": "English", "mix": "عربي + English terms"}


def get_settings(u):
    return u.setdefault("settings", {})


def settings_keyboard(u):
    s = get_settings(u)
    exp = s.get("exp", "متوسط")
    lang = s.get("lang", "ar")
    qn = s.get("qn", 5)
    ntf = s.get("ntf", True)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"📏 مستوى الشرح: {exp}", callback_data="set:exp")],
        [InlineKeyboardButton(f"🌐 اللغة: {LANG_MODES.get(lang, lang)}", callback_data="set:lang")],
        [InlineKeyboardButton(f"📝 عدد أسئلة الكويز: {qn}", callback_data="set:qn")],
        [InlineKeyboardButton("🔔 الإشعارات: " + ("شغالة ✅" if ntf else "مقفولة 🔕"),
                              callback_data="set:ntf")],
        [InlineKeyboardButton("⚙️ تخصيص الإشعارات (النوع والوقت)", callback_data="ntf:cfg")],
        [InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")]])


def cycle_settings(u, key):
    s = get_settings(u)
    if key == "exp":
        cur = s.get("exp", "متوسط")
        s["exp"] = EXP_LEVELS[(EXP_LEVELS.index(cur) + 1) % len(EXP_LEVELS)] \
            if cur in EXP_LEVELS else "متوسط"
    elif key == "lang":
        order = ["ar", "mix", "en"]
        cur = s.get("lang", "ar")
        s["lang"] = order[(order.index(cur) + 1) % len(order)] if cur in order else "ar"
    elif key == "qn":
        s["qn"] = 10 if s.get("qn", 5) == 5 else 5
    elif key == "ntf":
        s["ntf"] = not s.get("ntf", True)
    save_state()


NTF_TYPES = [("exams", "⏳ تنبيهات الامتحانات"),
             ("plan", "📅 خطة مذاكرة اليوم"),
             ("flash", "🃏 مراجعة الفلاش كاردز"),
             ("weekly", "📊 التقرير الأسبوعي")]
NTF_HOURS = [7, 9, 12, 16, 19, 21]


def ntf_on(u, kind):
    """Per-type notification gate on top of the master ntf toggle."""
    s = get_settings(u)
    if not s.get("ntf", True):
        return False
    return s.get("ntf_types", {}).get(kind, True)


def ntf_hour(u):
    try:
        return int(get_settings(u).get("ntf_hour", 9))
    except (TypeError, ValueError):
        return 9


def toggle_ntf_type(u, kind):
    t = get_settings(u).setdefault("ntf_types", {})
    t[kind] = not t.get(kind, True)
    save_state()


def cycle_ntf_hour(u):
    s = get_settings(u)
    cur = ntf_hour(u)
    s["ntf_hour"] = NTF_HOURS[(NTF_HOURS.index(cur) + 1) % len(NTF_HOURS)] \
        if cur in NTF_HOURS else 9
    save_state()


def ntf_keyboard(u):
    rows = []
    for key, name in NTF_TYPES:
        rows.append([InlineKeyboardButton(
            name + (": ✅" if ntf_on(u, key) else ": 🔕"),
            callback_data=f"ntf:t:{key}")])
    rows.append([InlineKeyboardButton(
        f"🕘 وقت التنبيه اليومي: {ntf_hour(u)}:00", callback_data="ntf:hour")])
    rows.append([InlineKeyboardButton("⬅️ الإعدادات", callback_data="settings")])
    rows.append(nav_home_row())
    return InlineKeyboardMarkup(rows)


def mode_keyboard(cid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("❓ اسأل في الملف", callback_data=f"m:ask:{cid}"),
         InlineKeyboardButton("📝 كويزني", callback_data=f"m:quiz:{cid}")],
        [InlineKeyboardButton("📑 لخص صفحات", callback_data=f"m:sum:{cid}"),
         InlineKeyboardButton("🖨 كويز للطباعة", callback_data=f"m:print:{cid}")],
        [InlineKeyboardButton("📅 خطة مذاكرة", callback_data=f"m:plan:{cid}"),
         InlineKeyboardButton("🔥 مراجعة مركزة", callback_data=f"m:cram:{cid}")],
        [InlineKeyboardButton("🧠 ملفي في المادة", callback_data=f"m:prof:{cid}")],
        [InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")],
    ])


def tools_keyboard():
    order = ["merge", "img2pdf", "office2pdf", "split", "delpages", "reorder",
             "rotate", "pagenum", "watermark", "lock", "unlock", "compress",
             "toword", "toppt", "totext", "toimg"]
    rows = []
    for i in range(0, len(order), 2):
        row = [InlineKeyboardButton(TOOLS_META[k][0], callback_data=f"t:{k}")
               for k in order[i:i + 2]]
        rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")])
    return InlineKeyboardMarkup(rows)


def qa_actions_keyboard(cid):
    """Buttons under every tutor answer (spec 5.6): simpler + clarify + test me +
    flashcards + summary + source + listen + save + next question."""
    rows = [[InlineKeyboardButton("🧒 اشرحها أبسط", callback_data="simpler")]]
    if cid:
        rows.append([InlineKeyboardButton("📝 اختبرني", callback_data=f"m:quiz:{cid}"),
                     InlineKeyboardButton("🃏 فلاش كاردز", callback_data=f"fc:c:{cid}")])
        rows.append([InlineKeyboardButton("📄 ملخص الموضوع", callback_data="tsummary"),
                     InlineKeyboardButton("🔍 وضّح نقطة", callback_data="clarify")])
        rows.append([InlineKeyboardButton("📖 افتح المصدر", callback_data="src:open"),
                     InlineKeyboardButton("🔊 اسمع الإجابة", callback_data="tts:ans")])
        rows.append([InlineKeyboardButton("📌 احفظها", callback_data="saveqa"),
                     InlineKeyboardButton("📚 اسأل سؤالًا آخر", callback_data="askanother")])
    rows.append(nav_home_row())
    return InlineKeyboardMarkup(rows)


def plan_keyboard():
    """Buttons under an active study plan (spec 11): done + defer."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ أنجزت", callback_data="plan:done"),
        InlineKeyboardButton("⏸️ تأجيل", callback_data="plan:defer")],
        nav_home_row()])


def quiz_kind_keyboard(cid):
    """Quiz type picker (spec: MCQ / true-false / fill-blank / mix)."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔀 ميكس متنوع", callback_data=f"m:quiz:{cid}:mix")],
        [InlineKeyboardButton("🔘 اختيار من متعدد", callback_data=f"m:quiz:{cid}:mcq"),
         InlineKeyboardButton("✅❌ صح وغلط", callback_data=f"m:quiz:{cid}:tf")],
        [InlineKeyboardButton("✍️ املأ الفراغ", callback_data=f"m:quiz:{cid}:fillblank")],
        [InlineKeyboardButton("⬅️ المادة", callback_data=f"c:{cid}")],
        nav_home_row(),
    ])


def tr_keyboard():
    rows = [[InlineKeyboardButton(tr_mod.MODES[k], callback_data=f"tr:{k}")]
            for k in ("g", "gai", "lit", "acad", "exp")]
    rows.append([InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")])
    return InlineKeyboardMarkup(rows)


def quiz_options_keyboard(qidx, opts):
    letters = ["A", "B", "C", "D"]
    rows = [[InlineKeyboardButton(f"{letters[i]}. {o}", callback_data=f"q:{qidx}:{i}")]
            for i, o in enumerate(opts)]
    rows.append([InlineKeyboardButton("❌ إنهاء الكويز", callback_data="q:quit")])
    return InlineKeyboardMarkup(rows)


# ---------- helpers ----------

async def send_long(msg, text, **kw):
    MAX = 4000
    for i in range(0, len(text), MAX):
        await msg.reply_text(text[i:i + MAX], **(kw if i == 0 else {}))


def format_passage_answer(hits, course):
    parts = [f"📖 لقيتلك ده في *{md_escape(course['name'])}*:"]
    for h in hits[:2]:
        excerpt = h["text"].strip()
        if len(excerpt) > 750:
            excerpt = excerpt[:750].rsplit(" ", 1)[0] + "…"
        parts.append(f"\n*(صفحة {h['page']})*\n{md_escape(excerpt)}")
    parts.append("\n_ده نص الملف حرفيًا. اسأل تاني لو عايز توضيح أكتر._")
    return "\n".join(parts)


def pick_quiz_chunks(cid, n=12):
    docs = [d for d in ENGINE.docs if d["course"] == cid]
    random.shuffle(docs)
    return docs[:n]


def clean_tmp(prefix):
    for f in os.listdir(TMP_DIR):
        if f.startswith(prefix):
            try:
                os.remove(os.path.join(TMP_DIR, f))
            except OSError:
                pass


# ---------- commands ----------

WELCOME = ("أهلاً بيك في *LUM Nursing* 🎓\n\n"
           "• *المذاكرة*: اختار ملف من القائمة واسأل فيه (الإجابة منه برقم الصفحة) أو اتكويز يتصححلك فورًا\n"
           "• *🃏 فلاش كاردز*: مراجعة متباعدة بتفتكرلك قبل ما تنسى\n"
           "• *💬 محادثات AI*: كلم دكتور المادة بحرية - كل محادثة بتتحفظ وترجعلها في أي وقت\n"
           "• *🛠 أدوات PDF*: دمج، فصل، ضغط، تحويل، ترقيم، علامة مائية\n"
           "• *📂 المكتبة*: ارفع ملف يفيد الدفعة ودوّر في ملفات زمايلك\n"
           "• *⏳ امتحاناتي*: عداد تنازلي وتنبيه قبل كل امتحان\n\n"
           "👨‍💻 تطوير: *محمد رمضان* (@M\_R\_G01)\n\n"
           "اختار من القائمة 👇")


BOT_HANDLE = CFG.get("bot_username", "lum_nursing_bot")


def ref_code_for(uid):
    """Random short code per student (no Telegram ID in the public link)."""
    u = user_rec(uid)
    if not u.get("ref_code"):
        import secrets
        while True:
            code = secrets.token_hex(3)
            if not any(x.get("ref_code") == code for x in STATE["users"].values()):
                break
        u["ref_code"] = code
    return u["ref_code"]


def ref_link(uid):
    return f"https://t.me/{BOT_HANDLE}?start=r_{ref_code_for(uid)}"


def find_referrer(code):
    for k, x in STATE["users"].items():
        if x.get("ref_code") == code:
            return int(k)
    return None


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE, bot=None):
    uid = update.effective_user.id
    is_new = str(uid) not in STATE["users"]
    u = user_rec(uid)
    u["name"] = update.effective_user.full_name
    u.pop("pending", None)
    referrer = None
    arg = (ctx.args[0] if ctx.args else "")
    if is_new and arg.startswith("r_"):
        rid = find_referrer(arg[2:])
        if rid and rid != uid:
            referrer = rid
            u["ref_by"] = rid
            ru = user_rec(rid)
            ru["ref_count"] = ru.get("ref_count", 0) + 1
    save_state()
    await update.message.reply_text(WELCOME, parse_mode="Markdown",
                                    reply_markup=home_keyboard())
    if referrer:
        try:
            await ctx.bot.send_message(
                referrer,
                f"🎉 زميل جديد دخل البوت من لينكك! إجمالي اللي انضموا بلينكك: {user_rec(referrer)['ref_count']} 💙")
        except Exception as e:
            log.info("referral notice failed: %s", type(e).__name__)


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "• /start - القائمة الرئيسية\n"
        "• /quiz - كويز في الملف المختار\n"
        "• /cancel - يلغي أي عملية واقفة (رفع/بحث/محادثة/أداة PDF)")


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = user_rec(update.effective_user.id)
    u.pop("pending", None)
    save_state()
    await update.message.reply_text("اتلغت ✅", reply_markup=home_keyboard())


async def cmd_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    code = " ".join(ctx.args).strip().lower() if ctx.args else ""
    if is_admin(uid):
        await update.message.reply_text("إنت أدمن أصلاً ✅")
        return
    if code and code == (CFG.get("admin_claim_code") or "").strip().lower():
        STATE.setdefault("admins", []).append(uid)
        save_state()
        await update.message.reply_text("تمام، إنت الأدمن ✅ جرّب /stats")
    else:
        await update.message.reply_text("الأمر ده للأدمن بس.")


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("الأمر ده للأدمن بس.")
        return
    s = STATE["stats"]
    pending = sum(1 for f in LIB["files"] if f["status"] == "pending")
    approved = sum(1 for f in LIB["files"] if f["status"] == "approved")
    await update.message.reply_text(
        f"👥 طلاب: {len(STATE['users'])}\n"
        f"🔗 دخلوا بإحالة: {sum(1 for x in STATE['users'].values() if x.get('ref_by'))} "
        f"(من {sum(1 for x in STATE['users'].values() if x.get('ref_count'))} طالب)\n"
        f"❓ أسئلة مذاكرة: {s.get('questions', 0)}\n"
        f"📝 كويزات: {s.get('quizzes', 0)}\n"
        f"🤖 أسئلة AI: {s.get('ai', 0)}\n"
        f"📂 المكتبة: {approved} معتمد / {pending} مستني مراجعة\n"
        f"🤖 AI ({llm.get_provider(CFG)}): {'شغال' if llm.available(CFG) else 'مش متوصل (وضع المقاطع)'}\n"
        f"🗂 مقاطع الفهرس: {len(ENGINE.docs)}")


async def cmd_reload(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    global ENGINE
    if not is_admin(update.effective_user.id):
        return
    if os.path.exists(INDEX_PATH):
        ENGINE = SearchEngine.load(INDEX_PATH)
    await update.message.reply_text(f"اتحدّث ✅ مقاطع الفهرس: {len(ENGINE.docs)}")


async def cmd_quiz(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = user_rec(update.effective_user.id)
    cid = u.get("course")
    if not cid or not course_by_id(cid):
        await update.message.reply_text("اختار ملف الأول 👇", reply_markup=home_keyboard())
        return
    await start_quiz(update.message, cid, update.effective_user.id)


# ---------- buttons ----------

async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = update.effective_user.id
    u = user_rec(uid)
    data = q.data or ""

    # free navigation: landing on a menu screen abandons any input flow in
    # progress, so nobody gets trapped mid-state (tg 30766123)
    if data in NAV_RESET or (data.startswith("c:") and not data.startswith("cv:")):
        if u.get("pending"):
            u["pending"] = None
            save_state()

    if data == "cx":
        # generic cancel: drop any pending input / voice gate and go home
        u["pending"] = None
        u.pop("pending_voice", None)
        save_state()
        await q.edit_message_text("اتلغت ✅", reply_markup=home_keyboard())
        return

    if data == "q:quit":
        quiz = u.pop("quiz", None)
        save_state()
        note = (f"وقفنا الكويز ✅ وصلت لـ {quiz['score']} صح من {quiz['idx']} سؤال.\n"
                "كويز جديد في أي وقت من «📝 كويزني».") if quiz else "مفيش كويز شغال 😄"
        await q.edit_message_text(note, reply_markup=home_keyboard())
        return

    if data == "fc:quit":
        fl = u.pop("flash", None)
        save_state()
        done = len(fl.get("ratings", [])) if fl else 0
        note = (f"وقفنا المراجعة ✅ راجعت {done} كارت وتقدمك اتحفظ.\n"
                "كمّل في أي وقت من «🃏 فلاش كاردز».") if fl else "مفيش مراجعة شغالة 😄"
        await q.edit_message_text(note, reply_markup=home_keyboard())
        return

    if data == "aiok:voice":
        # student accepted the one-time AI privacy notice from the voice gate
        u["ai_notice_ok"] = True
        pv = u.pop("pending_voice", None)
        save_state()
        if not pv:
            await q.edit_message_text("اتسجّل ✅ ابعت الفويس في أي وقت 🎙")
            return
        if not GEMINI_KEY:
            await q.edit_message_text("اتسجّل ✅ بس ميزة الفويس محتاجة مفتاح Gemini - مش متوصلة دلوقتي.")
            return
        if not llm_quota_ok(uid):
            await q.edit_message_text(
                f"اتسجّل ✅ بس وصلت للحد اليومي ({DAILY_LLM_LIMIT} سؤال) 🙏 بكرة يوم جديد!")
            return
        await q.edit_message_text("بسمعك… 🎧")
        try:
            vf = await ctx.bot.get_file(pv["file_id"])
            vdata = await vf.download_as_bytearray()
            vtext = llm.transcribe_audio(bytes(vdata), GEMINI_KEY)
            llm_quota_bump(uid)
        except Exception as e:
            log.warning("transcription failed: %s", e)
            await q.message.reply_text("مش سامعك كويس 😅 ابعت الفويس تاني أو اكتب سؤالك.")
            return
        u["last_voice"] = vtext[:1500]
        save_state()
        vkb = InlineKeyboardMarkup([[
            InlineKeyboardButton("📝 عرض النص كامل", callback_data="vc:text"),
            InlineKeyboardButton("🔁 إعادة التسجيل", callback_data="vc:retry")]])
        await q.message.reply_text(f"🎙 سمعتك بتقول: «{vtext[:300]}»", reply_markup=vkb)
        await answer_flow(q.message, uid, vtext)
        return

    if data == "home":
        u.pop("pending", None)
        save_state()
        await q.edit_message_text("اختار من القائمة 👇", reply_markup=home_keyboard())
        return

    if data == "ref":
        n = u.get("ref_count", 0)
        await q.edit_message_text(
            "🔗 لينك البوت بتاعك (ابعته لزمايلك الحقيقيين في الدفعة أو الجروب):\n\n"
            f"{ref_link(uid)}\n\n"
            f"👥 اللي انضموا بلينكك لحد دلوقتي: {n}\n"
            "هنبلّغك لما حد جديد يدخل منه. مفيش بيانات بتتجمع غير إن الشخص دخل من لينكك.",
            reply_markup=InlineKeyboardMarkup([nav_home_row()]),
            disable_web_page_preview=True)
        return

    if data == "settings":
        await q.edit_message_text("⚙️ إعداداتك (دوس على أي سطر يتغيّر):",
                                  reply_markup=settings_keyboard(u))
        return

    if data.startswith("set:"):
        cycle_settings(u, data.split(":", 1)[1])
        await q.edit_message_text("⚙️ اتحفظت ✅ إعداداتك:",
                                  reply_markup=settings_keyboard(u))
        return

    if data == "ntf:cfg":
        await q.edit_message_text(
            "🔔 خصّص إشعاراتك: شغّل أو قفل كل نوع، واختار وقت التنبيه اليومي.",
            reply_markup=ntf_keyboard(u))
        return

    if data.startswith("ntf:t:"):
        toggle_ntf_type(u, data.split(":", 2)[2])
        await q.edit_message_text("🔔 اتحفظت ✅ خصّص إشعاراتك:",
                                  reply_markup=ntf_keyboard(u))
        return

    if data == "ntf:hour":
        cycle_ntf_hour(u)
        await q.edit_message_text("🔔 اتحفظت ✅ خصّص إشعاراتك:",
                                  reply_markup=ntf_keyboard(u))
        return

    if data == "exams":
        await show_exams(q.message, uid, edit=q)
        return

    if data == "ex:add":
        u["pending"] = {"kind": "exam:subject"}
        save_state()
        await q.edit_message_text(
            "⏳ تسجيل امتحان جديد:\nاكتب اسم المادة (مثال: نسا وتوليد نظري):",
            reply_markup=cancel_kbd("exams"))
        return

    if data == "ex:del":
        exams = u.get("exams", [])
        rows = [[InlineKeyboardButton(f"🗑 {e['subject']} - {e['date']}",
                                      callback_data=f"ex:rm:{i}")]
                for i, e in enumerate(exams)]
        rows.append([InlineKeyboardButton("⬅️ رجوع", callback_data="exams")])
        rows.append(nav_home_row())
        await q.edit_message_text("اختار الامتحان اللي عايز تمسحه:",
                                  reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("ex:rm:"):
        i = int(data.split(":")[2])
        exams = u.get("exams", [])
        if 0 <= i < len(exams):
            gone = exams.pop(i)
            save_state()
            await q.edit_message_text(f"اتمسح ✅ {gone['subject']}")
        await show_exams(q.message, uid)
        return

    if data == "flash":
        cid = u.get("course")
        if cid and course_by_id(cid) and any(d["course"] == cid for d in ENGINE.docs):
            await q.edit_message_text("ثانية واحدة بجهز الكروت… ⏳")
            await start_flash(q.message, cid, uid)
            return
        rows = [[InlineKeyboardButton(
                    f"{c['emoji']} {c['name'][:36]}"
                    + (f" ({deck_due_count(u, c['id'])} مستحق)"
                       if deck_due_count(u, c['id']) else ""),
                    callback_data=f"fc:c:{c['id']}")]
                for c in all_courses()[:20]
                if any(d["course"] == c["id"] for d in ENGINE.docs)]
        rows.append([InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")])
        await q.edit_message_text("🃏 فلاش كاردز في أنهي ملف؟",
                                  reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("fc:c:"):
        cid = data.split(":", 2)[2]
        u["course"] = cid
        save_state()
        await q.edit_message_text("ثانية واحدة بجهز الكروت… ⏳")
        await start_flash(q.message, cid, uid)
        return

    if data == "fc:show":
        fl = u.get("flash")
        if not fl:
            return
        card = _flash_card(u, fl)
        if not card:
            return
        body = f"🃏 *{md_escape(card['front'])}*\n\n{md_escape(card['back'])}"
        if card.get("page"):
            body += f"\n📄 صفحة {card['page']}"
        await q.edit_message_text(
            body, parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ نسيت", callback_data="fc:r:0"),
                 InlineKeyboardButton("😐 صعبة", callback_data="fc:r:1")],
                [InlineKeyboardButton("✅ جيدة", callback_data="fc:r:2"),
                 InlineKeyboardButton("💪 سهلة", callback_data="fc:r:3")],
                [InlineKeyboardButton("⏹ إنهاء المراجعة", callback_data="fc:quit")]]))
        return

    if data.startswith("fc:r:") or data in ("fc:know", "fc:dont"):
        fl = u.get("flash")
        if not fl:
            return
        if data == "fc:know":
            quality = 2
        elif data == "fc:dont":
            quality = 0
        else:
            quality = int(data.rsplit(":", 1)[1])
        card = _flash_card(u, fl)
        if card is not None and "id" in card:
            sm2_update(card, quality)
        fl.setdefault("ratings", []).append(quality)
        fl["idx"] += 1
        save_state()
        bg_state_sync()
        await send_next_flash(q.message, uid)
        return

    if data in ("ai", "cv:l"):
        if not llm.available(CFG):
            await q.edit_message_text(
                "🤖 قسم الذكاء الاصطناعي لسه مش متفعل - جاري توصيل المفتاح المجاني.\n"
                "جرب المذاكرة أو أدوات PDF دلوقتي 👇",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")]]))
            return
        txt, kb = convs_text_kb(u)
        await q.edit_message_text(txt, parse_mode="Markdown", reply_markup=kb)
        return

    if data.startswith("cv:n:"):
        ctx_type = "course" if data == "cv:n:c" and u.get("course") and course_by_id(u["course"]) else "general"
        cv = conv_new(u, ctx_type, u.get("course") if ctx_type == "course" else None)
        u["pending"] = {"kind": "conv", "id": cv["id"]}
        save_state()
        txt, kb = conv_open_text_kb(u, cv)
        await q.edit_message_text(txt, parse_mode="Markdown", reply_markup=kb)
        return

    if data.startswith(("cv:o:", "cv:r:", "cv:d:", "cv:s:")):
        act, cvid = data[3], data[5:]
        cv = get_convs(u).get(cvid)
        if not cv:
            await q.edit_message_text("المحادثة دي مش موجودة 😕",
                                      reply_markup=InlineKeyboardMarkup(
                                          [[InlineKeyboardButton("⬅️ المحادثات", callback_data="cv:l")]]))
            return
        if act == "o":
            u["current_conv"] = cvid
            u["pending"] = {"kind": "conv", "id": cvid}
            save_state()
            txt, kb = conv_open_text_kb(u, cv)
            await q.edit_message_text(txt, parse_mode="Markdown", reply_markup=kb)
        elif act == "r":
            u["pending"] = {"kind": "conv_rename", "id": cvid}
            save_state()
            await q.edit_message_text("✏️ ابعت الاسم الجديد للمحادثة:",
                                      reply_markup=cancel_kbd(f"cv:o:{cvid}"))
        elif act == "s":
            cv["saved"] = not cv.get("saved")
            save_state()
            txt, kb = conv_open_text_kb(u, cv)
            await q.edit_message_text(txt, parse_mode="Markdown", reply_markup=kb)
        elif act == "d":
            get_convs(u).pop(cvid, None)
            if u.get("current_conv") == cvid:
                u["current_conv"] = None
            if u.get("pending", {}).get("id") == cvid:
                u["pending"] = None
            save_state()
            txt, kb = convs_text_kb(u)
            await q.edit_message_text("🗑 اتحذفت المحادثة.\n\n" + txt, parse_mode="Markdown",
                                      reply_markup=kb)
        return

    if data.startswith("c:"):
        cid = data[2:]
        course = course_by_id(cid)
        if not course:
            await q.edit_message_text("الملف ده مش متاح دلوقتي.",
                                      reply_markup=InlineKeyboardMarkup(
                                          [[InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")]]))
            return
        u["course"] = cid
        save_state()
        line = f"{course['emoji']} *{md_escape(course['name'])}*\n"
        if course.get("pages"):
            line += f"📄 {course['pages']} صفحة مفهرسة\n"
        await q.edit_message_text(line + "\nعايز تعمل إيه؟",
                                  parse_mode="Markdown", reply_markup=mode_keyboard(cid))
        return

    if data.startswith("m:ask:"):
        cid = data.split(":", 2)[2]
        u["course"], u["pending"] = cid, {"kind": "ask"}
        save_state()
        await q.edit_message_text(
            "اسأل براحتك 👇 (عربي أو إنجليزي) وهجيبلك الإجابة من الملف برقم الصفحة.",
            reply_markup=cancel_kbd(f"c:{cid}"))
        return

    if data.startswith("m:quiz:"):
        parts = data.split(":")
        cid = parts[2]
        u["course"] = cid
        save_state()
        if len(parts) >= 4:
            await q.edit_message_text("ثانية واحدة بجهز الكويز… ⏳")
            await start_quiz(q.message, cid, uid, kind=parts[3])
        else:
            await q.edit_message_text("أنهي نوع كويز تحبه؟ 📝",
                                      reply_markup=quiz_kind_keyboard(cid))
        return

    if data == "tr":
        await q.edit_message_text("🌐 *الترجمة* - اختار الوضع:", parse_mode="Markdown",
                                  reply_markup=tr_keyboard())
        return

    if data == "trg":
        # instant Google translate, its own standalone button (tg 30781215)
        u["pending"] = {"kind": "tr:g"}
        save_state()
        await q.edit_message_text(
            "⚡ *ترجمة Google*\n\nابعت نص أو صورة أو ملف (PDF/Word) والترجمة هتظهر فورًا 👇",
            parse_mode="Markdown", reply_markup=cancel_kbd("home"))
        return

    if data.startswith("tr:"):
        mode = data.split(":")[1]
        if mode in tr_mod.AI_MODES and not llm.available(CFG):
            await need_gemini(q.message)
            return
        u["pending"] = {"kind": f"tr:{mode}"}
        save_state()
        await q.edit_message_text(
            f"🌐 {tr_mod.MODES[mode]}\n\nابعت نص أو صورة أو ملف (PDF/Word) وأنا أترجمه 👇",
            reply_markup=cancel_kbd("tr"))
        return

    if data == "plan:done":
        p = u.get("plan")
        if not p:
            await q.answer("مفيش خطة شغالة دلوقتي", show_alert=True)
            return
        p["day"] = p.get("day", 1) + 1
        if p["day"] > p["days"]:
            u.pop("plan", None)
            save_state()
            bg_state_sync()
            await q.message.reply_text(
                "🏆 خلصت خطة المذاكرة كلها! راجع غلطاتك وادخل الامتحان وانت مطمن يا دكتور.")
            return
        save_state()
        bg_state_sync()
        cname = (course_by_id(p["course"]) or {}).get("name", "")
        await q.message.reply_text(
            f"✅ برافو! اتقفل يوم {p['day']-1} من {p['days']} ({cname}).\n"
            f"النهاردة يوم {p['day']} - بالتوفيق 💪",
            reply_markup=plan_keyboard())
        return

    if data == "plan:defer":
        p = u.get("plan")
        if not p:
            await q.answer("مفيش خطة شغالة دلوقتي", show_alert=True)
            return
        p["days"] += 1  # extend without punishing (spec 11)
        save_state()
        course = course_by_id(p["course"])
        remaining = p["days"] - p.get("day", 1) + 1
        if course and llm.available(CFG) and llm_quota_ok(uid):
            await q.message.reply_text("تمام، ضفت يوم وبعيد توزيع الباقي… ⏳")
            try:
                chunks = pick_quiz_chunks(p["course"], n=10)
                overview = "\n".join(d["text"][:400] for d in chunks[:10])
                plan = llm.study_plan(
                    course["name"], remaining, p.get("subject"),
                    overview + "\n\nملحوظة مهمة: الطالب اتأخر يوم. أعد توزيع المهام الباقية "
                               "بهدوء ومن غير ضغط ولا عقاب، وخلي الخطة واقعية.", CFG)
                llm_quota_bump(uid)
                save_state()
                bg_state_sync()
                await send_long(q.message, "🔄 الخطة بعد إعادة التوزيع:\n\n" + plan,
                                reply_markup=plan_keyboard())
            except Exception as e:
                log.warning("plan reshuffle failed: %s", e)
                await q.message.reply_text(
                    f"اتأجل يوم وتمام ✅ الخطة اتمدت لـ {p['days']} يوم، كمل من يوم {p.get('day',1)} براحتك.",
                    reply_markup=plan_keyboard())
        else:
            bg_state_sync()
            await q.message.reply_text(
                f"اتأجل يوم وتمام ✅ الخطة اتمدت لـ {p['days']} يوم، كمل من يوم {p.get('day',1)} براحتك.",
                reply_markup=plan_keyboard())
        return

    if data == "saveqa":
        qa = u.get("last_qa")
        if not qa:
            await q.answer("مفيش إجابة تتحفظ دلوقتي", show_alert=True)
            return
        saved = u.setdefault("saved", [])
        saved.append({"q": qa["q"][:300], "a": qa["a"][:1500],
                      "course": u.get("course", ""), "ts": int(time.time())})
        del saved[:-30]
        save_state()
        bg_state_sync()
        await q.answer("اتحفظت في ملفك 📌 هتلاقيها في «ملفي في المادة»")
        return

    if data == "saved:list":
        saved = u.get("saved") or []
        cid_now = u.get("course")
        items = [s for s in saved if not cid_now or s.get("course") == cid_now] or saved
        if not items:
            await q.edit_message_text(
                "📌 لسه مفيش محفوظات. دوس «احفظها» تحت أي إجابة تعجبك.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")]]))
            return
        await q.edit_message_text(f"📌 آخر {min(len(items), 8)} محفوظات:")
        for s in items[-8:]:
            await send_long(q.message,
                            f"❓ {md_escape(s['q'][:200])}\n\n{md_escape(s['a'][:1200])}",
                            parse_mode="Markdown")
        return

    if data == "vc:text":
        vt = u.get("last_voice")
        if not vt:
            await q.answer("مفيش نص فويس محفوظ", show_alert=True)
            return
        await q.message.reply_text(f"📝 نص الفويس كامل:\n\n«{vt}»")
        return

    if data == "vc:retry":
        await q.answer()
        await q.message.reply_text("اتفضل، سجّل الفويس الجديد وابعته 🎤")
        return

    if data == "src:open":
        qa = u.get("last_qa") or {}
        src = qa.get("src") or []
        if not src:
            await q.answer("المصدر مش متاح للإجابة دي", show_alert=True)
            return
        course_name = (course_by_id(u.get("course")) or {}).get("name", "الملف")
        parts = [f"📖 المصدر - {course_name}:"]
        for s in src:
            exc = s["excerpt"].strip()
            parts.append(f"\n— صفحة {s['page']}:\n{exc}")
        parts.append("\n_ده النص اللي اتبنت عليه الإجابة من الملف._")
        await q.message.reply_text("\n".join(parts))
        return

    if data == "tts:ans":
        qa = u.get("last_qa") or {}
        if not qa.get("a"):
            await q.answer("مفيش إجابة تتقري دلوقتي", show_alert=True)
            return
        if not GTTS_OK:
            await q.message.reply_text("ميزة الصوت مش متاحة على السيرفر دلوقتي 😕")
            return
        await q.answer("بجهز الصوت… 🔊")
        try:
            plain = llm.scrub_pii(re.sub(r"[*_`#>]", "", qa["a"]))[:1500]
            buf = io.BytesIO()
            await asyncio.to_thread(lambda: gTTS(text=plain, lang="ar").write_to_fp(buf))
            buf.seek(0)
            await q.message.reply_voice(voice=buf, caption="🔊 الإجابة صوتيًا")
        except Exception as e:
            log.warning("tts failed: %s", e)
            await q.message.reply_text("حصلت مشكلة في الصوت 😕 جرّب تاني.")
        return

    if data == "tsummary":
        qa = u.get("last_qa") or {}
        if not llm.available(CFG):
            await need_gemini(q.message)
            return
        if not qa.get("src"):
            await q.answer("مفيش موضوع يتلخص دلوقتي", show_alert=True)
            return
        if not llm_quota_ok(uid):
            await q.answer("وصلت للحد اليومي 🙏", show_alert=True)
            return
        await q.edit_message_text("بعملك ملخص للموضوع… 📄")
        try:
            joined = "\n\n".join(s["excerpt"] for s in qa["src"])
            course_name = (course_by_id(u.get("course")) or {}).get("name", "")
            ans = llm.summarize_pages(joined, course_name, CFG)
            llm_quota_bump(uid)
            save_state()
            await q.message.reply_text("📄 ملخص الموضوع:\n\n" + ans)
        except Exception as e:
            log.warning("tsummary failed: %s", e)
            await q.message.reply_text("حصلت مشكلة 😕 جرّب تاني.")
        return

    if data == "clarify":
        if not (u.get("last_qa") or {}).get("a"):
            await q.answer("اسأل الأول وبعدين دوس وضّح نقطة", show_alert=True)
            return
        u["pending"] = {"kind": "clarify"}
        save_state()
        await q.message.reply_text("أنهي نقطة بالظبط مش واضحة؟ اكتبها وأنا أوضحهالك 🔍",
                                   reply_markup=cancel_kbd("cx"))
        return

    if data == "askanother":
        await q.answer()
        await q.message.reply_text("اتفضل، اسأل اللي بعده على طول 👇")
        return

    if data == "simpler":
        qa = u.get("last_qa")
        if not qa or not llm.available(CFG):
            if not llm.available(CFG):
                await need_gemini(q.message)
            return
        if not llm_quota_ok(uid):
            await q.answer("وصلت للحد اليومي 🙏", show_alert=True)
            return
        await q.edit_message_text("ببسّطها… 🧒")
        try:
            ans = llm.explain_simpler(qa["q"], qa["a"], CFG)
            llm_quota_bump(uid)
            save_state()
            await q.message.reply_text("🧒 *أبسط من كده مفيش:*\n\n" + ans,
                                       parse_mode=None)
        except Exception as e:
            log.warning("simpler failed: %s", e)
            await q.message.reply_text("حصلت مشكلة 😕 جرّب تاني.")
        return

    if data.startswith("m:sum:"):
        cid = data.split(":", 2)[2]
        if not llm.available(CFG):
            await need_gemini(q.message)
            return
        course = course_by_id(cid)
        pages = sorted({d["page"] for d in ENGINE.docs if d["course"] == cid})
        if not pages:
            return
        u["pending"] = {"kind": f"sum:{cid}"}
        save_state()
        await q.edit_message_text(
            f"📑 الملف من صفحة {pages[0]} لـ {pages[-1]}.\nاكتب الصفحات اللي عايز تلخصها (مثال: 10-15 أو 3,7):",
            reply_markup=cancel_kbd(f"c:{cid}"))
        return

    if data.startswith("m:printkey:"):
        cid = data.split(":", 2)[2]
        u["print_key"] = not u.get("print_key", True)
        save_state()
        txt, kb = print_settings_text_kb(u, cid)
        await q.edit_message_text(txt, parse_mode="Markdown", reply_markup=kb)
        return

    if data.startswith("m:print2:"):
        _, _, cid, n_s = data.split(":")
        await q.edit_message_text("⏳ جاري بناء الامتحان...")
        await make_printable_quiz(q.message, cid, uid, n=int(n_s),
                                  with_key=u.get("print_key", True))
        return

    if data.startswith("m:print:"):
        cid = data.split(":", 2)[2]
        txt, kb = print_settings_text_kb(u, cid)
        await q.edit_message_text(txt, parse_mode="Markdown", reply_markup=kb)
        return

    if data.startswith("m:prof:"):
        cid = data.split(":", 2)[2]
        course = course_by_id(cid)
        p = (u.get("profile") or {}).get(cid)
        if not p or (not p.get("asked") and not p.get("q_total")):
            await q.edit_message_text(
                f"🧠 لسه مفيش ملف ليك في *{md_escape(course['name'])}*.\n"
                "اسأل وادخل كويزات وأنا هبني مستواك وأظبط الشرح عليك 💪",
                parse_mode="Markdown")
            return
        pct = round(100 * p["q_right"] / p["q_total"]) if p["q_total"] else 0
        level = ("ممتاز 🏆" if pct >= 85 else "كويس 👏" if pct >= 70 else
                 "متوسط 📈" if pct >= 50 else "محتاج تركيز 💪")
        txt = (f"🧠 *ملفك في {md_escape(course['name'])}*\n\n"
               f"📊 المستوى: {level}\n"
               f"❓ أسئلة سألتها: {p['asked']}\n"
               f"📝 كويزات: {p['quizzes']} ({p['q_right']}/{p['q_total']} صح"
               + (f" = {pct}%" if p["q_total"] else "") + ")\n")
        if p["mistakes"]:
            txt += "\n⚠️ *نقط ضعفك (راجعها):*\n" + "\n".join(
                f"• {md_escape(m)}" for m in p["mistakes"][-5:])
            txt += "\n\nالكويزات الجاية هتركّز عليهم تلقائي 😉"
        errs = [e for e in u.get("errors", []) if e["course"] == cid]
        repeated = [e for e in errs if e.get("times", 1) > 1]
        if errs:
            txt += f"\n\n🔁 سجل الأخطاء: {len(errs)} غلطة"
            if repeated:
                txt += f" ({len(repeated)} متكررة محتاجة علاج)"
        n_saved = len([s for s in (u.get("saved") or [])
                       if not cid or s.get("course") == cid])
        if n_saved:
            txt += f"\n📌 عندك {n_saved} محفوظات"
        kb_rows = []
        if errs:
            kb_rows.append([InlineKeyboardButton("📝 كويز علاجي لأخطائك",
                                                 callback_data=f"m:remed:{cid}")])
        kb_rows.append([InlineKeyboardButton("📌 اعرض المحفوظات", callback_data="saved:list")])
        kb_rows.append([InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")])
        await q.edit_message_text(
            txt, parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(kb_rows))
        return

    if data.startswith("m:remed:"):
        cid = data.split(":", 2)[2]
        await start_remedial_quiz(q.message, cid, uid)
        return

    if data.startswith("m:cram:"):
        cid = data.split(":", 2)[2]
        if not llm.available(CFG):
            await need_gemini(q.message)
            return
        if not llm_quota_ok(uid):
            await q.answer("وصلت للحد اليومي 🙏", show_alert=True)
            return
        course = course_by_id(cid)
        exams = sorted((e for e in u.get("exams", [])
                        if e["date"] >= date.today().isoformat()), key=lambda x: x["date"])
        ex = next((e for e in exams
                   if e["subject"].lower() in course["name"].lower()
                   or course["name"].lower() in e["subject"].lower()), None)
        if ex:
            days_left = (date.fromisoformat(ex["date"]) - date.today()).days
            exam_label = f"{ex['subject']} ({ex['date']})"
        else:
            days_left = 1
            exam_label = course["name"]
        chunks = pick_quiz_chunks(cid, n=16)
        if not chunks:
            await q.answer("الملف ده مش مفهرس 😕", show_alert=True)
            return
        await q.edit_message_text("🔥 بجهزلك مراجعة مركزة... دقيقة")
        try:
            text = llm.cram_session(course["name"], chunks, exam_label, days_left, CFG,
                                    student_ctx=student_ctx(u, cid, course["name"]))
            llm_quota_bump(uid)
            await send_long(q.message, "🔥 *مراجعة مركزة - " + md_escape(course["name"]) + "*\n\n" + text,
                            parse_mode=None)
        except Exception as e:
            log.warning("cram failed: %s", e)
            await q.message.reply_text("حصلت مشكلة وأنا بجهز المراجعة 😕 جرّب تاني.")
        return

    if data.startswith("m:plan:"):
        cid = data.split(":", 2)[2]
        if not llm.available(CFG):
            await need_gemini(q.message)
            return
        exams = sorted((e for e in u.get("exams", [])
                        if e["date"] >= date.today().isoformat()), key=lambda x: x["date"])
        if exams:
            days = (datetime.strptime(exams[0]["date"], "%Y-%m-%d").date() - date.today()).days
            await q.edit_message_text("برسم الخطة… ⏳")
            await make_study_plan(q.message, cid, uid, max(days, 1), exams[0]["subject"])
        else:
            u["pending"] = {"kind": f"plan:{cid}"}
            save_state()
            await q.edit_message_text(
                "📅 مفيش امتحان مسجل للمادة دي. عايز خطة لكام يوم؟ (اكتب رقم، مثال: 14)",
                reply_markup=cancel_kbd(f"c:{cid}"))
        return

    if data == "tools":
        await q.edit_message_text("🛠 *أدوات PDF* - اختار الأداة:", parse_mode="Markdown",
                                  reply_markup=tools_keyboard())
        return

    if data.startswith("t:") and data != "t:done":
        tool = data[2:]
        if tool not in TOOLS_META:
            return
        label, flavor = TOOLS_META[tool]
        if tool == "office2pdf" and not pdf_tools.office_to_pdf_available():
            await q.edit_message_text(
                "أداة أوفيس←PDF محتاجة LibreOffice على السيرفر - لسه مش متظبطة 😕 جرّب باقي الأدوات.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ الأدوات", callback_data="tools")]]))
            return
        u["pending"] = {"kind": f"tool:{tool}", "files": []}
        save_state()
        if flavor == "multi_pdf":
            text = "ابعتلي ملفات الـ PDF (واحد واحد)، ولما تخلص دوس «تم ✅ ادمج»"
        elif flavor == "multi_img":
            text = "ابعتلي الصور (واحدة واحدة أو مع بعض)، ولما تخلص دوس «تم ✅ حوّل»"
        elif flavor == "office":
            text = "ابعت ملف الأوفيس (Word/PowerPoint/Excel) وهحوله PDF"
        elif flavor is None:
            text = "ابعت ملف الـ PDF"
        else:
            text = flavor
        kb = [[InlineKeyboardButton("تم ✅ " + ("ادمج" if tool == "merge" else "حوّل"), callback_data="t:done")]] \
            if flavor in ("multi_pdf", "multi_img") else []
        kb.append([InlineKeyboardButton("❌ إلغاء", callback_data="tools")])
        kb.append(nav_home_row())
        await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(kb))
        return

    if data == "t:done":
        pend = u.get("pending") or {}
        if pend.get("kind") == "tool:merge" and len(pend.get("files", [])) >= 2:
            await run_merge(q.message, uid, pend["files"])
        elif pend.get("kind") == "tool:img2pdf" and pend.get("files"):
            await run_img2pdf(q.message, uid, pend["files"])
        else:
            await q.answer("ابعت الملفات الأول", show_alert=True)
        return

    if data == "lib":
        await show_library(q.message, uid, edit=q)
        return

    if data == "lib:up":
        u["pending"] = {"kind": "lib:upload"}
        save_state()
        await q.edit_message_text(
            "ابعت الملف (يفضل PDF) وهيتضاف للمكتبة" +
            ("" if AUTO_APPROVE else " بعد مراجعة الإدمن 👌") +
            "\n\nلو PDF هيتفهرس كمان وتقدروا تذاكروا منه وتتكويزوا فيه.",
            reply_markup=cancel_kbd("lib"))
        return

    if data.startswith("lib:get:"):
        fid = int(data.split(":")[2])
        entry = next((f for f in LIB["files"] if f["id"] == fid and f["status"] == "approved"), None)
        if entry and os.path.exists(entry["path"]):
            with open(entry["path"], "rb") as fh:
                await q.message.reply_document(fh, filename=entry["name"])
            entry["downloads"] = entry.get("downloads", 0) + 1
            save_lib()
            await q.message.reply_text(
                "الملف عجبك؟ قيّمه عشان باقي الدفعة تعرف الكويس من الوحش 👇",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("👍 كويس", callback_data=f"lib:rate:{fid}:up"),
                    InlineKeyboardButton("👎 مش كويس", callback_data=f"lib:rate:{fid}:down"),
                    InlineKeyboardButton("🚩 إبلاغ", callback_data=f"lib:rep:{fid}")]]))
        else:
            await q.answer("الملف مش متاح دلوقتي", show_alert=True)
        return

    if data.startswith("lib:rate:"):
        _, _, fid_s, vote = data.split(":")
        fid = int(fid_s)
        entry = next((f for f in LIB["files"] if f["id"] == fid and f["status"] == "approved"), None)
        if not entry:
            await q.answer("الملف مش متاح", show_alert=True)
            return
        voters = entry.setdefault("voters", {})
        prev = voters.get(str(uid))
        if prev == vote:
            await q.answer("انت مقيّمه قبل كده 👌")
            return
        if prev:
            entry[prev] = max(0, entry.get(prev, 1) - 1)
        voters[str(uid)] = vote
        entry[vote] = entry.get(vote, 0) + 1
        save_lib()
        await q.answer(f"سجلنا تقييمك {'👍' if vote == 'up' else '👎'} شكرًا!")
        return

    if data.startswith("lib:rep:"):
        fid = int(data.split(":")[3] if data.count(":") == 3 else data.split(":")[2])
        entry = next((f for f in LIB["files"] if f["id"] == fid and f["status"] == "approved"), None)
        if not entry:
            await q.answer("الملف مش متاح", show_alert=True)
            return
        reporters = entry.setdefault("reporters", [])
        if uid in reporters:
            await q.answer("بلاغك وصل قبل كده ✅")
            return
        reporters.append(uid)
        entry["reports"] = entry.get("reports", 0) + 1
        save_lib()
        await q.answer("وصل بلاغك للأدمن ✅ هيتمراجع.")
        for aid in set(STATE.get("admins", []) + CFG.get("admin_ids", [])):
            try:
                await ctx.bot.send_message(
                    aid,
                    f"🚩 بلاغ جديد على ملف المكتبة:\n{entry['name']}\n"
                    f"عدد البلاغات: {entry['reports']} | 👍{entry.get('up', 0)} 👎{entry.get('down', 0)}\n"
                    "راجعه من /admin أو من المكتبة.")
            except Exception as e:
                log.warning("report notify to %s failed: %s", aid, e)
        return

    if data == "lib:search":
        u["pending"] = {"kind": "libsearch"}
        save_state()
        await q.edit_message_text(
            "🔍 ابعت كلمة البحث: اسم ملف، اسم مادة، أو أي كلمة جوه الملفات نفسها.",
            reply_markup=cancel_kbd("lib"))
        return

    if data.startswith("lib:srt:"):
        query = u.get("lib_q")
        if not query:
            await q.answer("ابدأ بحث جديد الأول", show_alert=True)
            return
        txt, kb, _ = lib_search_text_kb(query, data.split(":")[2])
        await q.edit_message_text(txt, parse_mode="Markdown", reply_markup=kb)
        return

    if data == "lib:mod" or data.startswith("lib:mod:"):
        if not is_admin(uid):
            await q.answer("للأدمن بس", show_alert=True)
            return
        if data == "lib:mod":
            await show_lib_mod(q.message, uid, edit=q)
            return
        _, _, act, fid_s = data.split(":")
        entry = next((f for f in LIB["files"] if f["id"] == int(fid_s)), None)
        if not entry:
            await q.answer("الملف مش موجود", show_alert=True)
            return
        if act == "off":
            lib_unindex(entry)
            entry["status"] = "removed"
            save_lib()
            await q.answer("⏸ اتوقف نشره")
            try:
                await ctx.bot.send_message(
                    entry["by_id"],
                    f"📂 ملفك «{entry['name']}» اتوقف نشره من المكتبة بعد مراجعة الإدمن.")
            except Exception:
                pass
        elif act == "del":
            lib_unindex(entry)
            try:
                os.remove(entry["path"])
            except OSError:
                pass
            LIB["files"] = [f for f in LIB["files"] if f["id"] != entry["id"]]
            save_lib()
            await q.answer("🗑 اتحذف نهائي")
        elif act == "clr":
            entry["reports"] = 0
            entry["reporters"] = []
            save_lib()
            await q.answer("✅ البلاغات اتمسحت والملف فضل معتمد")
        await show_lib_mod(q.message, uid, edit=q)
        return

    if data.startswith("lib:chg:"):
        if not is_admin(uid):
            await q.answer("للأدمن بس", show_alert=True)
            return
        fid = int(data.split(":")[2])
        entry = next((f for f in LIB["files"] if f["id"] == fid), None)
        if not entry or entry["status"] != "pending":
            await q.answer("اتحسم قبل كده", show_alert=True)
            return
        entry["changes_requested"] = True
        save_lib()
        await q.edit_message_text((q.message.text or "") + "\n\n— 📝 اتطلب تعديل")
        try:
            await ctx.bot.send_message(
                entry["by_id"],
                f"📝 الإدمن طلب تعديل على ملفك «{entry['name']}» قبل الاعتماد.\n"
                "راجع الملف (الاسم، جودة الصفحات، المحتوى) وارفع نسخة معدلة من المكتبة 👌")
        except Exception:
            pass
        return

    if data.startswith("lib:ok:") or data.startswith("lib:no:"):
        if not is_admin(uid):
            await q.answer("للأدمن بس", show_alert=True)
            return
        fid = int(data.split(":")[2])
        entry = next((f for f in LIB["files"] if f["id"] == fid), None)
        if not entry or entry["status"] != "pending":
            await q.answer("اتحسم قبل كده", show_alert=True)
            return
        if data.startswith("lib:ok:"):
            await approve_file(q, entry)
        else:
            try:
                os.remove(entry["path"])
            except OSError:
                pass
            entry["status"] = "rejected"
            save_lib()
            await q.edit_message_text((q.message.text or "") + "\n\n— ❌ اترفض")
            try:
                await ctx.bot.send_message(entry["by_id"],
                                           f"📂 ملفك «{entry['name']}» ماتقبلش للمكتبة، متزعلش 🙏")
            except Exception:
                pass
        return

    if data.startswith("q:"):
        _, qidx, opt = data.split(":")
        await handle_quiz_answer(q, uid, int(qidx), int(opt))
        return


# ---------- library ----------

def lib_search(query, sort="rel"):
    """Search the shared library (spec 19): by file/uploader name and inside
    indexed file contents. sort: rel | new | dl | rate."""
    files = [f for f in LIB["files"] if f["status"] == "approved"]
    ql = query.lower().strip()
    name_hits = [f for f in files if ql in f["name"].lower() or ql in f.get("by", "").lower()]
    content = {}
    try:
        for h in ENGINE.search(query, top_k=10):
            c = h.get("course", "")
            if c.startswith("lib_"):
                try:
                    fid = int(c[4:])
                except ValueError:
                    continue
                content[fid] = content.get(fid, 0) + 1
    except Exception as e:
        log.warning("lib content search failed: %s", e)
    content_hits = sorted((f for f in files if f["id"] in content and f not in name_hits),
                          key=lambda f: -content[f["id"]])
    if sort == "new":
        return sorted(name_hits + content_hits, key=lambda f: f.get("date", ""), reverse=True)
    if sort == "dl":
        return sorted(name_hits + content_hits, key=lambda f: f.get("downloads", 0), reverse=True)
    if sort == "rate":
        return sorted(name_hits + content_hits,
                      key=lambda f: f.get("up", 0) - f.get("down", 0), reverse=True)
    return name_hits + content_hits


def lib_search_text_kb(query, sort="rel"):
    res = lib_search(query, sort)[:10]
    sort_lbl = {"rel": "الأكثر صلة", "new": "الأحدث", "dl": "الأكثر تحميلًا",
                "rate": "الأعلى تقييمًا"}[sort]
    lines = [f"🔍 نتايج البحث عن «{md_escape(query)}» (مرتبة: {sort_lbl}):"]
    rows = []
    if not res:
        lines.append("\nمفيش نتايج 😕 جرّب كلمة تانية أو ارفع الملف بنفسك 👇")
    for f in res:
        extra = []
        if f.get("downloads"):
            extra.append(f"⬇️{f['downloads']}")
        if f.get("up") or f.get("down"):
            extra.append(f"👍{f.get('up', 0)}👎{f.get('down', 0)}")
        lines.append(f"• {md_escape(f['name'])}" + (f" ({' '.join(extra)})" if extra else ""))
        rows.append([InlineKeyboardButton(f"⬇️ {f['name'][:40]}", callback_data=f"lib:get:{f['id']}")])
    rows.append([InlineKeyboardButton("الأكثر صلة", callback_data="lib:srt:rel"),
                 InlineKeyboardButton("الأحدث", callback_data="lib:srt:new")])
    rows.append([InlineKeyboardButton("الأكثر تحميلًا", callback_data="lib:srt:dl"),
                 InlineKeyboardButton("الأعلى تقييمًا", callback_data="lib:srt:rate")])
    rows.append([InlineKeyboardButton("🔍 بحث جديد", callback_data="lib:search"),
                 InlineKeyboardButton("⬅️ المكتبة", callback_data="lib")])
    rows.append(nav_home_row())
    return "\n".join(lines), InlineKeyboardMarkup(rows), len(res)


def lib_unindex(entry):
    """Remove an approved file's chunks from the study index."""
    global ENGINE
    cid = f"lib_{entry['id']}"
    if any(d.get("course") == cid for d in ENGINE.docs):
        ENGINE.docs = [d for d in ENGINE.docs if d.get("course") != cid]
        try:
            ENGINE.save(INDEX_PATH)
        except Exception as e:
            log.warning("unindex save failed: %s", e)
    entry["indexed"] = False


async def show_lib_mod(msg, uid, edit=None):
    """Admin moderation panel: pending count, flagged and approved files with actions."""
    pend = [f for f in LIB["files"] if f["status"] == "pending"]
    approved = [f for f in LIB["files"] if f["status"] == "approved"]
    flagged = [f for f in approved if f.get("reports")]
    lines = [f"🛠 *إدارة المكتبة*\n{len(pend)} معلق / {len(approved)} معتمد / {len(flagged)} مبلغ عنه\n"]
    rows = []
    if flagged:
        lines.append("*مبلغ عنها:*")
        for f in flagged[:8]:
            lines.append(f"🚩{f['reports']} {md_escape(f['name'])} (👍{f.get('up', 0)}👎{f.get('down', 0)})")
            rows.append([
                InlineKeyboardButton("⏸ إيقاف نشر", callback_data=f"lib:mod:off:{f['id']}"),
                InlineKeyboardButton("🗑 حذف", callback_data=f"lib:mod:del:{f['id']}"),
                InlineKeyboardButton("✅ تجاهل البلاغات", callback_data=f"lib:mod:clr:{f['id']}")])
    if approved:
        lines.append("\n*آخر المعتمدة:*")
        for f in approved[-5:]:
            if f in flagged:
                continue
            lines.append(f"• {md_escape(f['name'])}")
            rows.append([
                InlineKeyboardButton(f"⏸ إيقاف نشر {f['name'][:18]}", callback_data=f"lib:mod:off:{f['id']}"),
                InlineKeyboardButton("🗑", callback_data=f"lib:mod:del:{f['id']}")])
    if pend:
        lines.append("\nالمعلق بيظهر في رسايل المراجعة اللي وصلتك (موافق/ارفض/طلب تعديل).")
    rows.append([InlineKeyboardButton("⬅️ المكتبة", callback_data="lib")])
    rows.append(nav_home_row())
    kb = InlineKeyboardMarkup(rows)
    text = "\n".join(lines)
    if edit:
        await edit.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
    else:
        await msg.reply_text(text, parse_mode="Markdown", reply_markup=kb)


async def approve_file(q, entry):
    global ENGINE
    new_path = os.path.join(LIB_APPROVED, os.path.basename(entry["path"]))
    os.replace(entry["path"], new_path)
    entry["path"], entry["status"] = new_path, "approved"
    # index PDFs so students can study/quiz from them
    if entry["name"].lower().endswith(".pdf"):
        try:
            cid = f"lib_{entry['id']}"
            info = index_pdf_into(ENGINE, new_path, cid, entry["name"])
            entry["indexed"] = True
            entry["pages"] = info["pages"]
            ENGINE.save(INDEX_PATH)
        except Exception as e:
            log.warning("indexing approved file failed: %s", e)
            entry["indexed"] = False
    save_lib()
    extra = " واتفهرس للمذاكرة والكويز 📚" if entry.get("indexed") else ""
    await q.edit_message_text((q.message.text or "") + f"\n\n— ✅ اتقبل{extra}")
    try:
        await q.message.reply_document(open(new_path, "rb"), filename=entry["name"])
    except Exception:
        pass


async def show_library(msg, uid, edit=None):
    approved = [f for f in LIB["files"] if f["status"] == "approved"]
    rows = []
    text_lines = ["📂 *المكتبة المشتركة*"]
    if not approved:
        text_lines.append("\nفاضية لسه - كون أول واحد يضيف ملف يفيد الدفعة 👇")
    else:
        text_lines.append("")
        for f in approved[-25:]:
            mark = " 📚" if f.get("indexed") else ""
            votes = ""
            if f.get("up") or f.get("down"):
                votes = f" 👍{f.get('up', 0)}👎{f.get('down', 0)}"
            if f.get("reports"):
                votes += f" 🚩{f['reports']}"
            text_lines.append(f"• {md_escape(f['name'])}{mark} ({fmt_size(f['size'])}){votes} - {md_escape(f['by'])}")
            rows.append([InlineKeyboardButton(f"⬇️ {f['name'][:40]}", callback_data=f"lib:get:{f['id']}")])
    rows.append([InlineKeyboardButton("⬆️ ارفع ملف", callback_data="lib:up"),
                 InlineKeyboardButton("🔍 بحث", callback_data="lib:search")])
    if is_admin(uid):
        pend = sum(1 for f in LIB["files"] if f["status"] == "pending")
        flagged = sum(1 for f in approved if f.get("reports"))
        rows.append([InlineKeyboardButton(
            f"🛠 إدارة المكتبة ({pend} معلق / {flagged} مبلغ عنه)", callback_data="lib:mod")])
    rows.append([InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")])
    kb = InlineKeyboardMarkup(rows)
    text = "\n".join(text_lines)
    if edit:
        await edit.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
    else:
        await msg.reply_text(text, parse_mode="Markdown", reply_markup=kb)


async def handle_library_upload(update: Update, ctx, uid, doc):
    u = user_rec(uid)
    safe_name = re.sub(r'[\\/:*?"<>|]', "_", doc.file_name or "file.pdf")
    fid = LIB["next_id"]
    LIB["next_id"] += 1
    path = os.path.join(LIB_PENDING, f"{fid}_{safe_name}")
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(path)
    size = os.path.getsize(path)
    entry = {"id": fid, "name": safe_name, "path": path,
             "by": update.effective_user.full_name, "by_id": uid,
             "date": time.strftime("%Y-%m-%d"), "size": size,
             "status": "pending", "indexed": False}
    STATE["stats"]["uploads"] = STATE["stats"].get("uploads", 0) + 1
    u.pop("pending", None)
    LIB["files"].append(entry)
    if AUTO_APPROVE:
        save_lib()
        save_state()
        class FakeQ:
            message = update.message
        await approve_file(FakeQ(), entry)
        await update.message.reply_text("اتضاف للمكتبة ✅ شكرًا لمشاركتك!")
        return
    save_lib()
    save_state()
    await update.message.reply_text(
        "وصل ✅ الملف هيتعرض على الإدمن، وأول ما يتقبل هتلاقيه في المكتبة وهجيلك أقولك.")
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ موافق", callback_data=f"lib:ok:{fid}"),
        InlineKeyboardButton("❌ ارفض", callback_data=f"lib:no:{fid}"),
        InlineKeyboardButton("📝 طلب تعديل", callback_data=f"lib:chg:{fid}")]])
    for admin_id in STATE.get("admins", []):
        try:
            await ctx.bot.send_message(
                admin_id,
                f"📂 ملف جديد مستني مراجعتك:\n«{safe_name}» ({fmt_size(size)}) "
                f"من {update.effective_user.full_name}",
                reply_markup=kb)
            with open(path, "rb") as fh:
                await ctx.bot.send_document(admin_id, fh, filename=safe_name)
        except Exception as e:
            log.warning("admin notify failed: %s", e)


# ---------- PDF tools ----------

async def handle_tool_document(update: Update, uid, doc):
    u = user_rec(uid)
    pend = u.get("pending", {})
    kind = pend.get("kind", "")
    tool = kind.split(":")[1] if kind.startswith("tool:") else ""
    name = (doc.file_name or "").lower()

    if tool == "office2pdf":
        if not name.endswith((".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls")):
            await update.message.reply_text("ابعت ملف أوفيس (Word/PowerPoint/Excel) 😅")
            return
        local = os.path.join(TMP_DIR, f"u{uid}_{int(time.time()*1000)}_{name}")
        await (await doc.get_file()).download_to_drive(local)
        await update.message.reply_text("بحول… ⏳")
        try:
            out, size = pdf_tools.office_to_pdf(local, TMP_DIR)
            with open(out, "rb") as fh:
                await update.message.reply_document(
                    fh, filename=os.path.splitext(doc.file_name)[0] + ".pdf",
                    caption=f"✅ اتحول - الحجم: {fmt_size(size)}")
        except Exception as e:
            log.warning("office2pdf failed: %s", e)
            await update.message.reply_text("التحويل فشل 😕")
        u.pop("pending", None)
        save_state()
        clean_tmp(f"u{uid}_")
        return

    is_pdf = name.endswith(".pdf") or doc.mime_type == "application/pdf"
    is_img = doc.mime_type and doc.mime_type.startswith("image/")

    if tool == "img2pdf":
        if not is_img:
            await update.message.reply_text("ابعت صور (JPG/PNG) 😅")
            return
        local = os.path.join(TMP_DIR, f"u{uid}_{int(time.time()*1000)}.img")
        await (await doc.get_file()).download_to_drive(local)
        pend.setdefault("files", []).append(local)
        save_state()
        await update.message.reply_text(
            f"وصلت الصورة رقم {len(pend['files'])} ✅ ابعت اللي بعدها أو دوس «تم ✅ حوّل».")
        return

    if not is_pdf:
        await update.message.reply_text("ده مش PDF 😅 ابعت ملف PDF")
        return
    local = os.path.join(TMP_DIR, f"u{uid}_{int(time.time()*1000)}.pdf")
    await (await doc.get_file()).download_to_drive(local)

    if tool == "merge":
        pend.setdefault("files", []).append(local)
        save_state()
        await update.message.reply_text(
            f"وصل الملف رقم {len(pend['files'])} ✅ ابعت اللي بعده، أو دوس «تم ✅ ادمج» لو خلصت.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("تم ✅ ادمج", callback_data="t:done"),
                 InlineKeyboardButton("❌ إلغاء", callback_data="tools")]]))
        return

    if tool in PARAM_PROMPTS:
        u["pending"] = {"kind": f"toolparam:{tool}", "files": [local]}
        save_state()
        extra = ""
        if tool in ("split", "delpages", "rotate", "reorder", "toimg"):
            try:
                extra = f" (الملف فيه {pdf_tools.page_count(local)} صفحة)"
            except Exception:
                pass
        await update.message.reply_text(f"وصل ✅{extra}\n{PARAM_PROMPTS[tool]}",
                                        reply_markup=cancel_kbd("tools"))
        return

    # no-param tools: process immediately
    await update.message.reply_text("شغال عليه… ⏳")
    await process_simple_tool(update, uid, tool, local)


async def process_simple_tool(update: Update, uid, tool, src):
    u = user_rec(uid)
    out = src + ".out"
    try:
        if tool == "compress":
            before, after = pdf_tools.compress_pdf(src, out)
            if after >= before * 0.97:
                await update.message.reply_text(
                    f"الملف ده متعصر أصلاً 😄 الضغط مش هيفرق ({fmt_size(before)}).")
                return
            pct = (1 - after / before) * 100
            with open(out, "rb") as fh:
                await update.message.reply_document(
                    fh, filename="compressed.pdf",
                    caption=f"قبل: {fmt_size(before)} ← بعد: {fmt_size(after)} (وفّرت {pct:.0f}%)")
        elif tool == "pagenum":
            size = pdf_tools.add_page_numbers(src, out)
            with open(out, "rb") as fh:
                await update.message.reply_document(fh, filename="numbered.pdf",
                                                    caption=f"✅ ترقم - {fmt_size(size)}")
        elif tool == "totext":
            txt = src + ".txt"
            size = pdf_tools.extract_text(src, txt)
            with open(txt, "rb") as fh:
                await update.message.reply_document(fh, filename="text.txt",
                                                    caption=f"✅ النص اتحط في ملف - {fmt_size(size)}")
        elif tool == "toword":
            size = pdf_tools.pdf_to_docx(src, src + ".docx")
            with open(src + ".docx", "rb") as fh:
                await update.message.reply_document(fh, filename="converted.docx",
                    caption="✅ اتحول لوورد (نص قابل للتعديل - التنسيق الأصلي مش بيتنقل)")
        elif tool == "toppt":
            n, size = pdf_tools.pdf_to_pptx(src, src + ".pptx")
            with open(src + ".pptx", "rb") as fh:
                await update.message.reply_document(fh, filename="converted.pptx",
                    caption=f"✅ {n} صفحة اتحولت شرايع (كل صفحة صورة في سلايد)")
        else:
            await update.message.reply_text("أداة مش معروفة 😅")
            return
    except Exception as e:
        log.warning("tool %s failed: %s", tool, e)
        await update.message.reply_text("حصلت مشكلة في التنفيذ 😕 جرّب ملف تاني.")
    finally:
        u.pop("pending", None)
        save_state()
        clean_tmp(f"u{uid}_")


async def run_img2pdf(msg, uid, files):
    out = os.path.join(TMP_DIR, f"u{uid}_images.pdf")
    try:
        size = pdf_tools.images_to_pdf(files, out)
    except Exception as e:
        log.warning("img2pdf failed: %s", e)
        await msg.reply_text("التحويل فشل 😕")
        return
    u = user_rec(uid)
    u.pop("pending", None)
    save_state()
    with open(out, "rb") as fh:
        await msg.reply_document(fh, filename="images.pdf",
                                 caption=f"✅ {len(files)} صورة في PDF واحد - {fmt_size(size)}")
    clean_tmp(f"u{uid}_")


async def run_merge(msg, uid, files):
    out = os.path.join(TMP_DIR, f"u{uid}_merged.pdf")
    try:
        size = pdf_tools.merge_pdfs(files, out)
    except Exception as e:
        log.warning("merge failed: %s", e)
        await msg.reply_text("الدمج فشل 😕 جرّب ملفات تانية.")
        return
    u = user_rec(uid)
    u.pop("pending", None)
    save_state()
    with open(out, "rb") as fh:
        await msg.reply_document(fh, filename="merged.pdf",
                                 caption=f"✅ دمجت {len(files)} ملفات - الحجم: {fmt_size(size)}")
    clean_tmp(f"u{uid}_")


async def handle_range_text(update: Update, uid, text):
    """Param input for toolparam:* kinds (and legacy tool:*:range)."""
    u = user_rec(uid)
    pend = u.get("pending", {})
    kind = pend.get("kind", "")
    files = pend.get("files", [])
    if not files:
        u.pop("pending", None)
        save_state()
        return False
    src = files[0]
    tool = kind.split(":")[1] if kind.startswith("toolparam:") else \
        kind.split(":")[1] if kind.startswith("tool:") else ""
    out = src + ".out"

    async def send_out(fname, caption):
        with open(out, "rb") as fh:
            await update.message.reply_document(fh, filename=fname, caption=caption)

    def finish():
        u.pop("pending", None)
        save_state()
        clean_tmp(f"u{uid}_")

    try:
        if tool == "split":
            n_pages, size = pdf_tools.extract_pages(src, text, out)
            await send_out("extracted.pdf", f"✅ استخرجت {n_pages} صفحة - {fmt_size(size)}")
            finish()
        elif tool == "delpages":
            size = pdf_tools.delete_pages(src, text, out)
            await send_out("deleted_pages.pdf", f"✅ المسح خلص - {fmt_size(size)}")
            finish()
        elif tool == "reorder":
            size = pdf_tools.reorder_pages(src, text, out)
            await send_out("reordered.pdf", f"✅ الترتيب الجديد جاهز - {fmt_size(size)}")
            finish()
        elif tool == "rotate":
            parts = text.rsplit(" ", 1)
            if len(parts) != 2 or parts[1] not in ("90", "180", "270"):
                await update.message.reply_text("اكتب الصفحات وبعدها الزاوية 90/180/270 (مثال: 1-3 90):")
                return True
            size = pdf_tools.rotate_pages(src, parts[0], int(parts[1]), out)
            await send_out("rotated.pdf", f"✅ اتدوّر - {fmt_size(size)}")
            finish()
        elif tool == "watermark":
            if len(text) > 40:
                await update.message.reply_text("نص العلامة طويل أوي (حد أقصى 40 حرف):")
                return True
            size = pdf_tools.add_watermark(src, text, out)
            await send_out("watermarked.pdf", f"✅ العلامة اتحطت - {fmt_size(size)}")
            finish()
        elif tool == "lock":
            if len(text) < 3:
                await update.message.reply_text("الرمز قصير أوي (3 حروف على الأقل):")
                return True
            size = pdf_tools.lock_pdf(src, text.strip(), out)
            await send_out("locked.pdf", f"🔐 اتقفل بالرمز - {fmt_size(size)}")
            finish()
        elif tool == "unlock":
            try:
                size = pdf_tools.unlock_pdf(src, text.strip(), out)
            except ValueError as e:
                await update.message.reply_text(f"{e} - جرّب تاني:")
                return True
            await send_out("unlocked.pdf", f"🔓 اتفتح - {fmt_size(size)}")
            finish()
        elif tool == "toimg":
            pages = pdf_tools.parse_page_spec(text, pdf_tools.page_count(src))[:5]
            for i in pages:
                png = src + f"_p{i+1}.png"
                pdf_tools.page_to_png(src, i, png)
                with open(png, "rb") as fh:
                    await update.message.reply_photo(fh, caption=f"صفحة {i+1}")
            finish()
        else:
            return False
        return True
    except ValueError as e:
        await update.message.reply_text(f"{e} - جرّب تاني:")
        return True
    except Exception as e:
        log.warning("param tool %s failed: %s", tool, e)
        await update.message.reply_text("حصلت مشكلة 😕")
        finish()
        return True


# ---------- exams ----------

async def show_exams(msg, uid, edit=None):
    u = user_rec(uid)
    exams = u.get("exams", [])
    lines = ["⏳ *امتحاناتي*\n"]
    today = date.today()
    if not exams:
        lines.append("مفيش امتحانات مسجلة لسه. سجل امتحانك والبوت هيفكرك قبله بأسبوع و٣ أيام ويوم 👇")
    else:
        for e in sorted(exams, key=lambda x: x["date"]):
            try:
                d = datetime.strptime(e["date"], "%Y-%m-%d").date()
                left = (d - today).days
                when = "اليوم! 🏆" if left == 0 else (f"فاضل {left} يوم" if left > 0 else "خلص ✅")
            except ValueError:
                when = ""
            lines.append(f"• *{md_escape(e['subject'])}* - {e['date']} ({when})")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ سجل امتحان", callback_data="ex:add")],
        [InlineKeyboardButton("🗑 امسح امتحان", callback_data="ex:del")] if exams else [],
        [InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")],
    ])
    text = "\n".join(lines)
    if edit:
        await edit.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
    else:
        await msg.reply_text(text, parse_mode="Markdown", reply_markup=kb)


async def handle_exam_text(update: Update, uid, text):
    """Two-step exam registration. Returns True if consumed."""
    u = user_rec(uid)
    pend = u.get("pending", {})
    kind = pend.get("kind", "")
    if kind == "exam:subject":
        if len(text) > 60:
            await update.message.reply_text("اسم المادة طويل أوي 😅 اختصره")
            return True
        u["pending"] = {"kind": "exam:date", "subject": text}
        save_state()
        await update.message.reply_text(
            "تمام 👌 دلوقتي اكتب تاريخ الامتحان (مثال: 15/12 أو 15 ديسمبر):",
            reply_markup=cancel_kbd("exams"))
        return True
    if kind == "exam:date":
        try:
            d = parse_exam_date(text)
        except ValueError as e:
            await update.message.reply_text(f"{e} - جرّب تاني:")
            return True
        subject = pend.get("subject", "مادة")
        u.pop("pending", None)
        exams = u.setdefault("exams", [])
        exams.append({"subject": subject, "date": d.isoformat()})
        save_state()
        left = (d - date.today()).days
        await update.message.reply_text(
            f"اتسجل ✅ *{md_escape(subject)}* يوم {d.isoformat()} (فاضل {left} يوم)\n"
            f"هفتكرك قبلها بأسبوع و٣ أيام ويوم، ويومها الصبح 🔔",
            parse_mode="Markdown")
        await show_exams(update.message, uid)
        return True
    return False


async def summarize_pages_flow(update, uid, cid, text):
    u = user_rec(uid)
    course = course_by_id(cid)
    pages_avail = sorted({d["page"] for d in ENGINE.docs if d["course"] == cid})
    if not pages_avail:
        return
    try:
        wanted = pdf_tools.parse_page_spec(text, pages_avail[-1])
    except ValueError as e:
        await update.message.reply_text(f"{e} - جرّب تاني (مثال: 10-15):")
        return
    wanted = [p for p in wanted if p in set(pages_avail)][:8]
    if not wanted:
        await update.message.reply_text("الصفحات دي مش في الفهرس 😕")
        return
    if not llm_quota_ok(uid):
        await update.message.reply_text(f"وصلت للحد اليومي ({DAILY_LLM_LIMIT}) 🙏")
        u.pop("pending", None)
        save_state()
        return
    u.pop("pending", None)
    save_state()
    thinking = await update.message.reply_text(f"بلخص {len(wanted)} صفحة… ⏳")
    page_texts = {}
    for d in ENGINE.docs:
        if d["course"] == cid and d["page"] in wanted:
            page_texts.setdefault(d["page"], []).append(d["text"])
    joined = "\n\n".join(f"[صفحة {p}]\n" + " ".join(page_texts[p]) for p in wanted)
    try:
        out = llm.summarize_pages(joined, course["name"], CFG)
        llm_quota_bump(uid)
        save_state()
        await thinking.delete()
        await send_long(update.message, out)
    except Exception as e:
        log.warning("summarize failed: %s", e)
        await thinking.delete()
        await update.message.reply_text("حصلت مشكلة 😕 جرّب تاني.")


async def make_study_plan(msg, cid, uid, days, exam_subject, thinking=None):
    course = course_by_id(cid)
    chunks = pick_quiz_chunks(cid, n=10)
    overview = "\n".join(d["text"][:400] for d in chunks[:10])
    try:
        plan = llm.study_plan(course["name"], days, exam_subject, overview, CFG)
        llm_quota_bump(uid)
        user_rec(uid)["plan"] = {"course": cid, "days": days, "subject": exam_subject,
                                 "day": 1, "ts": int(time.time())}
        save_state()
        bg_state_sync()
        if thinking:
            await thinking.delete()
        await send_long(msg, plan)
        await msg.reply_text(
            "📌 دي خطتك. كل يوم تخلصه دوس ✅، ولو يوم فاتك دوس ⏸️ وأنا أظبطلك الباقي من غير أي زن.",
            reply_markup=plan_keyboard())
    except Exception as e:
        log.warning("study plan failed: %s", e)
        if thinking:
            await thinking.delete()
        await msg.reply_text("حصلت مشكلة 😕 جرّب تاني.")


def print_settings_text_kb(u, cid):
    course = course_by_id(cid)
    key_lbl = "✅ مع مفتاح إجابات" if u.get("print_key", True) else "❌ بدون مفتاح"
    txt = (f"🖨 *امتحان للطباعة - {md_escape(course['name'] if course else '')}*\n"
           "اختار عدد الأسئلة، ومفتاح الإجابات لو عايزه.")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("10 أسئلة", callback_data=f"m:print2:{cid}:10"),
         InlineKeyboardButton("20 سؤال", callback_data=f"m:print2:{cid}:20")],
        [InlineKeyboardButton(key_lbl, callback_data=f"m:printkey:{cid}")],
        [InlineKeyboardButton("⬅️ المادة", callback_data=f"c:{cid}")],
        nav_home_row()])
    return txt, kb


async def make_printable_quiz(msg, cid, uid, n=10, with_key=True):
    course = course_by_id(cid)
    chunks = pick_quiz_chunks(cid, n=14)
    questions = []
    if llm.available(CFG) and llm_quota_ok(uid):
        try:
            questions = llm.make_quiz(chunks, course["name"], CFG, n=n)
            if questions:
                llm_quota_bump(uid)
        except Exception as e:
            log.warning("printable quiz llm failed: %s", e)
    if not questions:
        questions = quiz_engine.generate_quiz(chunks, n=n)
    if not questions:
        await msg.reply_text("مش قادر أطلّع كويز دلوقتي 😕")
        return
    try:
        import fitz
        doc = fitz.open()

        def shape(s):
            try:
                import arabic_reshaper
                from bidi.algorithm import get_display
                return get_display(arabic_reshaper.reshape(s))
            except ImportError:
                return s

        def new_page():
            pg = doc.new_page()
            pg.insert_text((60, 40), shape(f"LUM Nursing - امتحان {course['name']}"),
                           fontsize=12)
            pg.insert_text((60, 825), shape(f"صفحة {doc.page_count}"), fontsize=9)
            return pg

        page = new_page()
        y = 70

        def new_page_if_needed(h=24):
            nonlocal page, y
            if y > 770:
                page = new_page()
                y = 70

        page.insert_text((60, y), shape("الاسم: ...............................    "
                                        "التاريخ: .... / .... / ........"), fontsize=11); y += 18
        page.insert_text((60, y), shape(f"عدد الأسئلة: {len(questions)}    "
                                        f"الزمن المقترح: {len(questions) * 2} دقيقة    "
                                        f"الدرجة: ....... / {len(questions)}"),
                         fontsize=11); y += 28
        letters = "ABCD"
        for i, qq in enumerate(questions, 1):
            new_page_if_needed(90)
            for line in str(qq["q"])[:200].split("\n"):
                page.insert_text((60, y), shape(f"{i}. {line[:90]}"), fontsize=11); y += 16
            for j, opt in enumerate(qq["options"]):
                page.insert_text((75, y), shape(f"{letters[j]}) {str(opt)[:80]}"),
                                 fontsize=10); y += 14
            y += 8
        if with_key:
            page = new_page(); y = 70
            page.insert_text((60, y), shape("مفتاح الإجابات"), fontsize=13); y += 25
            for i, qq in enumerate(questions, 1):
                new_page_if_needed()
                pg = f" (ص {qq['page']})" if qq.get("page") else ""
                page.insert_text((60, y),
                                 shape(f"{i}. {letters[qq['answer']]}{pg} - {str(qq.get('explain',''))[:60]}"),
                                 fontsize=10); y += 15
        out = os.path.join(TMP_DIR, f"quiz_{cid}.pdf")
        doc.save(out)
        doc.close()
        with open(out, "rb") as fh:
            await msg.reply_document(
                fh, filename=f"exam-{course['name'][:20]}.pdf",
                caption=(f"🖨 امتحان {course['name']} - {len(questions)} سؤال"
                         + (" + مفتاح الإجابات في الآخر" if with_key else " بدون مفتاح إجابات")))
    except Exception as e:
        log.warning("printable quiz build failed: %s", e)
        await msg.reply_text("حصلت مشكلة في بناء الـ PDF 😕")


async def weekly_report_job(ctx):
    """Weekly progress report (spec: تقرير أسبوعي). Only for students with
    notifications on and real activity since the last report; never spams.
    First sight of a user only seeds the baseline."""
    now = int(time.time())
    changed = False
    for uid_str, u in list(STATE.get("users", {}).items()):
        if not ntf_on(u, "weekly"):
            continue
        prof = (u.get("profile") or {}).values()
        decks = (u.get("decks") or {}).values()
        totals = {
            "asked": sum(p.get("asked", 0) for p in prof),
            "q_total": sum(p.get("q_total", 0) for p in prof),
            "q_right": sum(p.get("q_right", 0) for p in prof),
            "quizzes": sum(p.get("quizzes", 0) for p in prof),
            "flash": sum(c.get("reps", 0) for d in decks for c in d),
        }
        if "weekly_snap" not in u:
            u["weekly_snap"] = dict(totals)
            u["last_weekly"] = now
            changed = True
            continue
        if now - u.get("last_weekly", 0) < 7 * 86400:
            continue
        snap = u["weekly_snap"]
        d_asked = totals["asked"] - snap.get("asked", 0)
        d_qtot = totals["q_total"] - snap.get("q_total", 0)
        d_qright = totals["q_right"] - snap.get("q_right", 0)
        d_quiz = totals["quizzes"] - snap.get("quizzes", 0)
        d_flash = totals["flash"] - snap.get("flash", 0)
        u["weekly_snap"] = dict(totals)
        u["last_weekly"] = now
        changed = True
        if d_asked + d_qtot + d_flash <= 0:
            continue  # quiet week: move the baseline, send nothing
        acc = f"{round(100 * d_qright / d_qtot)}%" if d_qtot else "—"
        n_err = len(u.get("errors") or [])
        text = (f"📊 تقريرك الأسبوعي:\n"
                f"• سألت {d_asked} سؤال\n"
                f"• حليت {d_quiz} كويز ({d_qtot} سؤال، نسبة الصح {acc})\n"
                f"• راجعت {d_flash} كارت فلاش\n")
        if n_err:
            text += (f"• عندك {n_err} نقطة غلطت فيها قبل كده - "
                     f"اطلب «اختبرني من غلطاتي» واقفلها 💪\n")
        text += "استمر، كل أسبوع أحسن من اللي قبله 🚀"
        try:
            await ctx.bot.send_message(int(uid_str), text)
        except Exception as e:
            log.warning("weekly report to %s failed: %s", uid_str, e)
    if changed:
        save_state()


async def exam_reminder_job(ctx):
    """Hourly dispatcher: fires each user's daily notifications at their
    chosen hour (default 9): exam reminders, plan nudge, flashcard-due nudge.
    Each piece is gated by its per-type toggle and sends at most once a day."""
    today = date.today()
    hr = datetime.now(CAIRO).hour
    changed = False
    for uid_str, u in list(STATE.get("users", {}).items()):
        if not get_settings(u).get("ntf", True):
            continue
        if ntf_hour(u) != hr:
            continue
        if ntf_on(u, "exams"):
            for ex in u.get("exams", []):
                try:
                    d = datetime.strptime(ex["date"], "%Y-%m-%d").date()
                except (ValueError, KeyError):
                    continue
                left = (d - today).days
                if left in (7, 3, 1, 0) and ex.get("last_rem") != today.isoformat():
                    try:
                        await ctx.bot.send_message(
                            int(uid_str),
                            reminder_text(ex["subject"], left, ex["date"]),
                            parse_mode="Markdown")
                        ex["last_rem"] = today.isoformat()
                        changed = True
                    except Exception as e:
                        log.warning("exam reminder to %s failed: %s", uid_str, e)
        p = u.get("plan")
        if (ntf_on(u, "plan") and p and p.get("day", 1) <= p.get("days", 0)
                and p.get("last_nudge") != today.isoformat()):
            try:
                cname = (course_by_id(p["course"]) or {}).get("name", "")
                await ctx.bot.send_message(
                    int(uid_str),
                    f"📅 خطة النهاردة: يوم {p.get('day',1)} من {p['days']} في {cname}. خلصت مهامك؟",
                    reply_markup=plan_keyboard())
                p["last_nudge"] = today.isoformat()
                changed = True
            except Exception as e:
                log.warning("plan nudge to %s failed: %s", uid_str, e)
        if ntf_on(u, "flash") and u.get("last_flash_ntf") != today.isoformat():
            due_total = sum(deck_due_count(u, cid) for cid in (u.get("decks") or {}))
            if due_total:
                try:
                    await ctx.bot.send_message(
                        int(uid_str),
                        f"🃏 عندك {due_total} كارت فلاش مستحق المراجعة النهاردة - 5 دقايق ويخلصوا 💪",
                        reply_markup=InlineKeyboardMarkup([[
                            InlineKeyboardButton("🃏 ابدأ المراجعة", callback_data="flash")]]))
                    u["last_flash_ntf"] = today.isoformat()
                    changed = True
                except Exception as e:
                    log.warning("flash nudge to %s failed: %s", uid_str, e)
    if changed:
        save_state()



# ---------- per-student memory (adaptive AI) ----------

def profile_for(u, cid):
    """Per-course learning profile for one student."""
    return u.setdefault("profile", {}).setdefault(cid, {
        "asked": 0, "quizzes": 0, "q_right": 0, "q_total": 0, "mistakes": []})


def student_ctx(u, cid, course_name):
    """Arabic profile+settings block injected into AI prompts."""
    s = get_settings(u)
    lines = ["", "ملف الطالب ده عندك (اتعامل معاه بشكل شخصي مش عام):"]
    exp = s.get("exp", "متوسط")
    lang = s.get("lang", "ar")
    if exp == "مختصر":
        lines.append("- بيفضل الإجابة المختصرة المباشرة: قلّل الحشو والتفاصيل الجانبية.")
    elif exp == "تفصيلي":
        lines.append("- بيفضل الشرح التفصيلي: وسّع وغطّ الزوايا المهمة.")
    elif exp == "من الصفر":
        lines.append("- اعتبره أول مرة يذاكر الموضوع: اشرح من الأساسيات وبأمثلة يومية.")
    if lang == "en":
        lines.append("- Answer in English, keeping the scientific terms as-is.")
    elif lang == "mix":
        lines.append("- جاوب بالعربي المصري واكتب المصطلحات العلمية English زي ما هي.")
    p = (u.get("profile") or {}).get(cid)
    if not p or (p["asked"] == 0 and p["q_total"] == 0):
        return ("\n".join(lines) + "\n") if len(lines) > 2 else ""
    if p["q_total"]:
        pct = round(100 * p["q_right"] / p["q_total"])
        level = ("ممتاز" if pct >= 85 else "كويس" if pct >= 70 else
                 "متوسط" if pct >= 50 else "لسه بيعاني")
        lines.append(f"- مستواه في المادة دي: {level} ({pct}% صح في {p['q_total']} سؤال كويز).")
        if pct < 50:
            lines.append("- اشرحله من الأساسيات وبأمثلة بسيطة، متفترضش إنه فاهم.")
        elif pct >= 85:
            lines.append("- مستواه عالي، ممكن تديله تفاصيل أعمق ونقط متقدمة.")
    if p["mistakes"]:
        recent = " | ".join(p["mistakes"][-3:])
        lines.append(f"- غلط قبل كده في: {recent} - لو السؤال قريب منهم، ركّز على توضيحهم.")
        lines.append("- لو بتعمله كويز: ضمّن أسئلة بتختبر نقاط ضعفه دي بصيغ جديدة.")
    return "\n".join(lines) + "\n"


def record_quiz_result(u, cid, quiz):
    """Store quiz outcome + wrong-answer stems into the student profile."""
    p = profile_for(u, cid)
    p["quizzes"] += 1
    p["q_total"] += len(quiz["questions"])
    p["q_right"] += quiz["score"]
    for i, qq in enumerate(quiz["questions"]):
        if i in quiz.get("wrong", []):
            stem = str(qq["q"])[:80]
            if stem not in p["mistakes"]:
                p["mistakes"].append(stem)
    p["mistakes"] = p["mistakes"][-10:]


def log_quiz_error(u, cid, question, chosen_idx):
    """Classified error log (spec 8.1). Repeats increment a counter and get
    flagged; single mistakes get a heuristic type. Feeds remedial quizzes."""
    errors = u.setdefault("errors", [])
    stem = str(question["q"])[:120]
    for e in errors:
        if e["stem"] == stem and e["course"] == cid:
            e["times"] = e.get("times", 1) + 1
            e["ts"] = int(time.time())
            e["type"] = "خطأ متكرر - غالبًا نسيان أو خلط ثابت"
            return
    opts = question.get("options", [])
    correct_idx = question.get("answer", 0)
    chosen_txt = str(opts[chosen_idx])[:100] if 0 <= chosen_idx < len(opts) else "؟"
    correct_txt = str(opts[correct_idx])[:100] if 0 <= correct_idx < len(opts) else "؟"
    def _ws(s):
        return set(re.findall(r"[A-Za-zء-ي]{4,}", s.lower()))
    overlap = len(_ws(chosen_txt) & _ws(correct_txt))
    etype = ("خلط بين مصطلحين متشابهين" if overlap >= 1
             else "عدم فهم أو نسيان المعلومة")
    errors.append({"stem": stem, "q": question, "course": cid,
                   "chosen": chosen_txt, "correct": correct_txt,
                   "type": etype, "times": 1, "ts": int(time.time())})
    del errors[:-80]


async def start_remedial_quiz(msg, cid, uid):
    """Quiz built from the student's own logged mistakes (spec 9.2 اختبار علاجي),
    options reshuffled so it tests memory not position."""
    u = user_rec(uid)
    errs = [e for e in u.get("errors", []) if e["course"] == cid]
    if not errs:
        await msg.reply_text("مفيش أخطاء مسجلة في المادة دي 🎉 اعمل كويز عادي الأول.")
        return
    qs, seen = [], set()
    for e in sorted(errs, key=lambda x: (-x.get("times", 1), -x["ts"])):
        if e["stem"] in seen:
            continue
        seen.add(e["stem"])
        qq = dict(e["q"])
        opts = list(qq.get("options", []))
        if len(opts) >= 2:
            order = list(range(len(opts)))
            random.shuffle(order)
            qq["options"] = [opts[i] for i in order]
            qq["answer"] = order.index(qq.get("answer", 0))
        qs.append(qq)
        if len(qs) >= 5:
            break
    u["quiz"] = {"course": cid, "questions": qs, "idx": 0, "score": 0,
                 "remedial": True}
    STATE["stats"]["quizzes"] = STATE["stats"].get("quizzes", 0) + 1
    save_state()
    bg_state_sync()
    await msg.reply_text(
        f"📝 كويز علاجي: {len(qs)} أسئلة من اللي غلطت فيهم قبل كده (بترتيب اختيارات مختلف). يلا نعالجهم 💪")
    await send_next_quiz_question(msg, uid)

# ---------- flashcards (SM-2 spaced repetition) ----------

def _card_id(front):
    return hashlib.md5(front.strip().lower().encode()).hexdigest()[:10]


def get_deck(u, cid):
    return u.setdefault("decks", {}).setdefault(cid, [])


def sm2_update(card, quality):
    """Simplified SM-2. quality: 0=نسيت 1=صعبة 2=جيدة 3=سهلة."""
    today = date.today()
    if quality == 0:
        card["reps"] = 0
        card["interval"] = 0
        card["due"] = today.isoformat()
        card["lapses"] = card.get("lapses", 0) + 1
        return
    ease = max(1.3, card.get("ease", 2.5)
               + (0.1 - (3 - quality) * (0.08 + (3 - quality) * 0.02)))
    reps = card.get("reps", 0) + 1
    interval = (1 if reps == 1 else 3 if reps == 2
                else max(1, round(card.get("interval", 1) * ease)))
    card.update(reps=reps, ease=round(ease, 3), interval=interval,
                due=(today + timedelta(days=interval)).isoformat())


def _flash_card(u, fl):
    """Resolve the current session card (new id-based or legacy dict)."""
    try:
        item = fl["cards"][fl["idx"]]
    except (IndexError, KeyError, TypeError):
        return None
    if isinstance(item, dict):
        return item
    for c in get_deck(u, fl.get("course", "")):
        if c["id"] == item:
            return c
    return None


def deck_due_count(u, cid):
    today = date.today().isoformat()
    return sum(1 for c in u.get("decks", {}).get(cid, [])
               if c.get("due", today) <= today)


async def start_flash(msg, cid, uid):
    course = course_by_id(cid)
    u = user_rec(uid)
    deck = get_deck(u, cid)
    today = date.today().isoformat()

    due = [c for c in deck if c.get("reps", 0) > 0 and c.get("due", today) <= today]
    fresh = [c for c in deck if c.get("reps", 0) == 0]
    session = (due + fresh)[:12]

    if len(session) < 4:
        chunks = pick_quiz_chunks(cid, n=12 if (llm.available(CFG) and llm_quota_ok(uid)) else 26)
        if chunks:
            cards = []
            if llm.available(CFG) and llm_quota_ok(uid):
                try:
                    # English subject (tg 30770338): cards stay English Q&A
                    # from the source only, colloquial clarification allowed
                    make_cards = (llm.make_flashcards_en if is_english_course(course)
                                  else llm.make_flashcards)
                    cards = make_cards(chunks, course["name"], CFG, n=8)
                    if cards:
                        llm_quota_bump(uid)
                except Exception as e:
                    log.warning("gemini flashcards failed: %s", e)
            if not cards:
                cards = quiz_engine.generate_flashcards(chunks, n=8)
            have = {c["id"] for c in deck}
            for c in cards:
                fid = _card_id(c["front"])
                if fid not in have:
                    deck.append({"id": fid, "front": c["front"], "back": c["back"],
                                 "page": c.get("page"), "reps": 0, "ease": 2.5,
                                 "interval": 0, "due": today})
                    have.add(fid)
            fresh = [c for c in deck if c.get("reps", 0) == 0]
            session = (due + fresh)[:12]
        if len(session) < 4:
            # fresh/tiny deck: widen the net once with a big deterministic sample
            # so a new course doesn't dead-end on an unlucky random chunk pick
            more = [d for d in ENGINE.docs if d["course"] == cid][:80]
            if len(more) > len(chunks or []):
                have = {c["id"] for c in deck}
                for c in quiz_engine.generate_flashcards(more, n=12):
                    fid = _card_id(c["front"])
                    if fid not in have:
                        deck.append({"id": fid, "front": c["front"], "back": c["back"],
                                     "page": c.get("page"), "reps": 0, "ease": 2.5,
                                     "interval": 0, "due": today})
                        have.add(fid)
                fresh = [c for c in deck if c.get("reps", 0) == 0]
                session = (due + fresh)[:12]

    if not session:
        if not deck:
            await msg.reply_text("الملف ده مش مفهرس 😕")
            return
        next_due = min((c["due"] for c in deck if c.get("reps", 0) > 0), default=None)
        await msg.reply_text("مفيش كروت مستحقة النهاردة 🎉"
                             + (f"\nأقرب مراجعة جاية: {next_due}" if next_due else ""))
        return

    u["flash"] = {"course": cid, "cards": [c["id"] for c in session],
                  "idx": 0, "ratings": []}
    save_state()
    bg_state_sync()
    await msg.reply_text(
        f"🃏 فلاش كاردز *{md_escape(course['name'])}* - {len(session)} كارت في جلسة النهاردة. اقلب وراجع!",
        parse_mode="Markdown")
    await send_next_flash(msg, uid)


async def send_next_flash(msg, uid):
    u = user_rec(uid)
    fl = u.get("flash")
    if not fl:
        return
    i, cards = fl["idx"], fl["cards"]
    if i >= len(cards):
        ratings = fl.get("ratings", [])
        total = len(cards)
        good = ratings.count(2) + ratings.count(3)
        pct = good / total * 100 if total else 0
        verdict = ("مستواك ممتاز في الجزء ده 🏆" if pct >= 80 else
                   "كويس، راجع اللي وقف معاك مرة تانية 👏" if pct >= 50 else
                   "الجزء ده محتاج مذاكرة مش بس مراجعة 📖 اسألني فيه")
        summary = (f"💪 سهلة: {ratings.count(3)}  ✅ جيدة: {ratings.count(2)}\n"
                   f"😐 صعبة: {ratings.count(1)}  ❌ نسيت: {ratings.count(0)}")
        await msg.reply_text(
            f"خلصت جلسة النهاردة ✅\n{summary}\n{verdict}\n\nالكروت اللي وقفت معاك هترجعلك تاني على حسب نظام التكرار المتباعد 😉",
            parse_mode="Markdown")
        u.pop("flash", None)
        save_state()
        bg_state_sync()
        return
    card = _flash_card(u, fl)
    if not card:
        fl["idx"] += 1
        save_state()
        await send_next_flash(msg, uid)
        return
    await msg.reply_text(
        f"🏏 كارت {i+1}/{len(cards)}\n\n*{md_escape(card['front'])}*\n\n_فكر في الإجابة الأول…_",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("👁 أظهر الإجابة", callback_data="fc:show")],
            [InlineKeyboardButton("⏹ إنهاء المراجعة", callback_data="fc:quit")]]))


# ---------- voice ----------

async def on_voice(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    u = user_rec(uid)
    if not GEMINI_KEY:
        await update.message.reply_text(
            "ميزة الأسئلة بالصوت محتاجة مفتاح Gemini المجاني - لسه مش متوصلة 🎙\n"
            "اكتب سؤالك دلوقتي وهجاوبك عادي.")
        return
    if not u.get("ai_notice_ok"):
        # voice audio itself goes to the free Gemini API: ask once before the first send
        u["pending_voice"] = {"file_id": update.message.voice.file_id}
        save_state()
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ فهمت، كمّل", callback_data="aiok:voice")],
            [InlineKeyboardButton("❌ لأ، بلاش", callback_data="cx")]])
        await update.message.reply_text(AI_NOTICE_VOICE, reply_markup=kb)
        return
    voice = update.message.voice
    if getattr(voice, "duration", 0) and voice.duration > 120:
        await update.message.reply_text("الفويس طويل أوي 🎙 خليها أقل من دقيقتين وابعتها تاني.")
        return
    if getattr(voice, "file_size", 0) and voice.file_size > 10 * 1024 * 1024:
        await update.message.reply_text("حجم الفويس كبير أوي 😅 جرّب تسجل أقصر.")
        return
    if not llm_quota_ok(uid):
        await update.message.reply_text(
            f"وصلت للحد اليومي ({DAILY_LLM_LIMIT} سؤال) عشان الخدمة المجانية تفضل شغالة للكل 🙏 بكرة يوم جديد!")
        return
    thinking = await update.message.reply_text("بسمعك… 🎧")
    try:
        f = await voice.get_file()
        data = await f.download_as_bytearray()
        text = llm.transcribe_audio(bytes(data), GEMINI_KEY)
        llm_quota_bump(uid)
    except Exception as e:
        log.warning("transcription failed: %s", e)
        await thinking.edit_text("مش سامعك كويس 😅 ابعت الفويس تاني أو اكتب سؤالك.")
        return
    u["last_voice"] = text[:1500]
    save_state()
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("📝 عرض النص كامل", callback_data="vc:text"),
        InlineKeyboardButton("🔁 إعادة التسجيل", callback_data="vc:retry")]])
    await thinking.edit_text(f"🎙 سمعتك بتقول: «{text[:300]}»", reply_markup=kb)
    await answer_flow(update.message, uid, text)


async def answer_flow(msg, uid, text):
    """Shared Q&A flow for typed and voice questions."""
    u = user_rec(uid)
    pend = u.get("pending") or {}

    if pend.get("kind") == "clarify":
        qa = u.get("last_qa") or {}
        if not qa.get("a"):
            u["pending"] = None
            save_state()
            await msg.reply_text("الإجابة الأصلية مش موجودة عندي 😕 اسأل السؤال من الأول.")
            return
        if not llm.available(CFG):
            u["pending"] = None
            save_state()
            await need_gemini(msg)
            return
        if not llm_quota_ok(uid):
            u["pending"] = None
            save_state()
            await msg.reply_text(
                f"وصلت للحد اليومي ({DAILY_LLM_LIMIT} سؤال) عشان الخدمة المجانية تفضل شغالة للكل 🙏 بكرة يوم جديد!")
            return
        await maybe_ai_notice(msg, u)
        thinking = await msg.reply_text("بوضّحهالك… 🔍")
        try:
            ans = llm.clarify_point(qa["q"], qa["a"], text, CFG)
            llm_quota_bump(uid)
            u["pending"] = None
            save_state()
            await thinking.delete()
            await send_long(msg, "🔍 " + ans)
        except Exception as e:
            log.warning("clarify failed: %s", e)
            u["pending"] = None
            save_state()
            await thinking.delete()
            await msg.reply_text("حصلت مشكلة 😕 جرّب تاني.")
        return

    if pend.get("kind") == "libsearch":
        u["pending"] = None
        u["lib_q"] = text[:80]
        save_state()
        txt, kb, n = lib_search_text_kb(u["lib_q"])
        await msg.reply_text(txt, parse_mode="Markdown", reply_markup=kb)
        if n:
            STATE["stats"]["lib_searches"] = STATE["stats"].get("lib_searches", 0) + 1
            save_state()
        return

    if pend.get("kind") == "conv_rename":
        cv = get_convs(u).get(pend.get("id"))
        u["pending"] = {"kind": "conv", "id": pend.get("id")} if cv else None
        if not cv:
            save_state()
            await msg.reply_text("المحادثة مش موجودة 😕")
            return
        cv["title"] = text[:40]
        save_state()
        await msg.reply_text(f"✏️ اتسمت: {cv['title']}")
        return

    if pend.get("kind") == "conv":
        cv = get_convs(u).get(pend.get("id"))
        if not cv:
            u["pending"] = None
            save_state()
            await msg.reply_text("المحادثة مش موجودة 😕", reply_markup=home_keyboard())
            return
        if not llm_quota_ok(uid):
            await msg.reply_text(
                f"وصلت للحد اليومي ({DAILY_LLM_LIMIT} سؤال) عشان الخدمة المجانية تفضل شغالة للكل 🙏 بكرة يوم جديد!")
            return
        await maybe_ai_notice(msg, u)
        thinking = await msg.reply_text("بفكر… 🤖")
        try:
            ans = llm.conv_chat(text, cv.get("msgs", []), conv_ctx_label(cv), CFG)
            llm_quota_bump(uid)
            cv["msgs"].append({"role": "user", "text": text[:600]})
            cv["msgs"].append({"role": "assistant", "text": ans[:1200]})
            cv["msgs"] = cv["msgs"][-CONV_MAX_MSGS:]
            cv["updated"] = time.time()
            STATE["stats"]["ai"] = STATE["stats"].get("ai", 0) + 1
            save_state()
            await thinking.delete()
            await send_long(msg, ans)
        except Exception as e:
            log.warning("conv chat failed: %s", e)
            await thinking.delete()
            # keep the conversation pending so a retry just continues (tg 30781215)
            await msg.reply_text(
                "الـ AI ضغطه عالي دلوقتي 😅 ابعت رسالتك تاني بعد شوية وهكمل معاك على طول.\n"
                "ولو سؤالك في مادة، اسأل في الملف من القايمة وهجيبلك الإجابة منه برقم الصفحة 📚",
                reply_markup=home_keyboard())
        return

    if pend.get("kind") == "ai":
        if not llm_quota_ok(uid):
            await msg.reply_text(
                f"وصلت للحد اليومي ({DAILY_LLM_LIMIT} سؤال) عشان الخدمة المجانية تفضل شغالة للكل 🙏 بكرة يوم جديد!")
            return
        await maybe_ai_notice(msg, u)
        thinking = await msg.reply_text("بفكر… 🤖")
        try:
            ans = llm.ai_chat(text, CFG)
            llm_quota_bump(uid)
            STATE["stats"]["ai"] = STATE["stats"].get("ai", 0) + 1
            save_state()
            await thinking.delete()
            await send_long(msg, ans)
        except Exception as e:
            log.warning("ai chat failed: %s", e)
            await thinking.delete()
            await msg.reply_text(
                "الـ AI ضغطه عالي دلوقتي 😅 ابعت سؤالك تاني بعد شوية.\n"
                "ولو سؤال مذاكرة، اسأل في الملف من القايمة وهجيبلك الإجابة منه برقم الصفحة 📚",
                reply_markup=home_keyboard())
        return

    cid = u.get("course")
    if not cid or not course_by_id(cid):
        await msg.reply_text("اختار ملف من القائمة الأول واسأل براحتك 👇",
                             reply_markup=home_keyboard())
        return
    if not any(d["course"] == cid for d in ENGINE.docs):
        await msg.reply_text("الملف ده مش مفهرس للمذاكرة 😕")
        return

    course = course_by_id(cid)
    STATE["stats"]["questions"] = STATE["stats"].get("questions", 0) + 1
    save_state()

    query = expand_query(text)
    hits = ENGINE.search(query, course=cid, top_k=5)
    if not hits and query != text:
        hits = ENGINE.search(text, course=cid, top_k=5)
    if not hits:
        await msg.reply_text(
            "مش لاقي إجابة كويسة في الملف 🤔 جرّب تصيغ السؤال بطريقة تانية أو بمصطلح إنجليزي.")
        return

    thinking = await msg.reply_text("بدوّر في الملف… 📖")

    if llm.available(CFG) and llm_quota_ok(uid):
        await maybe_ai_notice(msg, u)
        try:
            profile_for(u, cid)["asked"] += 1
            ans = llm.answer_question(text, hits, course["name"], CFG,
                                      student_ctx=student_ctx(u, cid, course["name"]))
            llm_quota_bump(uid)
            u["last_qa"] = {"q": text, "a": ans[:2000],
                            "src": [{"page": h["page"], "excerpt": h["text"][:450]}
                                    for h in hits[:3]]}
            save_state()
            await thinking.delete()
            await send_long(msg, ans, reply_markup=qa_actions_keyboard(cid))
            return
        except Exception as e:
            log.warning("gemini answer failed: %s", e)

    await thinking.delete()
    formatted = format_passage_answer(hits, course)
    u["last_qa"] = {"q": text, "a": " ".join(h["text"][:600] for h in hits[:2]),
                    "src": [{"page": h["page"], "excerpt": h["text"][:450]}
                            for h in hits[:3]]}
    save_state()
    await send_long(msg, formatted, parse_mode="Markdown",
                    reply_markup=qa_actions_keyboard(cid))


# ---------- translate any input (tg 30797389) ----------

def docx_text(path):
    """Dependency-free .docx text extraction (docx is a zip of XML)."""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
        xml = re.sub(r"</w:p>", "\n", xml)
        return re.sub(r"<[^>]+>", "", xml)
    except Exception:
        return ""


def extract_any_text(path, name, mime):
    lower = (name or "").lower()
    if lower.endswith(".pdf") or mime == "application/pdf":
        out_txt = path + ".txt"
        try:
            pdf_tools.extract_text(path, out_txt)
            with open(out_txt, encoding="utf-8", errors="ignore") as fh:
                return fh.read()
        except Exception:
            return ""
        finally:
            try:
                os.remove(out_txt)
            except OSError:
                pass
    if lower.endswith((".txt", ".md", ".csv")) or (mime or "").startswith("text/"):
        with open(path, encoding="utf-8", errors="ignore") as fh:
            return fh.read()
    if lower.endswith(".docx"):
        return docx_text(path)
    return ""


IMAGE_BLOCKED_MSG = ("🔒 ترجمة الصور متقفلة حاليًا لحماية خصوصيتك: الصورة مينفعش نشيل منها البيانات الشخصية "
                     "قبل ما تتبعت لأي AI خارجي. ابعت النص مكتوب وهيترجم فورًا ومجانًا ⚡")


async def handle_translate_photo(update, uid):
    """Photo inside a translate flow: one fast vision call, translation back."""
    u = user_rec(uid)
    if not llm.image_ai_allowed(CFG):
        await update.message.reply_text(IMAGE_BLOCKED_MSG)
        return
    if not llm.available(CFG):
        await update.message.reply_text(
            "ترجمة الصور محتاجة الـ AI وهو مش متوصل دلوقتي 😕 ابعت النص مكتوب وهيترجم فورًا.")
        return
    if not llm_quota_ok(uid):
        await update.message.reply_text(
            f"وصلت للحد اليومي ({DAILY_LLM_LIMIT}) لخصائص الـ AI 🙏 ابعت النص مكتوب - ترجمة النصوص فورية ومن غير حد.")
        return
    thinking = await update.message.reply_text("بقرا الصورة وبترجم… ⚡")
    try:
        photo = update.message.photo[-1]
        data = await (await photo.get_file()).download_as_bytearray()
        await maybe_ai_notice(update.message, u)
        out = llm.translate_image(bytes(data), "image/jpeg", CFG)
        llm_quota_bump(uid)
        save_state()
        await thinking.delete()
        await send_long(update.message, "🌐 الترجمة:\n\n" + out)
    except Exception as e:
        log.warning("photo translate failed: %s", e)
        await thinking.delete()
        await update.message.reply_text("مش قادر أقرا الصورة دي 😕 ابعتها أوضح أو اكتب النص.")


async def handle_translate_document(update, uid, doc):
    """File inside a translate flow: extract text (PDF/Word/txt) or vision for
    images, translate fast, reply inline or as a translated .txt."""
    u = user_rec(uid)
    name = doc.file_name or ""
    mime = doc.mime_type or ""
    if (doc.file_size or 0) > 15 * 1024 * 1024:
        await update.message.reply_text("الملف كبير أوي (أكتر من 15 ميجا) 😅 ابعته أجزاء أو صور صفحات.")
        return
    if mime.startswith("image/"):
        if not llm.image_ai_allowed(CFG):
            await update.message.reply_text(IMAGE_BLOCKED_MSG)
            return
        if not llm.available(CFG) or not llm_quota_ok(uid):
            await update.message.reply_text(
                "ترجمة الصور محتاجة الـ AI ومش متاحة دلوقتي 😕 ابعت النص مكتوب وهيترجم فورًا.")
            return
        thinking = await update.message.reply_text("بقرا الصورة وبترجم… ⚡")
        try:
            data = await (await doc.get_file()).download_as_bytearray()
            await maybe_ai_notice(update.message, u)
            out = llm.translate_image(bytes(data), mime, CFG)
            llm_quota_bump(uid)
            save_state()
            await thinking.delete()
            await send_long(update.message, "🌐 الترجمة:\n\n" + out)
        except Exception as e:
            log.warning("image-doc translate failed: %s", e)
            await thinking.delete()
            await update.message.reply_text("مش قادر أقرا الصورة دي 😕 جرّب صيغة تانية.")
        return
    thinking = await update.message.reply_text("بترجم الملف… ⚡")
    local = os.path.join(TMP_DIR, f"tr_{uid}_{int(time.time()*1000)}_" +
                         re.sub(r"[^\w.]", "_", name or "file"))
    try:
        await (await doc.get_file()).download_to_drive(local)
        text = extract_any_text(local, name, mime)
        if not text.strip():
            await thinking.delete()
            await update.message.reply_text(
                "مش لاقي نص أترجمه في الملف ده 😕 لو PDF سكان/صور، ابعت صورة الصفحة وهترجمها.")
            return
        mode = ((u.get("pending") or {}).get("kind") or "tr:g").split(":")[1]
        text = text[:60000]
        if mode in tr_mod.AI_MODES and len(text) <= 3000 \
                and llm.available(CFG) and llm_quota_ok(uid):
            await maybe_ai_notice(update.message, u)
            out = tr_mod.ai_translate(text, mode, CFG)
            llm_quota_bump(uid)
        else:
            try:
                out = tr_mod.google_translate_long(text, tr_mod.target_lang(text))
            except Exception:
                # privacy: extracted document text never fails over to the free AI
                await thinking.delete()
                await update.message.reply_text(
                    "ترجمة جوجل السريعة مشغولة دلوقتي 😕 ملفات المستندات مبتتحولش للـ AI لحماية خصوصيتك. "
                    "جرّب بعد دقيقة، أو ابعت النص مكتوب.")
                return
        save_state()
        await thinking.delete()
        if len(out) <= 3500:
            await send_long(update.message, "🌐 الترجمة:\n\n" + out)
        else:
            out_path = local + ".translated.txt"
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(out)
            base = os.path.splitext(os.path.basename(name or "file"))[0]
            with open(out_path, "rb") as fh:
                await update.message.reply_document(
                    fh, filename=base + "_مترجم.txt",
                    caption="🌐 ترجمة الملف كاملة ✅")
            try:
                os.remove(out_path)
            except OSError:
                pass
    except Exception as e:
        log.warning("doc translate failed: %s", e)
        try:
            await thinking.delete()
        except Exception:
            pass
        await update.message.reply_text("حصلت مشكلة في ترجمة الملف 😕 جرّب تاني أو ابعت النص على طول.")
    finally:
        try:
            os.remove(local)
        except OSError:
            pass


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    u = user_rec(uid)
    pend = u.get("pending") or {}
    if pend.get("kind", "").startswith("tr:"):
        await handle_translate_photo(update, uid)
        return
    if pend.get("kind") != "tool:img2pdf":
        return
    photo = update.message.photo[-1]
    local = os.path.join(TMP_DIR, f"u{uid}_{int(time.time()*1000)}.jpg")
    await (await photo.get_file()).download_to_drive(local)
    pend.setdefault("files", []).append(local)
    save_state()
    await update.message.reply_text(
        f"وصلت الصورة رقم {len(pend['files'])} ✅ ابعت اللي بعدها أو دوس «تم ✅ حوّل».")


# ---------- documents ----------

async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    u = user_rec(uid)
    pend = u.get("pending") or {}
    kind = pend.get("kind", "")
    doc = update.message.document
    if not doc:
        return
    if kind == "lib:upload":
        await handle_library_upload(update, ctx, uid, doc)
        return
    if kind.startswith("tr:"):
        await handle_translate_document(update, uid, doc)
        return
    if kind.startswith("toolparam:"):
        await update.message.reply_text("أنا مستني إدخال نص مش ملف 😄 (أو /cancel)")
        return
    if kind.startswith("tool:"):
        await handle_tool_document(update, uid, doc)
        return
    await update.message.reply_text(
        "عايز تعمل إيه بالملف ده؟",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🛠 أدوات PDF", callback_data="tools"),
             InlineKeyboardButton("📂 ارفعه للمكتبة", callback_data="lib:up")],
            nav_home_row(),
        ]))


# ---------- text (AI / questions / ranges) ----------

async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    u = user_rec(uid)
    text = (update.message.text or "").strip()
    if not text:
        return

    pend = u.get("pending") or {}
    pkind = pend.get("kind", "")

    if pkind.startswith("toolparam:") or pkind.endswith(":range"):
        if await handle_range_text(update, uid, text):
            return
    if pkind.startswith("exam:"):
        if await handle_exam_text(update, uid, text):
            return
    if pkind.startswith("tr:"):
        mode = pkind.split(":")[1]
        thinking = await update.message.reply_text("بترجم… 🌐")
        try:
            if mode in tr_mod.AI_MODES:
                if not llm_quota_ok(uid):
                    await thinking.delete()
                    await update.message.reply_text(
                        f"وصلت للحد اليومي ({DAILY_LLM_LIMIT}) لأوضاع الـ AI 🙏 الترجمة السريعة مجانية من غير حد.")
                    return
                await maybe_ai_notice(update.message, u)
                out = tr_mod.ai_translate(text, mode, CFG)
                llm_quota_bump(uid)
                save_state()
            else:
                try:
                    out = tr_mod.google_translate(text, tr_mod.target_lang(text))
                except Exception:
                    if not (llm.available(CFG) and llm_quota_ok(uid)):
                        raise
                    # Google free endpoint rate-limited us: fall back to the AI
                    # translator so the feature stays up (tg 30800733)
                    await maybe_ai_notice(update.message, u)
                    out = tr_mod.ai_translate(text, "lit", CFG)
                    llm_quota_bump(uid)
                    save_state()
            await thinking.delete()
            await send_long(update.message, "🌐 الترجمة:\n\n" + out)
        except Exception as e:
            log.warning("translate failed: %s", e)
            await thinking.delete()
            await update.message.reply_text("الترجمة فشلت 😕 جرّب تاني.")
        return
    if pkind.startswith("sum:"):
        cid = pkind.split(":", 1)[1]
        await summarize_pages_flow(update, uid, cid, text)
        return
    if pkind.startswith("plan:"):
        cid = pkind.split(":", 1)[1]
        if not text.strip().isdigit() or not (1 <= int(text.strip()) <= 90):
            await update.message.reply_text("اكتب عدد الأيام رقم (1-90):")
            return
        u.pop("pending", None)
        save_state()
        thinking = await update.message.reply_text("برسم الخطة… ⏳")
        await make_study_plan(update.message, cid, uid, int(text.strip()), None, thinking)
        return

    await answer_flow(update.message, uid, text)


# ---------- quiz ----------

def _local_quiz(chunks, kind, qn):
    """Deterministic-free local quiz generation by kind (no LLM)."""
    if kind == "tf":
        return quiz_engine.generate_tf(chunks, n=qn)
    if kind == "mix":
        half = max(1, qn // 2)
        qs = (quiz_engine.generate_quiz(chunks, n=half)
              + quiz_engine.generate_tf(chunks, n=qn - half))
        random.shuffle(qs)
        return qs
    return quiz_engine.generate_quiz(chunks, n=qn)


async def start_quiz(msg, cid, uid, kind="mcq"):
    course = course_by_id(cid)
    qn = get_settings(user_rec(uid)).get("qn", 5)
    chunks = pick_quiz_chunks(cid, n=12 if (llm.available(CFG) and llm_quota_ok(uid)) else 26)
    if not chunks:
        await msg.reply_text("الملف ده مش مفهرس 😕")
        return
    questions = []

    if llm.available(CFG) and llm_quota_ok(uid):
        try:
            u0 = user_rec(uid)
            questions = llm.make_quiz(chunks, course["name"], CFG, n=qn,
                                      student_ctx=student_ctx(u0, cid, course["name"]),
                                      kind=kind)
            if questions:
                llm_quota_bump(uid)
        except Exception as e:
            log.warning("gemini quiz failed: %s", e)

    if not questions:
        questions = _local_quiz(chunks, kind, qn)

    if not questions:
        # widen the net once with a big deterministic sample: a fresh course can
        # dead-end on an unlucky random chunk pick
        more = [d for d in ENGINE.docs if d["course"] == cid][:80]
        if len(more) > len(chunks):
            questions = _local_quiz(more, kind, qn)

    if not questions:
        await msg.reply_text("مش قادر أطلّع كويز كويس من الجزء ده 😕 جرّب تاني.")
        return

    u = user_rec(uid)
    u["quiz"] = {"course": cid, "questions": questions, "idx": 0, "score": 0}
    STATE["stats"]["quizzes"] = STATE["stats"].get("quizzes", 0) + 1
    save_state()
    await msg.reply_text(
        f"📝 كويز *{md_escape(course['name'])}* - {len(questions)} أسئلة. بالتوفيق! 💪",
        parse_mode="Markdown")
    await send_next_quiz_question(msg, uid)


async def send_next_quiz_question(msg, uid):
    u = user_rec(uid)
    quiz = u.get("quiz")
    if not quiz:
        return
    i = quiz["idx"]
    questions = quiz["questions"]
    if i >= len(questions):
        score = quiz["score"]
        total = len(questions)
        verdict = ("ممتاز يا دكتور! 🏆" if score == total else
                   "كويس جدًا 👏" if score >= total * 0.7 else
                   "ماشي، بس راجع اللي غلطت فيه 📖" if score >= total / 2 else
                   "محتاج مراجعة يا بطل، اسألني في اللي وقف معاك 💪")
        await msg.reply_text(f"خلص الكويز ✅\nنتيجتك: *{score}/{total}*\n{verdict}",
                             parse_mode="Markdown")
        record_quiz_result(u, quiz["course"], quiz)
        u.pop("quiz", None)
        save_state()
        bg_state_sync()
        return
    qq = questions[i]
    head = f"سؤال {i+1}/{len(questions)}"
    if qq.get("type") == "tf":
        head += " - صح ولا غلط؟"
    if qq.get("page"):
        head += f" (من حوالي صفحة {qq['page']})"
    await msg.reply_text(f"*{md_escape(head)}*\n\n{md_escape(str(qq['q']))}",
                         parse_mode="Markdown",
                         reply_markup=quiz_options_keyboard(i, qq["options"]))


async def handle_quiz_answer(qmsg, uid, qidx, opt):
    u = user_rec(uid)
    quiz = u.get("quiz")
    if not quiz or qidx != quiz["idx"]:
        try:
            await qmsg.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    question = quiz["questions"][qidx]
    correct = question["answer"]
    chosen_letter = "ABCD"[opt] if 0 <= opt < 4 else "?"
    correct_letter = "ABCD"[correct] if 0 <= correct < 4 else "?"
    if opt == correct:
        quiz["score"] += 1
        head = f"✅ صح يا بطل! ({chosen_letter})"
    else:
        quiz.setdefault("wrong", []).append(qidx)
        log_quiz_error(u, quiz["course"], question, opt)
        head = f"❌ غلط - الصح: ({correct_letter}) {md_escape(str(question['options'][correct])[:120])}"
    explain = question.get("explain", "")
    page = question.get("page", 0)
    body = f"{head}\n\n💡 {md_escape(str(explain)[:600])}"
    if page:
        body += f"\n📄 راجع صفحة {page}"
    quiz["idx"] += 1
    save_state()
    bg_state_sync()
    await qmsg.edit_message_text(f"{md_escape(str(question['q'])[:400])}\n\n{body}")
    await send_next_quiz_question(qmsg.message, uid)


# ---------- main ----------

def main():
    token = os.environ.get("BOT_TOKEN") or CFG.get("bot_token") or ""
    if not token or token.startswith("PUT_"):
        raise SystemExit("حط توكن البوت في config.json أو في متغير البيئة BOT_TOKEN")
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("quiz", cmd_quiz))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("reload", cmd_reload))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.VOICE & ~filters.COMMAND, on_voice))
    app.add_handler(MessageHandler(filters.PHOTO & ~filters.COMMAND, on_photo))
    app.add_handler(MessageHandler(filters.Document.ALL & ~filters.COMMAND, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.ALL & ~filters.StatusUpdate.ALL,
                                   _heartbeat), group=100)
    app.add_handler(CallbackQueryHandler(_heartbeat), group=100)
    if app.job_queue:
        _now = datetime.now(CAIRO)
        _to_next_hour = 3600 - (_now.minute * 60 + _now.second) + 5
        app.job_queue.run_repeating(exam_reminder_job, interval=3600,
                                    first=_to_next_hour)
        app.job_queue.run_daily(weekly_report_job, time=dtime(19, 0, tzinfo=CAIRO))
        app.job_queue.run_repeating(hf_backup_job, interval=600, first=120)
        log.info("exam reminder job scheduled (9:00 Cairo) + hf backup every 10 min")
    else:
        log.warning("job_queue unavailable - exam reminders off (install job-queue extra)")
    log.info("LUM Nursing bot starting (ai_provider=%s keyed=%s, chunks=%s)",
             llm.get_provider(CFG), llm.available(CFG), len(ENGINE.docs))
    start_health_server()
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
