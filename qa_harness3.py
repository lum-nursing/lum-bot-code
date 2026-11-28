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


sys.exit(asyncio.run(main()))
