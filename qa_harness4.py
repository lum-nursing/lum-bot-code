# -*- coding: utf-8 -*-
"""QA for the 17:50 batch: free navigation (back/cancel/home everywhere),
English-subject flashcards, developer branding."""
import asyncio
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("BOT_TOKEN", "123:fake")

import bot
import llm

PASS = [0]
FAIL = [0]


def check(name, cond, detail=""):
    if cond:
        PASS[0] += 1
        print("PASS", name)
    else:
        FAIL[0] += 1
        print("FAIL:", name, "|", detail)


def kb_callbacks(kb):
    return [b.callback_data for row in kb.inline_keyboard for b in row]


def kb_labels(kb):
    return [b.text for row in kb.inline_keyboard for b in row]


class FakeMsg:
    def __init__(self, text=""):
        self.text = text
        self.replies = []
        self.last = None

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
        self.edit_kws = []
        self.from_user = types.SimpleNamespace(id=uid)

    async def answer(self, text="", show_alert=False):
        self.answers.append(text)

    async def edit_message_text(self, text, **kw):
        self.edits.append(text)
        self.edit_kws.append(kw)


def make_update(q, uid):
    return types.SimpleNamespace(
        callback_query=q,
        effective_user=types.SimpleNamespace(id=uid, full_name="QA"))


async def press(data, uid, ctx):
    q = FakeQuery(data, uid)
    await bot.on_button(make_update(q, uid), ctx)
    return q


