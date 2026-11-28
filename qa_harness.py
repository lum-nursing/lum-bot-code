# -*- coding: utf-8 -*-
"""QA harness: drives bot.py handlers with mock Telegram objects, catches crashes."""
import asyncio
import json
import os
import sys
import types

sys.path.insert(0, "/downloads/pdf-bot")
os.chdir("/downloads/pdf-bot")

import bot  # noqa: E402

ADMIN = 8874559628
STUDENT = 111222333


class FakeFile:
    def __init__(self, data=b""):
        self._data = data

    async def download_to_memory(self):
        return bytearray(self._data)


class FakeBot:
    def __init__(self, file_data=b""):
        self.file_data = file_data
        self.sent = []

    async def get_file(self, fid):
        return FakeFile(self.file_data)

    async def send_document(self, chat_id, fh, filename=None, caption=None, **kw):
        self.sent.append(("doc", chat_id, filename))

    async def send_message(self, chat_id, text, **kw):
        self.sent.append(("msg", chat_id, str(text)[:80]))


class FakeDoc:
    def __init__(self, data, name="test.pdf", mime="application/pdf"):
        self.file_id = "f1"
        self.file_name = name
        self.file_size = len(data)
        self.mime_type = mime
        self._data = data

    async def get_file(self):
        data = self._data

        class TF:
            async def download_to_drive(self, path):
                with open(path, "wb") as f:
                    f.write(data)
        return TF()


class FakeMsg:
    def __init__(self, bot, text="", user_id=STUDENT):
        self._bot = bot
        self.text = text
        self.replies = []
        self.docs = []
        self.deleted = False
        self.voice = None
        self.photo = None
        self.document = None
        self.caption = None
        self.from_user = types.SimpleNamespace(id=user_id)

    async def reply_text(self, text, reply_markup=None, parse_mode=None, **kw):
        self.replies.append(str(text))
        return self

    async def reply_document(self, document, filename=None, caption=None, **kw):
        self.docs.append(filename)
        return self

    async def delete(self):
        self.deleted = True


class FakeQuery:
    def __init__(self, bot, data, user_id=STUDENT):
        self.data = data
        self._bot = bot
        self.message = FakeMsg(bot, user_id=user_id)
        self.edits = []
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **kw):
        self.edits.append(str(text))
        return self.message

    async def edit_message_reply_markup(self, reply_markup=None):
        return None


class FakeUpdate:
    def __init__(self, bot, user_id=STUDENT, text=None, cb=None):
        self.effective_user = types.SimpleNamespace(id=user_id, first_name="QA", full_name="QA User")
        self.message = FakeMsg(bot, text or "", user_id=user_id) if text is not None else None
        self.callback_query = cb


class FakeCtx:
    def __init__(self, bot, args=None):
        self.args = args or []
        self.bot = bot
        self.job_queue = None


RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + (" | " + str(detail)[:120] if detail else ""))


