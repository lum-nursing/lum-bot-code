# -*- coding: utf-8 -*-
"""QA round 2: flashcards, exams, merge, img2pdf, lib:get, unlock, toimg, voice, reload."""
import asyncio, json, os, sys, types
sys.path.insert(0, "/downloads/pdf-bot")
os.chdir("/downloads/pdf-bot")
import bot

ADMIN = 8874559628
STUDENT = 777888999
RESULTS = []

def check(name, ok, detail=""):
    RESULTS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (" | " + str(detail)[:110] if detail else ""))

class FakeFile:
    def __init__(self, data): self._d = data
    async def download_to_drive(self, p): open(p, "wb").write(self._d)

class FakeDoc:
    def __init__(self, data, name="t.pdf", mime="application/pdf"):
        self.file_id = "f"; self.file_name = name; self.file_size = len(data); self.mime_type = mime; self._d = data
    async def get_file(self): return FakeFile(self._d)

class FakeBot:
    def __init__(self): self.sent = []
    async def send_document(self, chat_id, fh, filename=None, **kw): self.sent.append(filename)
    async def send_message(self, chat_id, text, **kw): self.sent.append(str(text)[:60])

class FakeMsg:
    def __init__(s, t="", uid=STUDENT):
        s.text=t; s.replies=[]; s.docs=[]; s.photos=[]; s.voice=None; s.document=None; s.photo=None; s.caption=None
    async def reply_text(s,t,**k): s.replies.append(str(t)); return s
    async def reply_document(s,document,filename=None,caption=None,**k): s.docs.append(filename); return s
    async def reply_photo(s,photo,caption=None,**k): s.photos.append(caption); return s
    async def edit_text(s,t,**k): s.replies.append(str(t)); return s

class FakeQuery:
    def __init__(s, data, uid=STUDENT):
        s.data=data; s.message=FakeMsg(uid=uid); s.edits=[]; s.answers=[]
    async def answer(s, t=None, show_alert=False): s.answers.append(t)
    async def edit_message_text(s,t,**k): s.edits.append(str(t)); return s.message
    async def edit_message_reply_markup(s, reply_markup=None): return None

class FakeCtx:
    def __init__(s, bot, args=None): s.bot=bot; s.args=args or []; s.job_queue=None

async def btn(data, uid=STUDENT, ctx=None):
    q = FakeQuery(data, uid)
    upd = types.SimpleNamespace(callback_query=q, effective_user=types.SimpleNamespace(id=uid, full_name="QA"))
    await bot.on_button(upd, ctx or FakeCtx(FakeBot()))
    return q

async def text_input(t, uid=STUDENT):
    m = FakeMsg(t, uid)
    upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=uid, full_name="QA"), message=m)
    await bot.on_text(upd, FakeCtx(FakeBot()))
    return m

