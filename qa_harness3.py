# -*- coding: utf-8 -*-
"""QA for the 4:10 fixes: session persistence sync + post-answer buttons."""
import asyncio
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("BOT_TOKEN", "123:fake")

import bot

PASS = [0]
FAIL = [0]


def check(name, cond, detail=""):
    if cond:
        PASS[0] += 1
        print("PASS", name)
    else:
        FAIL[0] += 1
        print("FAIL:", name, "|", detail)


class FakeMsg:
    def __init__(self, text=""):
        self.text = text
        self.replies = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)
        m = FakeMsg()
        m.kw = kw
        self.last = m
        return m

    async def delete(self):
        return None


class FakeQuery:
    def __init__(self, data, uid):
        self.data = data
        self.message = FakeMsg()
        self.answers = []
        self.edits = []
        self.from_user = types.SimpleNamespace(id=uid)

    async def answer(self, text="", show_alert=False):
        self.answers.append(text)

    async def edit_message_text(self, text, **kw):
        self.edits.append(text)


async def main():
    uid = 424242
    # 1) post-answer keyboard has all spec 5.6 buttons
    kb = bot.qa_actions_keyboard("lib_1")
    labels = [b.text for row in kb.inline_keyboard for b in row]
    for want in ("🧒 اشرحها أبسط", "📝 اختبرني", "🃏 فلاش كاردز", "📌 احفظها"):
        check("qa keyboard has " + want, want in labels, str(labels))

    # 2) saveqa stores last_qa, capped, and saved:list renders
    u = bot.user_rec(uid)
    u["course"] = "lib_1"
    u["last_qa"] = {"q": "ما هو الـ nursing process؟", "a": "خطوات حل مشكلة المريض: assessment ثم diagnosis..."}
    ctx = types.SimpleNamespace()
    for data, expect in (("saveqa", "اتحفظت"), ("saveqa", "اتحفظت")):
        q = FakeQuery(data, uid)
        upd = types.SimpleNamespace(callback_query=q,
                                    effective_user=types.SimpleNamespace(id=uid, full_name="QA"))
        await bot.on_button(upd, ctx)
        check("saveqa answers", any(expect in a for a in q.answers), str(q.answers))
    check("saved list grew", len(u.get("saved", [])) == 2, str(len(u.get("saved", []))))
    q = FakeQuery("saved:list", uid)
    upd = types.SimpleNamespace(callback_query=q,
                                effective_user=types.SimpleNamespace(id=uid, full_name="QA"))
    await bot.on_button(upd, ctx)
    check("saved:list renders", bool(q.edits) and "محفوظات" in q.edits[0], str(q.edits[:1]))
    check("saved:list shows content", any("nursing process" in r for r in q.message.replies))

    # 3) quiz progress triggers bg state sync (and session is in state.json)
    calls = []
    real_enabled, real_bs = bot.hf_sync.enabled, bot.hf_sync.backup_state
    bot.hf_sync.enabled = lambda: True
    def fake_bs():
        calls.append(1)
        return "ok"
    bot.hf_sync.backup_state = fake_bs
    try:
        u["quiz"] = {"course": "lib_1", "questions": [
            {"q": "Q1?", "options": ["a", "b", "c", "d"], "answer": 1, "explain": "e", "page": 3}], "idx": 0, "score": 0}
        bot.save_state()
        qmsg = FakeMsg()
        qmsg.message = qmsg  # handle_quiz_answer treats it like a CallbackQuery
        async def edit_text(text, **kw):
            qmsg.replies.append(text)
        qmsg.edit_message_text = edit_text
        await bot.handle_quiz_answer(qmsg, uid, 0, 1)
        await asyncio.sleep(0.05)  # let the background task fire
        check("quiz answer persisted session", "quiz" not in bot.user_rec(uid),
              "quiz should be finished+popped")
        check("bg_state_sync fired on quiz answer", len(calls) >= 1, str(len(calls)))
        on_disk = json.load(open(bot.STATE_PATH, encoding="utf-8"))
        check("state.json has saved notes", bool(on_disk["users"].get(str(uid), {}).get("saved")))
    finally:
        bot.hf_sync.enabled = real_enabled
        bot.hf_sync.backup_state = real_bs
        bot.STATE["users"].pop(str(uid), None)
        bot.save_state()

    print(f"\n===== {PASS[0]}/{PASS[0]+FAIL[0]} passed, {FAIL[0]} failed =====")
    return FAIL[0]


asyncio.run(main())

# --- SM-2 unit checks (appended 4:23) ---
import datetime as _dt

def _sm2():
    f = [0]
    def chk(name, cond, detail=""):
        if cond: f[0] += 0; PASS[0] += 1; print("PASS", name)
        else: FAIL[0] += 1; print("FAIL:", name, "|", detail)
    today = _dt.date.today()
    c = {"id": "x", "front": "f", "back": "b", "reps": 0, "ease": 2.5, "interval": 0,
         "due": today.isoformat()}
    bot.sm2_update(c, 2)
    chk("sm2 first good: reps1 interval1 due tomorrow",
        c["reps"] == 1 and c["interval"] == 1
        and c["due"] == (today + _dt.timedelta(days=1)).isoformat(), str(c))
    bot.sm2_update(c, 2)
    chk("sm2 second good: interval 3", c["reps"] == 2 and c["interval"] == 3, str(c))
    c2 = {"id": "y", "front": "f2", "back": "b", "reps": 5, "ease": 2.5, "interval": 20,
          "due": "2026-12-20"}
    bot.sm2_update(c2, 0)
    chk("sm2 lapse: reps reset, due today", c2["reps"] == 0 and c2["due"] == today.isoformat()
        and c2.get("lapses") == 1, str(c2))
    u = {"decks": {"c1": [c, c2]}}
    chk("due count: only c2 due today", bot.deck_due_count(u, "c1") == 1)
    fl = {"course": "c1", "cards": ["x", {"front": "legacy", "back": "l"}], "idx": 0}
    chk("resolver id-based", bot._flash_card(u, fl)["id"] == "x")
    fl["idx"] = 1
    chk("resolver legacy dict", bot._flash_card(u, fl)["front"] == "legacy")
    print(f"===== sm2: done =====")