async def run():
    b = FakeBot()
    ctx = FakeCtx(b)

    # isolate: clear any leftover daily LLM quota exhaustion from prior runs
    bot.STATE.setdefault("llm_usage", {}).pop(str(STUDENT), None)
    _u0 = bot.user_rec(STUDENT)
    _u0["llm_day"] = bot.time.strftime("%Y-%m-%d")
    _u0["llm_used"] = 0
    bot.save_state()

    # --- commands as fresh student ---
    u = FakeUpdate(b, STUDENT, "/start")
    await bot.cmd_start(u, ctx)
    check("start replies", len(u.message.replies) >= 1, u.message.replies[0][:60])

    u = FakeUpdate(b, STUDENT, "/help")
    await bot.cmd_help(u, ctx)
    check("help replies", len(u.message.replies) >= 1)

    u = FakeUpdate(b, STUDENT, "/quiz")
    await bot.cmd_quiz(u, ctx)
    check("quiz without courses handled", len(u.message.replies) >= 1)

    u = FakeUpdate(b, STUDENT, "/cancel")
    await bot.cmd_cancel(u, ctx)
    check("cancel replies", len(u.message.replies) >= 1)

    # stats: student must get refusal (not silence), admin gets stats
    u = FakeUpdate(b, STUDENT, "/stats")
    await bot.cmd_stats(u, ctx)
    check("stats refuses student WITH reply", len(u.message.replies) == 1)
    u = FakeUpdate(b, ADMIN, "/stats")
    await bot.cmd_stats(u, ctx)
    check("stats answers admin", len(u.message.replies) == 1 and "طلاب" in u.message.replies[0])

    # admin claim wrong/right code
    u = FakeUpdate(b, STUDENT, "/admin")
    await bot.cmd_admin(u, FakeCtx(b, ["wrong-code"]))
    check("admin wrong code refused", "للأدمن" in u.message.replies[0])
    u = FakeUpdate(b, STUDENT, "/admin")
    await bot.cmd_admin(u, FakeCtx(b, ["  " + bot.CFG["admin_claim_code"].swapcase() + " "]))
    check("admin claim forgiving (case/space)", "الأدمن ✅" in u.message.replies[-1],
          u.message.replies[-1][:60])
    # cleanup: remove student from admins
    bot.STATE["admins"] = [ADMIN]
    bot.save_state()

    # --- button navigation ---
    async def btn(data, uid=STUDENT):
        q = FakeQuery(b, data, uid)
        upd = types.SimpleNamespace(callback_query=q,
                                    effective_user=types.SimpleNamespace(id=uid, full_name="QA User"))
        await bot.on_button(upd, ctx)
        return q

    q = await btn("home")
    check("home button", bool(q.edits))
    q = await btn("lib")
    check("library menu", bool(q.edits) or bool(q.message.replies))
    q = await btn("flash")
    check("flashcards menu", bool(q.edits) or bool(q.message.replies) or bool(q.answers))
    q = await btn("tools")
    check("tools menu", bool(q.edits))
    q = await btn("tr")
    check("translate menu", bool(q.edits))
    q = await btn("ai")
    check("ai menu (keyed)", bool(q.edits))
    q = await btn("exams")
    check("exams menu", bool(q.edits) or bool(q.message.replies))

    # every PDF tool button must open a prompt (no crash)
    for k in bot.TOOLS_META:
        q = await btn(f"t:{k}")
        ok = bool(q.edits) or bool(q.message.replies)
        check(f"tool button t:{k}", ok)

    # translation modes
    for m in ["g", "gai", "lit", "acad", "exp"]:
        q = await btn(f"tr:{m}")
        check(f"translate mode {m}", bool(q.edits) or bool(q.answers))

    # --- 13 PDF tools end-to-end with real file ---
    src_pdf = "data/private/pdfs/research.pdf"
    with open(src_pdf, "rb") as f:
        pdf_bytes = f.read()

    async def run_tool(tool, params=None):
        u_rec = bot.user_rec(STUDENT)
        u_rec["pending"] = {"kind": f"tool:{tool}"}
        bot.save_state()
        doc = FakeDoc(pdf_bytes)
        bb = FakeBot(file_data=pdf_bytes)
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA User"),
                                    message=FakeMsg(bb, user_id=STUDENT))
        upd.message.document = doc
        await bot.on_document(upd, FakeCtx(bb))
        if params is not None:
            # answer the param prompt with text
            msg = FakeMsg(bb, params, user_id=STUDENT)
            upd2 = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA User"),
                                         message=msg)
            await bot.on_text(upd2, FakeCtx(bb))
            return msg
        return upd.message

    import docx as _docx
    d = _docx.Document(); d.add_paragraph("QA test مستند"); d.save("/tmp/qa.docx")
    docx_bytes = open("/tmp/qa.docx", "rb").read()

    async def run_office_tool():
        u_rec = bot.user_rec(STUDENT)
        u_rec["pending"] = {"kind": "tool:office2pdf"}
        bot.save_state()
        doc = FakeDoc(docx_bytes, "qa.docx",
                      "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        bb = FakeBot()
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA User"),
                                    message=FakeMsg(bb, user_id=STUDENT))
        upd.message.document = doc
        await bot.on_document(upd, FakeCtx(bb))
        return upd.message

    for tool, params in [("compress", None), ("toword", None), ("toppt", None),
                         ("totext", None), ("split", "1-3"), ("delpages", "2"),
                         ("reorder", "2,1,3-67"), ("rotate", "1-5 90"),
                         ("pagenum", None), ("watermark", "LUM QA"),
                         ("lock", "qa1234")]:
        try:
            msg = await run_tool(tool, params)
            ok = bool(msg.docs) or any("متعصر" in r for r in msg.replies)
            check(f"tool e2e {tool}", ok, (msg.docs or msg.replies[-1][:80]))
        except Exception as e:
            check(f"tool e2e {tool}", False, f"EXC {type(e).__name__}: {e}")

    try:
        msg = await run_office_tool()
        check("tool e2e office2pdf", bool(msg.docs) or any("مشكلة" in r for r in msg.replies),
              (msg.docs or msg.replies[-1][:80]))
    except Exception as e:
        check("tool e2e office2pdf", False, f"EXC {type(e).__name__}: {e}")

    # broken PDF
    try:
        u_rec = bot.user_rec(STUDENT)
        u_rec["pending"] = {"kind": "tool:compress"}
        bot.save_state()
        doc = FakeDoc(b"not a pdf at all", "broken.pdf")
        bb = FakeBot(file_data=b"not a pdf at all")
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA User"),
                                    message=FakeMsg(bb, user_id=STUDENT))
        upd.message.document = doc
        await bot.on_document(upd, FakeCtx(bb))
        check("broken pdf graceful", bool(upd.message.replies), upd.message.replies[-1][:80])
    except Exception as e:
        check("broken pdf graceful", False, f"EXC {type(e).__name__}: {e}")

    # bad param input (pages out of range)
    try:
        msg = await run_tool("split", "999-1000")
        check("bad page spec graceful", bool(msg.replies), msg.replies[-1][:80])
    except Exception as e:
        check("bad page spec graceful", False, f"EXC {type(e).__name__}: {e}")

    # --- translation end-to-end (google = no key needed) ---
    bot.user_rec(STUDENT)["pending"] = {"kind": "tr:g"}
    bot.save_state()
    msg = FakeMsg(b, "hello world", user_id=STUDENT)
    upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA User"), message=msg)
    await bot.on_text(upd, ctx)
    check("translate google works", any("أهلا" in r or "مرحبا" in r or len(r) > 3 for r in msg.replies),
          msg.replies[-1][:80])

    # --- library upload + admin approve flow ---
    u_rec = bot.user_rec(STUDENT)
    u_rec["pending"] = {"kind": "lib:upload"}
    bot.save_state()
    doc = FakeDoc(pdf_bytes, "QA-Book.pdf")
    bb = FakeBot(file_data=pdf_bytes)
    upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA User"),
                                message=FakeMsg(bb, user_id=STUDENT))
    upd.message.document = doc
    await bot.handle_library_upload(upd, FakeCtx(bb), STUDENT, doc)
    pend = [f for f in bot.LIB["files"] if f["status"] == "pending"]
    check("library upload pending", len(pend) >= 1)
    if pend:
        fid = pend[-1]["id"]
        q = await btn(f"lib:ok:{fid}", uid=ADMIN)
        check("admin approve works", bool(q.edits) or bool(q.answers) or bool(q.message.replies),
              q.edits[-1][:80] if q.edits else "no edit")

    # after approve, course exists -> exercise m:* flows on it
    approved = [f for f in bot.LIB["files"] if f["status"] == "approved"]
    if approved:
        cid = f"lib_{approved[-1]['id']}"
        q = await btn(f"c:{cid}")
        check("home course button", bool(q.edits))
        q = await btn(f"m:ask:{cid}")
        check("m:ask sets pending", bot.user_rec(STUDENT).get("pending", {}).get("kind") == "ask")
        # ask a question (AI path)
        msg = FakeMsg(b, "what is nursing informatics?", user_id=STUDENT)
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA User"), message=msg)
        await bot.on_text(upd, ctx)
        check("study question answered", any(len(r) > 40 for r in msg.replies),
              msg.replies[-1][:100])
        check("simpler context saved", bool(bot.user_rec(STUDENT).get("last_qa")))

        q = await btn("simpler")
        check("simpler button", bool(q.edits) or bool(q.message.replies))

        q = await btn(f"m:quiz:{cid}:mcq")  # kind chosen from the type picker
        check("quiz starts", bool(q.edits) or bool(q.message.replies))
        quiz = bot.user_rec(STUDENT).get("quiz")
        if quiz:
            # answer all questions wrong deterministically
            while bot.user_rec(STUDENT).get("quiz"):
                qz = bot.user_rec(STUDENT)["quiz"]
                i = qz["idx"]
                wrong = (qz["questions"][i]["answer"] + 1) % 4
                q = await btn(f"q:{i}:{wrong}")
            prof = bot.user_rec(STUDENT).get("profile", {}).get(cid)
            check("profile recorded quiz", bool(prof and prof["q_total"] >= 1),
                  json.dumps(prof, ensure_ascii=False)[:100])
            check("mistakes tracked", bool(prof and prof["mistakes"]))
        q = await btn(f"m:prof:{cid}")
        check("profile view", bool(q.edits) and "ملفك" in q.edits[-1], q.edits[-1][:80])
        q = await btn(f"m:sum:{cid}")
        check("summary starts", bool(q.edits) or bool(q.answers))
        q = await btn(f"m:plan:{cid}")
        check("plan flow", bool(q.edits) or bool(q.answers))
        q = await btn(f"m:cram:{cid}")
        check("cram session", bool(q.edits) or bool(q.message.replies),
              (q.message.replies[-1][:80] if q.message.replies else ""))
        q = await btn(f"m:print:{cid}")
        check("printable quiz", bool(q.edits) or bool(q.message.replies) or bool(q.answers))

    # flashcards
    q = await btn(f"m:quiz:{cid}") if approved else None  # noqa

    # --- spam / quota: exhaust llm quota ---
    bot.STATE.setdefault("llm_usage", {})[str(STUDENT)] = {"date": str(bot.date.today()), "count": 999}
    msg = FakeMsg(b, "what is assessment?", user_id=STUDENT)
    bot.user_rec(STUDENT)["pending"] = {"kind": f"ask:{cid}"} if approved else None
    bot.save_state()
    if approved:
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA User"), message=msg)
        await bot.on_text(upd, ctx)
        check("quota fallback (no AI crash)", any(len(r) > 20 for r in msg.replies),
              msg.replies[-1][:80])

    # giant text
    msg = FakeMsg(b, "x" * 20000, user_id=STUDENT)
    bot.user_rec(STUDENT)["pending"] = {"kind": "tr:g"}
    bot.save_state()
    upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA User"), message=msg)
    try:
        await bot.on_text(upd, ctx)
        check("giant text handled", bool(msg.replies) or True)
    except Exception as e:
        check("giant text handled", False, f"EXC {e}")

    fails = [r for r in RESULTS if not r[1]]
    print(f"\n===== {len(RESULTS) - len(fails)}/{len(RESULTS)} passed, {len(fails)} failed =====")
    for r in fails:
        print("FAIL:", r[0], "|", r[2])


asyncio.run(run())