async def main():
    uid = 515151
    ctx = types.SimpleNamespace()
    u = bot.user_rec(uid)
    cid = "lib_1"

    # ---- 1) every menu keyboard reaches home ----
    for name, kb in (("settings", bot.settings_keyboard(u)),
                     ("ntf", bot.ntf_keyboard(u)),
                     ("tools", bot.tools_keyboard()),
                     ("tr", bot.tr_keyboard()),
                     ("quiz_kind", bot.quiz_kind_keyboard(cid)),
                     ("mode", bot.mode_keyboard(cid)),
                     ("qa_actions", bot.qa_actions_keyboard(cid)),
                     ("plan", bot.plan_keyboard())):
        check(f"{name} kb reaches home", "home" in kb_callbacks(kb),
              str(kb_callbacks(kb)))
    check("ntf kb back to settings", "settings" in kb_callbacks(bot.ntf_keyboard(u)))
    check("quiz_kind back to course", f"c:{cid}" in kb_callbacks(bot.quiz_kind_keyboard(cid)))
    check("quiz kb has quit", "q:quit" in kb_callbacks(
        bot.quiz_options_keyboard(0, ["a", "b", "c", "d"])))

    # conv open view: back to list + home, no /cancel-only escape
    cv = bot.conv_new(u, "general")
    txt, kb = bot.conv_open_text_kb(u, cv)
    check("conv open back to list", "cv:l" in kb_callbacks(kb))
    check("conv open reaches home", "home" in kb_callbacks(kb))
    check("conv open no /cancel hint", "/cancel" not in txt)

    # ---- 2) pending prompts all carry a cancel button ----
    prompt_cases = {
        f"m:ask:{cid}": f"c:{cid}",
        "lib:search": "lib",
        "tr:g": "tr",
        "ex:add": "exams",
        "t:compress": "tools",
        "lib:up": "lib",
    }
    for data, back in prompt_cases.items():
        q = await press(data, uid, ctx)
        kbs = [kw.get("reply_markup") for kw in q.edit_kws if kw.get("reply_markup")]
        cbs = [cb for k in kbs for cb in kb_callbacks(k)]
        check(f"{data} prompt cancel -> {back}", back in cbs, str(cbs))
        check(f"{data} prompt reaches home", "home" in cbs, str(cbs))
        check(f"{data} sets pending", bool(u.get("pending")), str(u.get("pending")))
        u["pending"] = None

    # clarify (reply path, needs a prior answer)
    u["last_qa"] = {"q": "q", "a": "a"}
    q = await press("clarify", uid, ctx)
    kb = q.message.last.kw.get("reply_markup") if q.message.last else None
    check("clarify cancel -> cx", kb and "cx" in kb_callbacks(kb),
          str(kb_callbacks(kb) if kb else None))
    u["pending"] = None

    # conv rename (back to the conversation)
    q = await press(f"cv:r:{cv['id']}", uid, ctx)
    kbs = [kw.get("reply_markup") for kw in q.edit_kws if kw.get("reply_markup")]
    cbs = [cb for k in kbs for cb in kb_callbacks(k)]
    check("rename cancel -> conv", f"cv:o:{cv['id']}" in cbs, str(cbs))
    u["pending"] = None

    # ---- 3) menu callbacks abandon pending state (never trapped) ----
    for data in ("home", "settings", "exams", "tools", "tr", "lib", "ai", f"c:{cid}"):
        u["pending"] = {"kind": "ask"}
        bot.save_state()
        await press(data, uid, ctx)
        check(f"{data} clears pending", not u.get("pending"), str(u.get("pending")))

    # ---- 4) generic cancel cx ----
    u["pending"] = {"kind": "ask"}
    u["pending_voice"] = {"file_id": "abc"}
    q = await press("cx", uid, ctx)
    check("cx clears pending", not u.get("pending"))
    check("cx clears pending_voice", "pending_voice" not in u)
    check("cx confirms", any("اتلغت" in e for e in q.edits), str(q.edits))

    # ---- 5) quit mid-quiz / mid-flash ----
    u["quiz"] = {"course": cid, "questions": [{"q": "Q", "options": ["a"] * 4,
                 "answer": 0}], "idx": 3, "score": 2}
    q = await press("q:quit", uid, ctx)
    check("q:quit pops quiz", "quiz" not in u)
    check("q:quit reports progress", any("2" in e and "3" in e for e in q.edits),
          str(q.edits))

    deck = bot.get_deck(u, cid)
    deck.append({"id": "card1", "front": "F", "back": "B", "page": 1,
                 "reps": 1, "ease": 2.5, "interval": 1, "due": "2099-01-01"})
    u["flash"] = {"course": cid, "cards": ["card1"], "idx": 0, "ratings": [2, 3]}
    q = await press("fc:quit", uid, ctx)
    check("fc:quit pops flash", "flash" not in u)
    check("fc:quit reports count", any("2" in e for e in q.edits), str(q.edits))

    # flash card prompt itself offers quit
    deck2 = bot.get_deck(u, cid)
    u["flash"] = {"course": cid, "cards": ["card1"], "idx": 0, "ratings": []}
    msg = FakeMsg()
    await bot.send_next_flash(msg, uid)
    kb = msg.last.kw.get("reply_markup") if msg.last else None
    check("flash card kb has quit", kb and "fc:quit" in kb_callbacks(kb),
          str(kb_callbacks(kb) if kb else None))
    u.pop("flash", None)

    # ---- 6) English-subject flashcards ----
    check("is_english_course english", bot.is_english_course({"name": "English 1"}))
    check("is_english_course arabic", bot.is_english_course({"name": "انجليزي تمريض"}))
    check("is_english_course other", not bot.is_english_course({"name": "Anatomy"}))
    captured = {}
    real_call = llm._call
    def fake_call(prompt, cfg):
        captured["prompt"] = prompt
        return '[{"front": "What is a noun?", "back": "A naming word. يعني بالبلدي: اسم", "page": 3}]'
    llm._call = fake_call
    try:
        cards = llm.make_flashcards_en([{"page": 3, "text": "A noun is a naming word."}],
                                       "English 1", {}, n=3)
        check("en flashcards parsed", len(cards) == 1 and cards[0]["page"] == 3, str(cards))
        check("en prompt demands English+source+colloquial",
              "English" in captured["prompt"] and "ONLY" in captured["prompt"]
              and "يعني بالبلدي" in captured["prompt"], captured.get("prompt", "")[:80])
        bad = llm._parse_card_items("not json at all")
        check("card parser survives junk", bad == [], str(bad))
    finally:
        llm._call = real_call

    # ---- 7) branding ----
    check("welcome credits developer", "محمد رمضان" in bot.WELCOME)
    check("welcome has username (markdown-escaped)",
          "@M_R_G01" in bot.WELCOME.replace("\\_", "_"),
          bot.WELCOME[-120:])

    # ---- 8) standalone Google translate button (tg 30781215) ----
    home_kb = bot.home_keyboard()
    check("home has standalone translate", "trg" in kb_callbacks(home_kb),
          str(kb_callbacks(home_kb)))
    q = await press("trg", uid, ctx)
    check("trg sets tr:g pending", (u.get("pending") or {}).get("kind") == "tr:g",
          str(u.get("pending")))
    kbs = [kw.get("reply_markup") for kw in q.edit_kws if kw.get("reply_markup")]
    cbs = [cb for k in kbs for cb in kb_callbacks(k)]
    check("trg prompt can cancel", "home" in cbs, str(cbs))
    u["pending"] = None

    # ---- 9) gemini retry layer: one transient failure is absorbed ----
    class R:
        def __init__(self, code, payload=None):
            self.status_code = code
            self._p = payload or {}

        def json(self):
            return self._p

    ok_body = {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]}
    real_post = llm.requests.post
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        return R(429) if calls["n"] == 1 else R(200, ok_body)

    llm.requests.post = flaky
    try:
        out = llm._gemini_call("p", "k", timeout=1)
        check("gemini retry survives one 429", out == "hi", str(out))
        llm.requests.post = lambda *a, **k: R(503)
        try:
            llm._gemini_call("p", "k", timeout=1)
            check("gemini raises when all models down", False, "no raise")
        except RuntimeError:
            check("gemini raises when all models down", True)
    finally:
        llm.requests.post = real_post

    # cleanup
    bot.get_convs(u).clear()
    bot.STATE["users"].pop(str(uid), None)
    bot.save_state()

    print(f"\n===== {PASS[0]}/{PASS[0]+FAIL[0]} passed, {FAIL[0]} failed =====")
    return FAIL[0]


asyncio.run(main())