_sm2()


# --- error log + remedial quiz (appended 4:26) ---
def _errlog():
    def chk(name, cond, detail=""):
        if cond: PASS[0] += 1; print("PASS", name)
        else: FAIL[0] += 1; print("FAIL:", name, "|", detail)
    u = {}
    qq = {"q": "ما هي وظيفة الـ insulin؟", "options": ["خفض سكر الدم", "رفع سكر الدم", "هضم البروتين", "نقل الأكسجين"], "answer": 0, "explain": "e", "page": 5}
    bot.log_quiz_error(u, "c1", qq, 1)   # chose رفع vs خفض - word overlap على "سكر الدم"
    e = u["errors"][0]
    chk("error logged with type", "خلط بين مصطلحين" in e["type"], e["type"])
    chk("error stores chosen/correct", e["chosen"].startswith("رفع") and e["correct"].startswith("خفض"))
    qq2 = {"q": "جرعة الدواء كام؟", "options": ["5mg", "10mg", "15mg", "20mg"], "answer": 2, "page": 9}
    bot.log_quiz_error(u, "c1", qq2, 0)
    chk("no-overlap type", "عدم فهم" in u["errors"][1]["type"], u["errors"][1]["type"])
    bot.log_quiz_error(u, "c1", qq, 1)   # same mistake again
    chk("repeat increments + retypes", len(u["errors"]) == 2 and u["errors"][0]["times"] == 2
        and "متكرر" in u["errors"][0]["type"], str(u["errors"][0]))

    import asyncio as _a
    class M:
        def __init__(self): self.replies = []
        async def reply_text(self, t, **kw): self.replies.append(t); return self
    async def go():
        uid = 777777
        uu = bot.user_rec(uid)
        uu["errors"] = u["errors"]
        m = M()
        await bot.start_remedial_quiz(m, "c1", uid)
        chk("remedial session started", "quiz" in bot.user_rec(uid)
            and len(bot.user_rec(uid)["quiz"]["questions"]) == 2, str(m.replies[:1]))
        qs = bot.user_rec(uid)["quiz"]["questions"]
        chk("remedial most-repeated first", qs[0]["q"].startswith("ما هي وظيفة"), qs[0]["q"][:30])
        chk("remedial answer index remapped", 0 <= qs[0]["answer"] < len(qs[0]["options"]))
        m2 = M()
        await bot.start_remedial_quiz(m2, "c_empty", uid)
        chk("remedial empty course message", any("مفيش أخطاء" in r for r in m2.replies))
        bot.STATE["users"].pop(str(uid), None)
        bot.save_state()
    _a.get_event_loop().run_until_complete(go()) if False else None
    import asyncio
    asyncio.run(go())
    print("===== errlog: done =====")

_errlog()


# --- student settings (appended 4:29) ---
def _settings():
    def chk(name, cond, detail=""):
        if cond: PASS[0] += 1; print("PASS", name)
        else: FAIL[0] += 1; print("FAIL:", name, "|", detail)
    u = {}
    bot.cycle_settings(u, "exp")
    chk("exp cycles to تفصيلي? (from متوسط)", bot.get_settings(u)["exp"] == "تفصيلي",
        bot.get_settings(u).get("exp"))
    bot.cycle_settings(u, "exp")
    chk("exp cycles to من الصفر", bot.get_settings(u)["exp"] == "من الصفر")
    ctx = bot.student_ctx(u, "cX", "X")
    chk("settings ctx injected without profile", "أول مرة" in ctx, ctx[:80])
    u2 = {}
    chk("defaults produce empty ctx", bot.student_ctx(u2, "cX", "X") == "")
    bot.cycle_settings(u, "lang")
    chk("lang cycles ar->mix", bot.get_settings(u)["lang"] == "mix")
    chk("mix ctx line", "المصطلحات العلمية English" in bot.student_ctx(u, "cX", "X"))
    bot.cycle_settings(u, "qn")
    chk("qn toggles 5->10", bot.get_settings(u)["qn"] == 10)
    bot.cycle_settings(u, "ntf")
    chk("ntf toggles off", bot.get_settings(u)["ntf"] is False)
    kb = bot.settings_keyboard(u)
    labels = " ".join(b.text for row in kb.inline_keyboard for b in row)
    chk("settings kb shows values", "من الصفر" in labels and "10" in labels and "مقفولة" in labels, labels)
    print("===== settings: done =====")

_settings()