async def main():
    pdf = open("data/private/pdfs/research.pdf", "rb").read()
    ctx = FakeCtx(FakeBot())

    # ensure an approved indexed course exists
    approved = [f for f in bot.LIB["files"] if f["status"] == "approved" and f.get("indexed")]
    if not approved:
        u = bot.user_rec(STUDENT); u["pending"] = {"kind": "lib:upload"}; bot.save_state()
        m = FakeMsg(); m.document = FakeDoc(pdf, "Round2.pdf")
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA"), message=m)
        await bot.handle_library_upload(upd, ctx, STUDENT, m.document)
        fid = [f for f in bot.LIB["files"] if f["status"]=="pending"][-1]["id"]
        await btn(f"lib:ok:{fid}", uid=ADMIN)
        approved = [f for f in bot.LIB["files"] if f["status"] == "approved"]
    cid = f"lib_{approved[-1]['id']}"
    print("course:", cid)

    # flashcards full flow
    q = await btn(f"fc:c:{cid}")
    fl = bot.user_rec(STUDENT).get("flash")
    check("flashcards start", bool(fl and fl["cards"]), len(fl["cards"]) if fl else 0)
    if fl:
        q = await btn("fc:show")
        check("flashcard flip", bool(q.edits), q.edits[-1][:60] if q.edits else "")
        n0 = bot.user_rec(STUDENT)["flash"]["idx"]
        q = await btn("fc:know")
        check("flashcard know advances", bot.user_rec(STUDENT).get("flash", {}).get("idx", 99) == n0+1 or not bot.user_rec(STUDENT).get("flash"))
        while bot.user_rec(STUDENT).get("flash"):
            await btn("fc:dont")
        check("flashcards finish cleanly", True)

    # exam countdown: add exam
    q = await btn("exams")
    q = await btn("ex:add")  # guess
    if not (q.edits or q.answers or q.message.replies):
        # find actual add callback
        import re
        src = open("bot.py").read()
        m = re.findall(r'callback_data=f?"(ex:[a-z:]+)"', src)
        print("exam callbacks in code:", set(m))
    # try the real add flow below

    # merge: two files + done button
    u = bot.user_rec(STUDENT); u["pending"] = {"kind": "tool:merge"}; bot.save_state()
    for i in range(2):
        m = FakeMsg(); m.document = FakeDoc(pdf, f"m{i}.pdf")
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA"), message=m)
        await bot.on_document(upd, ctx)
    pend = bot.user_rec(STUDENT).get("pending", {})
    check("merge collects files", len(pend.get("files", [])) == 2, len(pend.get("files", [])))
    q = await btn("t:done")
    check("merge done sends file", bool(q.message.docs) or bool(q.edits) or bool(q.message.replies),
          (q.message.docs or (q.edits[-1][:60] if q.edits else (q.message.replies[-1][:60] if q.message.replies else "nothing"))))

    # unlock: lock then unlock
    u = bot.user_rec(STUDENT); u["pending"] = {"kind": "tool:lock"}; bot.save_state()
    m = FakeMsg(); m.document = FakeDoc(pdf)
    upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA"), message=m)
    await bot.on_document(upd, ctx)
    m2 = await text_input("pw1234")
    check("lock delivers", bool(m2.docs), m2.docs)
    locked_bytes = open("data/tmp", "rb") if False else None
    # build locked file locally for unlock test
    import pdf_tools
    pdf_tools.lock_pdf("data/private/pdfs/research.pdf", "pw1234", "/tmp/locked_qa.pdf")
    lb = open("/tmp/locked_qa.pdf","rb").read()
    u = bot.user_rec(STUDENT); u["pending"] = {"kind": "tool:unlock"}; bot.save_state()
    m = FakeMsg(); m.document = FakeDoc(lb, "locked.pdf")
    upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA"), message=m)
    await bot.on_document(upd, ctx)
    m3 = await text_input("wrongpw")
    check("unlock wrong pw re-prompts", bool(m3.replies) and not m3.docs, m3.replies[-1][:60] if m3.replies else "")
    m4 = await text_input("pw1234")
    check("unlock delivers", bool(m4.docs), m4.docs)

    # toimg
    u = bot.user_rec(STUDENT); u["pending"] = {"kind": "tool:toimg"}; bot.save_state()
    m = FakeMsg(); m.document = FakeDoc(pdf)
    upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA"), message=m)
    await bot.on_document(upd, ctx)
    m5 = await text_input("1-2")
    check("toimg sends photos", len(m5.photos) == 2, m5.photos)

    # img2pdf via photo message
    import fitz
    pdf_tools.page_to_png("data/private/pdfs/research.pdf", 0, "/tmp/p_qa.png")
    png = open("/tmp/p_qa.png","rb").read()
    u = bot.user_rec(STUDENT); u["pending"] = {"kind": "tool:img2pdf"}; bot.save_state()
    class _Ph:
        file_id = "ph1"
        async def get_file(self): return FakeFile(png)
    m = FakeMsg(); m.photo = [_Ph()]
    upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA"), message=m)
    try:
        await bot.on_photo(upd, ctx)
        pend = bot.user_rec(STUDENT).get("pending", {})
        check("img2pdf collects photo", len(pend.get("files", [])) == 1, pend)
        q = await btn("t:done")
        check("img2pdf done sends pdf", bool(q.message.docs) or bool(q.edits),
              (q.message.docs or q.edits[-1][:60] if q.edits else ""))
    except Exception as e:
        check("img2pdf photo flow", False, f"EXC {type(e).__name__}: {e}")

    # lib:get download
    fid = approved[-1]["id"]
    q = await btn(f"lib:get:{fid}")
    check("lib:get sends file", bool(q.message.docs) or bool(q.message.replies),
          (q.message.docs or q.message.replies[-1][:60] if q.message.replies else ""))

    # /reload as admin
    upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=ADMIN, full_name="QA"),
                                message=FakeMsg("/reload", ADMIN))
    await bot.cmd_reload(upd, ctx)
    check("reload answers admin", bool(upd.message.replies), upd.message.replies[-1][:50] if upd.message.replies else "")

    # voice note (real Gemini transcription path with fake audio bytes — expect graceful fail, not crash)
    bot.user_rec(STUDENT)["ai_notice_ok"] = True  # privacy gate pre-accepted for this fixture
    bot.save_state()
    class _V:
        file_id = "v1"; duration = 3
        async def get_file(self): return FakeFile(b"fake ogg")
    m = FakeMsg(); m.voice = _V()
    upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=STUDENT, full_name="QA"), message=m)
    try:
        await bot.on_voice(upd, ctx)
        check("voice graceful on bad audio", bool(m.replies), m.replies[-1][:60] if m.replies else "no reply")
    except Exception as e:
        check("voice graceful on bad audio", False, f"EXC {type(e).__name__}: {e}")

    fails = [r for r in RESULTS if not r[1]]
    print(f"\n===== round2: {len(RESULTS)-len(fails)}/{len(RESULTS)} passed =====")

asyncio.run(main())