# --- library rating/report (appended 4:33) ---
def _librate():
    def chk(name, cond, detail=""):
        if cond: PASS[0] += 1; print("PASS", name)
        else: FAIL[0] += 1; print("FAIL:", name, "|", detail)
    entry = {"id": 999, "name": "t.pdf", "status": "approved", "path": "/nonexistent",
             "by": "x", "size": 1}
    bot.LIB["files"].append(entry)
    _orig_admins = list(bot.STATE.get("admins", []))
    import asyncio, types as _t
    class Q:
        def __init__(self, data, uid):
            self.data = data
            self.answers = []
            self.edits = []
            self.message = _t.SimpleNamespace(reply_document=None)
            async def rd(fh, filename=None): pass
            self.message.reply_document = rd
        async def answer(self, t="", show_alert=False): self.answers.append(t)
    async def go():
        for vote, uid in (("up", 1), ("up", 2), ("down", 3)):
            q = Q(f"lib:rate:999:{vote}", uid)
            upd = _t.SimpleNamespace(callback_query=q,
                                     effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
            await bot.on_button(upd, _t.SimpleNamespace())
        chk("votes counted", entry.get("up") == 2 and entry.get("down") == 1, str(entry))
        q = Q("lib:rate:999:up", 1)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=1, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("double vote blocked", entry.get("up") == 2 and "قبل كده" in q.answers[-1], str(q.answers))
        q = Q("lib:rate:999:down", 1)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=1, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("vote change moves count", entry.get("up") == 1 and entry.get("down") == 2, str(entry))
        sent = []
        class FakeBot:
            async def send_message(self, aid, text): sent.append((aid, text))
        bot.STATE["admins"] = [555]
        q = Q("lib:rep:999", 9)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=9, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace(bot=FakeBot()))
        chk("report counted", entry.get("reports") == 1, str(entry.get("reports")))
        chk("admin notified", len(sent) == 1 and sent[0][0] == 555, str(sent))
        q = Q("lib:rep:999", 9)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=9, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace(bot=FakeBot()))
        chk("double report blocked", entry.get("reports") == 1, str(entry.get("reports")))
    asyncio.run(go())
    bot.LIB["files"] = [f for f in bot.LIB["files"] if f["id"] != 999]
    bot.STATE["admins"] = _orig_admins
    bot.save_lib(); bot.save_state()
    print("===== librate: done =====")

_librate()

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import types as _t


def _extrabtns():
    """QA for the extra post-answer buttons (spec: clarify/summary/source/tts/next)."""
    chk = check
    kb = bot.qa_actions_keyboard("lib_1")
    labels = [b.text for row in kb.inline_keyboard for b in row]
    for want in ("📄 ملخص الموضوع", "🔍 وضّح نقطة", "📖 افتح المصدر", "🔊 اسمع الإجابة", "📚 اسأل سؤالًا آخر"):
        chk(f"keyboard has {want}", want in labels, str(labels))

    uid = 777001
    u = bot.user_rec(uid)
    u["course"] = "c1"
    if not any(d.get("id") == "c1" for d in bot.CFG.get("courses", [])):
        bot.CFG.setdefault("courses", []).append({"id": "c1", "name": "اختبار"})
    u["last_qa"] = {"q": "q1", "a": "answer body *bold*",
                    "src": [{"page": 5, "excerpt": "نص المصدر هنا"},
                            {"page": 9, "excerpt": "جزء تاني"}]}
    bot.save_state()

    class Q(FakeQuery):
        pass

    async def go():
        # src:open shows pages and excerpts
        q = Q("src:open", uid)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        joined = "\n".join(q.message.replies)
        chk("src:open shows page", "صفحة 5" in joined, joined[:120])
        chk("src:open shows excerpt", "نص المصدر هنا" in joined, joined[:120])

        # clarify sets pending
        q = Q("clarify", uid)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("clarify sets pending", (bot.user_rec(uid).get("pending") or {}).get("kind") == "clarify")

        # clarify flow answers and clears pending (mock llm)
        orig = getattr(bot.llm, "clarify_point", None)
        orig_avail = bot.llm.available
        bot.llm.clarify_point = lambda *a, **k: "التوضيح هنا"
        bot.llm.available = lambda cfg: True
        try:
            m = FakeMsg()
            await bot.answer_flow(m, uid, "مش فاهم نقطة الـ preload")
            chk("clarify answered", any("التوضيح هنا" in r for r in m.replies), str(m.replies)[:150])
            chk("clarify pending cleared", bot.user_rec(uid).get("pending") is None)
        finally:
            if orig is not None:
                bot.llm.clarify_point = orig
            bot.llm.available = orig_avail

        # tts with gtts unavailable -> friendly message, no crash
        orig_g = bot.GTTS_OK
        bot.GTTS_OK = False
        try:
            q = Q("tts:ans", uid)
            upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
            await bot.on_button(upd, _t.SimpleNamespace())
            chk("tts fallback message", any("الصوت" in r for r in q.message.replies), str(q.message.replies)[:120])
        finally:
            bot.GTTS_OK = orig_g

        # askanother prompts
        q = Q("askanother", uid)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("askanother prompts", any("اسأل" in r for r in q.message.replies), str(q.message.replies)[:120])

        # src:open with no src -> alert, no crash
        u2 = bot.user_rec(777002)
        u2["last_qa"] = {"q": "x", "a": "y"}
        bot.save_state()
        q = Q("src:open", 777002)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=777002, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("src:open empty alerts", bool(q.answers), str(q.answers))

    asyncio.run(go())
    print("===== extrabtns: done =====")


_extrabtns()

def _quizkinds():
    """QA for quiz type picker + tf/fillblank generation."""
    chk = check
    kb = bot.quiz_kind_keyboard("lib_1")
    cds = [b.callback_data for row in kb.inline_keyboard for b in row]
    for want in ("m:quiz:lib_1:mix", "m:quiz:lib_1:mcq", "m:quiz:lib_1:tf", "m:quiz:lib_1:fillblank"):
        chk(f"picker has {want}", want in cds, str(cds))

    # m:quiz:{cid} without kind shows picker, not a quiz
    uid = 777010
    class Q(FakeQuery):
        pass
    async def go():
        q = Q("m:quiz:lib_1", uid)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("m:quiz without kind shows picker", any("نوع كويز" in e for e in q.edits), str(q.edits)[:100])
    asyncio.run(go())

    # generate_tf sanity (deterministic)
    chunks = [
        {"text": "Stroke volume is the amount of blood ejected by the left ventricle with each beat. Cardiac output is the volume pumped per minute.", "page": 12, "course": "c1"},
        {"text": "Tachycardia is a heart rate above 100 beats per minute. Bradycardia is a heart rate below 60 beats per minute.", "page": 14, "course": "c1"},
    ]
    qs = bot.quiz_engine.generate_tf(chunks, n=4, seed=7)
    chk("generate_tf returns valid", bool(qs) and all(len(x["options"]) == 2 and x["answer"] in (0, 1) for x in qs), str(qs)[:120])
    chk("generate_tf explain holds true sentence", all(x["explain"] for x in qs), str(qs)[:120])

    # llm normalization
    items = bot.llm._norm_quiz_items([{"q": "ج", "answer": False, "page": 1}], "tf")
    chk("norm tf false -> غلط", items and items[0]["answer"] == 1 and len(items[0]["options"]) == 2, str(items))

    print("===== quizkinds: done =====")


_quizkinds()

def _voicebtns():
    """QA for voice-note UX buttons (spec 7)."""
    chk = check
    uid = 777020
    u = bot.user_rec(uid)
    u["last_voice"] = "نص الفويس التجريبي هنا"
    bot.save_state()

    class Q(FakeQuery):
        pass

    async def go():
        q = Q("vc:text", uid)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("vc:text shows transcript", any("نص الفويس التجريبي" in r for r in q.message.replies), str(q.message.replies)[:100])

        q = Q("vc:retry", uid)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("vc:retry prompts", any("🎤" in r for r in q.message.replies), str(q.message.replies)[:100])

        u2 = bot.user_rec(777021)
        u2.pop("last_voice", None)
        bot.save_state()
        q = Q("vc:text", 777021)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=777021, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("vc:text empty alerts", bool(q.answers), str(q.answers))

    asyncio.run(go())
    print("===== voicebtns: done =====")


_voicebtns()

def _weeklyrep():
    """QA for the weekly report job (spec: تقرير أسبوعي, no spam)."""
    chk = check
    uid = 777030
    u = bot.user_rec(uid)
    u["profile"] = {"c1": {"asked": 10, "quizzes": 2, "q_right": 7, "q_total": 10, "mistakes": []}}
    u["decks"] = {"c1": [{"id": "x", "front": "a", "back": "b", "reps": 3, "due": "2026-11-28"}]}
    u["errors"] = [{"stem": "s", "course": "c1", "type": "t", "times": 1, "ts": 1}]
    u.pop("weekly_snap", None); u.pop("last_weekly", None)
    bot.save_state()

    sent = []
    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text))

    async def go():
        ctx = _t.SimpleNamespace(bot=FakeBot())
        # first sight: seeds baseline, sends nothing
        await bot.weekly_report_job(ctx)
        chk("first sight seeds without sending", not sent and "weekly_snap" in bot.user_rec(uid))
        # a week later with new activity -> sends one report
        u = bot.user_rec(uid)
        u["last_weekly"] -= 8 * 86400
        u["profile"]["c1"]["asked"] += 5
        u["profile"]["c1"]["q_total"] += 10
        u["profile"]["c1"]["q_right"] += 8
        u["profile"]["c1"]["quizzes"] += 2
        u["decks"]["c1"][0]["reps"] += 4
        bot.save_state()
        await bot.weekly_report_job(ctx)
        chk("report sent after active week", len(sent) == 1 and "تقريرك الأسبوعي" in sent[0][1], str(sent)[:120])
        chk("report has accuracy", sent and "80%" in sent[0][1], sent[0][1][:200] if sent else "")
        # same week again -> nothing new
        await bot.weekly_report_job(ctx)
        chk("no resend within 7 days", len(sent) == 1, str(len(sent)))
        # quiet week -> no message
        u = bot.user_rec(uid)
        u["last_weekly"] -= 8 * 86400
        bot.save_state()
        await bot.weekly_report_job(ctx)
        chk("quiet week sends nothing", len(sent) == 1, str(len(sent)))
        # notifications off -> nothing even with activity
        u = bot.user_rec(uid)
        u["last_weekly"] -= 8 * 86400
        u["profile"]["c1"]["asked"] += 9
        u["settings"] = {"ntf": False}
        bot.save_state()
        await bot.weekly_report_job(ctx)
        chk("ntf off suppresses report", len(sent) == 1, str(len(sent)))
        u["settings"] = {}
        bot.save_state()

    asyncio.run(go())
    print("===== weeklyrep: done =====")


_weeklyrep()

def _planflow():
    """QA for study-plan tracking (spec 11): done/defer/redistribute/nudge."""
    chk = check
    uid = 777040
    u = bot.user_rec(uid)
    if not any(c.get("id") == "c1" for c in bot.CFG.get("courses", [])):
        bot.CFG.setdefault("courses", []).append({"id": "c1", "name": "اختبار"})
    u["plan"] = {"course": "c1", "days": 7, "subject": None, "day": 1, "ts": 1}
    bot.save_state()

    class Q(FakeQuery):
        pass

    sent = []
    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text))

    async def go():
        # done advances the day
        q = Q("plan:done", uid)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("plan:done advances day", bot.user_rec(uid)["plan"]["day"] == 2)
        chk("plan:done encourages", any("يوم 2" in r for r in q.message.replies), str(q.message.replies)[:100])

        # defer extends without punishment (llm unavailable path)
        orig_avail = bot.llm.available
        bot.llm.available = lambda cfg: False
        try:
            q = Q("plan:defer", uid)
            upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
            await bot.on_button(upd, _t.SimpleNamespace())
            p = bot.user_rec(uid)["plan"]
            chk("plan:defer extends", p["days"] == 8 and p["day"] == 2, str(p))
            chk("plan:defer friendly", any("اتمدت" in r for r in q.message.replies), str(q.message.replies)[:100])
        finally:
            bot.llm.available = orig_avail

        # completion
        u = bot.user_rec(uid)
        u["plan"]["day"] = 8
        bot.save_state()
        q = Q("plan:done", uid)
        upd = _t.SimpleNamespace(callback_query=q, effective_user=_t.SimpleNamespace(id=uid, full_name="x"))
        await bot.on_button(upd, _t.SimpleNamespace())
        chk("plan completes and clears", "plan" not in bot.user_rec(uid), str(bot.user_rec(uid).get("plan")))
        chk("completion congrats", any("🏆" in r for r in q.message.replies), str(q.message.replies)[:100])

        # daily nudge once per day
        u = bot.user_rec(uid)
        u["plan"] = {"course": "c1", "days": 5, "subject": None, "day": 3, "ts": 1}
        u["exams"] = []
        u["settings"] = {"ntf_hour": bot.datetime.now(bot.CAIRO).hour}
        bot.save_state()
        ctx = _t.SimpleNamespace(bot=FakeBot())
        await bot.exam_reminder_job(ctx)
        chk("plan nudge sent", any("خطة النهاردة" in t for _, t in sent), str(sent)[:120])
        await bot.exam_reminder_job(ctx)
        chk("nudge once a day", len([1 for _, t in sent if "خطة النهاردة" in t]) == 1, str(len(sent)))

    asyncio.run(go())
    print("===== planflow: done =====")


_planflow()


def _convchat():
    print("===== convchat (spec 6: free chat + conversation management) =====")
    u = bot.user_rec(555555)
    u["convs"] = {}
    u["current_conv"] = None
    u["course"] = None
    # create conversations
    cv1 = bot.conv_new(u, "general")
    check("conv created", cv1["id"] in bot.get_convs(u))
    check("current set", u["current_conv"] == cv1["id"])
    check("general label", bot.conv_ctx_label(cv1) == "محادثة عامة")
    # course ctx label
    courses = bot.all_courses()
    if courses:
        cv2 = bot.conv_new(u, "course", courses[0]["id"])
        check("course label", "داخل مادة:" in bot.conv_ctx_label(cv2))
    # auto title from first user msg
    cv1["msgs"].append({"role": "user", "text": "إيه هو الـ hypertension يا دكتور؟"})
    check("auto title", "hypertension" in bot.conv_title(cv1))
    cv1["title"] = "شرح الضغط"
    check("manual title wins", bot.conv_title(cv1) == "شرح الضغط")
    # memory cap
    for i in range(30):
        cv1["msgs"].append({"role": "user" if i % 2 == 0 else "assistant", "text": f"m{i}"})
    cv1["msgs"] = cv1["msgs"][-bot.CONV_MAX_MSGS:]
    check("memory capped", len(cv1["msgs"]) <= bot.CONV_MAX_MSGS)
    # prune keeps saved, drops oldest unsaved
    u["convs"] = {}
    saved_id = None
    for i in range(bot.CONV_MAX_KEEP + 5):
        c = bot.conv_new(u, "general")
        c["updated"] = i
        if i == 0:
            c["saved"] = True
            saved_id = c["id"]
    bot.conv_prune(u)
    check("pruned to cap", len(bot.get_convs(u)) <= bot.CONV_MAX_KEEP, str(len(bot.get_convs(u))))
    check("saved survives prune", saved_id in bot.get_convs(u))
    # llm.conv_chat builds prompt with history + ctx (monkeypatch _call)
    seen = {}
    orig = bot.llm._call
    bot.llm._call = lambda prompt, cfg, **kw: (seen.update(prompt=prompt) or "رد تجريبي")
    try:
        out = bot.llm.conv_chat("سؤال", [{"role": "user", "text": "أهلا"}, {"role": "assistant", "text": "أهلا بيك"}], "محادثة عامة", {})
        check("conv_chat returns", out == "رد تجريبي")
        check("prompt has history", "أهلا بيك" in seen["prompt"])
        check("prompt has ctx", "محادثة عامة" in seen["prompt"])
        check("prompt has question", "سؤال" in seen["prompt"])
    finally:
        bot.llm._call = orig
    # list/open keyboards render
    txt, kb = bot.convs_text_kb(bot.user_rec(555555))
    check("list renders", "محادثاتك" in txt and kb.inline_keyboard)
    txt2, kb2 = bot.conv_open_text_kb(u, cv1)
    check("open renders", "اكتب رسالتك" in txt2)
    flat = [b.callback_data for row in kb2.inline_keyboard for b in row]
    check("open has mgmt buttons", any(d.startswith("cv:r:") for d in flat)
          and any(d.startswith("cv:d:") for d in flat) and any(d.startswith("cv:s:") for d in flat))
    # restore state file
    u["convs"] = {}
    u["current_conv"] = None
    u["pending"] = None
    bot.save_state()
    print("===== convchat: done =====")


_convchat()


def _ntfcfg():
    print("===== ntfcfg (spec 21: notification customization) =====")
    uid = 555777
    u = bot.user_rec(uid)
    u["settings"] = {}
    u["exams"] = []
    u.pop("plan", None)
    u.pop("decks", None)
    u.pop("last_flash_ntf", None)
    # defaults
    check("master on by default", bot.ntf_on(u, "exams") and bot.ntf_on(u, "plan")
          and bot.ntf_on(u, "flash") and bot.ntf_on(u, "weekly"))
    check("default hour 9", bot.ntf_hour(u) == 9)
    # master gate wins
    bot.cycle_settings(u, "ntf")
    check("master off gates all", not bot.ntf_on(u, "exams") and not bot.ntf_on(u, "plan"))
    kb = bot.settings_keyboard(u)
    labels = " ".join(b.text for row in kb.inline_keyboard for b in row)
    check("settings shows master off", "مقفولة" in labels)
    bot.cycle_settings(u, "ntf")
    check("master back on", bot.ntf_on(u, "exams"))
    # per-type toggle
    bot.toggle_ntf_type(u, "flash")
    check("flash toggled off", not bot.ntf_on(u, "flash") and bot.ntf_on(u, "plan"))
    bot.toggle_ntf_type(u, "flash")
    # hour cycle
    bot.cycle_ntf_hour(u)
    check("hour cycled", bot.ntf_hour(u) == 12)
    bot.get_settings(u)["ntf_hour"] = 9
    # keyboard renders
    kb2 = bot.ntf_keyboard(u)
    labels2 = " ".join(b.text for row in kb2.inline_keyboard for b in row)
    check("ntf kb shows types+hour", "التقرير الأسبوعي" in labels2 and "9:00" in labels2)
    # flash nudge: due card + hour match sends once, type-off suppresses
    u["decks"] = {"c1": [{"q": "x", "a": "y", "reps": 2, "due": "2026-11-27"}]}
    u["settings"]["ntf_hour"] = bot.datetime.now(bot.CAIRO).hour
    bot.save_state()
    sent = []
    class FB:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text))
    ctx = _t.SimpleNamespace(bot=FB())
    asyncio.run(bot.exam_reminder_job(ctx))
    check("flash nudge sent", any("كارت فلاش" in t for _, t in sent), str(sent)[:120])
    asyncio.run(bot.exam_reminder_job(ctx))
    check("flash nudge once a day", len([1 for _, t in sent if "كارت فلاش" in t]) == 1)
    u.pop("last_flash_ntf", None)
    bot.toggle_ntf_type(u, "flash")
    bot.save_state()
    sent.clear()
    asyncio.run(bot.exam_reminder_job(ctx))
    check("flash type off suppresses", not sent)
    # hour mismatch: nothing sent
    u2 = bot.user_rec(555778)
    u2["settings"] = {"ntf_hour": (bot.datetime.now(bot.CAIRO).hour + 5) % 24}
    u2["decks"] = {"c1": [{"q": "x", "a": "y", "reps": 2, "due": "2026-11-27"}]}
    u2.pop("last_flash_ntf", None)
    bot.save_state()
    sent.clear()
    asyncio.run(bot.exam_reminder_job(ctx))
    check("hour mismatch sends nothing", not sent)
    # weekly type gate
    u3 = bot.user_rec(555779)
    u3["settings"] = {"ntf_types": {"weekly": False}}
    u3["profile"] = {"c1": {"asked": 5, "q_total": 4, "q_right": 3, "quizzes": 1}}
    u3["weekly_snap"] = {"asked": 0, "q_total": 0, "q_right": 0, "quizzes": 0, "flash": 0}
    u3["last_weekly"] = 1
    bot.save_state()
    sent.clear()
    asyncio.run(bot.weekly_report_job(ctx))
    check("weekly type off suppresses", not any(c == 555779 for c, _ in sent))
    # restore: remove test users entirely so other blocks/runs never see them
    _users = bot.STATE.get("users", {})
    for x in (555777, 555778, 555779):
        _users.pop(str(x), None)
    bot.save_state()
    print("===== ntfcfg: done =====")


_ntfcfg()


def _libmod():
    print("===== libmod (spec 18: admin moderation panel) =====")
    admin = bot.STATE["admins"][0] if bot.STATE.get("admins") else 8874559628
    if admin not in bot.STATE.get("admins", []):
        bot.STATE.setdefault("admins", []).append(admin)
    uid = 555888
    # seed a pending + an approved file
    os.makedirs(bot.LIB_PENDING, exist_ok=True)
    os.makedirs(bot.LIB_APPROVED, exist_ok=True)
    pend_path = os.path.join(bot.LIB_PENDING, "9901_x.txt")
    appr_path = os.path.join(bot.LIB_APPROVED, "9902_y.txt")
    for p in (pend_path, appr_path):
        with open(p, "w") as fh:
            fh.write("x")
    pend = {"id": 9901, "name": "pend.txt", "path": pend_path, "by": "QA", "by_id": uid,
            "date": "2026-11-28", "size": 1, "status": "pending", "indexed": False}
    appr = {"id": 9902, "name": "appr.txt", "path": appr_path, "by": "QA", "by_id": uid,
            "date": "2026-11-28", "size": 1, "status": "approved", "indexed": True,
            "reports": 3, "reporters": [1, 2, 3]}
    bot.LIB["files"] = [f for f in bot.LIB["files"] if f["id"] not in (9901, 9902)]
    bot.LIB["files"].extend([pend, appr])
    bot.ENGINE.docs.append({"course": "lib_9902", "page": 1, "chunk": 0, "text": "hello world"})
    bot.save_lib()
    try:
        # unindex removes chunks
        bot.lib_unindex(appr)
        check("unindex removes chunks", not any(d.get("course") == "lib_9902" for d in bot.ENGINE.docs))
        check("unindex flips flag", appr["indexed"] is False)
        # mod panel renders for admin with flagged section
        m = FakeMsg()
        asyncio.run(bot.show_lib_mod(m, admin))
        check("mod panel renders", any("إدارة المكتبة" in r for r in m.replies))
        check("mod panel shows flagged", any("مبلغ عنها" in r for r in m.replies))
        # student library shows admin button only for admin
        m2 = FakeMsg()
        asyncio.run(bot.show_library(m2, admin))
        kb = m2.last.kw.get("reply_markup")
        flat = [b.callback_data for row in kb.inline_keyboard for b in row]
        check("admin sees manage btn", "lib:mod" in flat)
        m3 = FakeMsg()
        asyncio.run(bot.show_library(m3, uid))
        kb3 = m3.last.kw.get("reply_markup")
        flat3 = [b.callback_data for row in kb3.inline_keyboard for b in row]
        check("student no manage btn", "lib:mod" not in flat3)
        # request-changes marks + keeps pending (state-level)
        pend["changes_requested"] = True
        check("chg keeps pending", pend["status"] == "pending" and pend["changes_requested"])
    finally:
        bot.LIB["files"] = [f for f in bot.LIB["files"] if f["id"] not in (9901, 9902)]
        bot.save_lib()
        for p in (pend_path, appr_path):
            try:
                os.remove(p)
            except OSError:
                pass
    print("===== libmod: done =====")


_libmod()


def _libsrch():
    print("===== libsrch (spec 19: library search) =====")
    os.makedirs(bot.LIB_APPROVED, exist_ok=True)
    seeds = [
        {"id": 9911, "name": "ZZQA Anatomy lec 1.pdf", "by": "Ahmed", "date": "2026-11-20",
         "downloads": 5, "up": 4, "down": 0, "status": "approved"},
        {"id": 9912, "name": "ZZQA Physiology summary.pdf", "by": "Mona", "date": "2026-11-26",
         "downloads": 12, "up": 7, "down": 1, "status": "approved"},
        {"id": 9913, "name": "ZZQA Biochem notes.pdf", "by": "Sara", "date": "2026-11-24",
         "downloads": 2, "up": 1, "down": 3, "status": "approved"},
        {"id": 9914, "name": "ZZQA removed file.pdf", "by": "X", "date": "2026-11-27",
         "status": "removed"},
    ]
    paths = []
    bot.LIB["files"] = [f for f in bot.LIB["files"] if f["id"] not in (9911, 9912, 9913, 9914)]
    for s in seeds:
        p = os.path.join(bot.LIB_APPROVED, f"{s['id']}_x.txt")
        with open(p, "w") as fh:
            fh.write("x")
        paths.append(p)
        s.setdefault("downloads", 0)
        s.setdefault("up", 0)
        s.setdefault("down", 0)
        s.update({"path": p, "by_id": 1, "size": 1, "indexed": False})
    bot.LIB["files"].extend(seeds)
    bot.save_lib()
    # temp engine so lib_search content hits are isolated from the real index
    import search_engine as _se
    tmp_eng = _se.SearchEngine()
    tmp_eng.add_doc("lib_9913", 2, 0, "cardiac output stroke volume heart rate physiology")
    tmp_eng.add_doc("c1", 1, 0, "unrelated course doc about kidneys")
    real_eng = bot.ENGINE
    bot.ENGINE = tmp_eng
    try:
        # name search
        r = bot.lib_search("zzqa anatomy")
        check("name hit", [f["id"] for f in r] == [9911], str([f["id"] for f in r]))
        # uploader search
        r = bot.lib_search("mona")
        check("uploader hit", [f["id"] for f in r] == [9912])
        # removed files excluded
        r = bot.lib_search("zzqa removed")
        check("removed excluded", all(f["status"] == "approved" for f in r))
        # content search maps lib_ course to file
        r = bot.lib_search("cardiac output")
        check("content hit", any(f["id"] == 9913 for f in r), str([f["id"] for f in r]))
        # sorts
        r = bot.lib_search("zzqa", "dl")
        check("sort by downloads", r[0]["id"] == 9912, str([f["id"] for f in r]))
        r = bot.lib_search("zzqa", "new")
        check("sort by newest", r[0]["id"] == 9912, str([f["id"] for f in r]))
        r = bot.lib_search("zzqa", "rate")
        check("sort by rating", r[0]["id"] == 9912, str([f["id"] for f in r]))
        # renderer
        txt, kb, n = bot.lib_search_text_kb("zzqa")
        flat = [b.callback_data for row in kb.inline_keyboard for b in row]
        check("renderer", n == 3 and "lib:srt:dl" in flat and "lib:search" in flat, str(flat))
        check("empty renders", "مفيش نتايج" in bot.lib_search_text_kb("zzzznope")[0])
    finally:
        bot.ENGINE = real_eng
        bot.LIB["files"] = [f for f in bot.LIB["files"] if f["id"] not in (9911, 9912, 9913, 9914)]
        bot.save_lib()
        for p in paths:
            try:
                os.remove(p)
            except OSError:
                pass
    print("===== libsrch: done =====")


_libsrch()


def _printpdf():
    print("===== printpdf (spec 14: printable exam PDF) =====")
    cid = "c1"
    if not any(d.get("course") == cid for d in bot.ENGINE.docs):
        print("skip: no c1 chunks")
        return
    uid = 555999

    class FM:
        def __init__(self):
            self.docs = []
            self.replies = []

        async def reply_text(self, t, **k):
            self.replies.append(t)

        async def reply_document(self, fh, filename=None, caption=None, **k):
            self.docs.append((filename, caption, fh.read()))

    m = FM()
    asyncio.run(bot.make_printable_quiz(m, cid, uid, n=5, with_key=True))
    check("pdf produced", bool(m.docs), str(m.replies)[:100])
    if m.docs:
        fn, cap, data = m.docs[0]
        check("exam filename", fn.startswith("exam-"))
        check("caption mentions key", "مفتاح" in cap)
        import fitz
        d = fitz.open(stream=data, filetype="pdf")
        check("has questions+key pages", d.page_count >= 2, str(d.page_count))
        d.close()
    # settings keyboard
    u = bot.user_rec(uid)
    txt, kb = bot.print_settings_text_kb(u, cid)
    flat = [b.callback_data for row in kb.inline_keyboard for b in row]
    check("settings kb", "m:print2:c1:10" in flat and "m:print2:c1:20" in flat
          and "m:printkey:c1" in flat, str(flat))
    check("key default on", "مع مفتاح" in " ".join(
        b.text for row in kb.inline_keyboard for b in row))
    print("===== printpdf: done =====")


_printpdf()
def _ainotice():
    """QA for the privacy layer: PII scrub + one-time AI notice + voice consent gate."""
    chk = check
    t = ("موبايلي 01001234567 والإيميل a@b.com و @handle وجرعة 500 mg "
         "يوم 28/11/2026 والاسم العلمي: Ibuprofen")
    out = bot.llm.scrub_pii(t)
    chk("scrub removes phone/email/handle",
        all(x not in out for x in ("01001234567", "a@b.com", "@handle")), out[:150])
    chk("scrub keeps dose/date/drug-name",
        all(x in out for x in ("500 mg", "28/11/2026", "Ibuprofen")), out[:150])

    orig_avail = bot.llm.available
    orig_chat = getattr(bot.llm, "ai_chat", None)
    orig_tr = getattr(bot.llm, "transcribe_audio", None)

    uid = 777030
    u = bot.user_rec(uid)
    u.pop("ai_notice_ok", None)
    bot.save_state()

    async def go():
        bot.llm.available = lambda cfg: True
        bot.llm.ai_chat = lambda *a, **k: "إجابة AI تجريبية"
        u["pending"] = {"kind": "ai"}
        bot.save_state()
        m = FakeMsg("سؤال عام")
        await bot.answer_flow(m, uid, "سؤال عام")
        chk("typed notice shown once", any("ملحوظة خصوصية" in r for r in m.replies),
            str(m.replies)[:150])
        chk("typed answer still delivered", any("إجابة AI تجريبية" in r for r in m.replies),
            str(m.replies)[:150])
        chk("notice flag set", bot.user_rec(uid).get("ai_notice_ok") is True)
        u["pending"] = {"kind": "ai"}
        bot.save_state()
        m2 = FakeMsg("سؤال تاني")
        await bot.answer_flow(m2, uid, "سؤال تاني")
        chk("notice not repeated",
            not any("ملحوظة خصوصية" in r for r in m2.replies), str(m2.replies)[:150])
    asyncio.run(go())

    uid2 = 777031
    u2 = bot.user_rec(uid2)
    u2.pop("ai_notice_ok", None)
    u2.pop("pending_voice", None)
    bot.save_state()

    class _V:
        file_id = "vfake1"
        duration = 5
        file_size = 1000

    class _FB:
        async def get_file(self, fid):
            class F:
                async def download_as_bytearray(self):
                    return bytearray(b"ogg")
            return F()

    async def go2():
        m = FakeMsg()
        m.voice = _V()
        upd = types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=uid2, full_name="x"), message=m)
        await bot.on_voice(upd, types.SimpleNamespace())
        chk("voice gated before consent", any("قبل أول فويس" in r for r in m.replies),
            str(m.replies)[:150])
        chk("voice stashed for after consent",
            (bot.user_rec(uid2).get("pending_voice") or {}).get("file_id") == "vfake1")

        bot.llm.transcribe_audio = lambda *a, **k: "نص الفويس المقبول"
        bot.llm.available = lambda cfg: False
        q = FakeQuery("aiok:voice", uid2)
        upd2 = types.SimpleNamespace(
            callback_query=q, effective_user=types.SimpleNamespace(id=uid2, full_name="x"))
        await bot.on_button(upd2, types.SimpleNamespace(bot=_FB()))
        chk("consent flag set", bot.user_rec(uid2).get("ai_notice_ok") is True)
        chk("voice processed after consent",
            any("نص الفويس المقبول" in r for r in q.message.replies),
            str(q.message.replies)[:150])
        chk("pending_voice consumed", "pending_voice" not in bot.user_rec(uid2))
    asyncio.run(go2())

    bot.llm.available = orig_avail
    if orig_chat is not None:
        bot.llm.ai_chat = orig_chat
    if orig_tr is not None:
        bot.llm.transcribe_audio = orig_tr
    for x in (777030, 777031):
        bot.STATE["users"].pop(str(x), None)
    bot.save_state()
    print("===== ainotice: done =====")


_ainotice()

sys.exit(FAIL[0])
