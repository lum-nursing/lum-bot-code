import asyncio, os, sys, types
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("BOT_TOKEN", "123:fake")
import bot
fails=0
def chk(n,c):
    global fails; print("PASS" if c else "FAIL", n); fails+= (not c)
class M:
    def __init__(s): s.r=[]
    async def reply_text(s,t,**k): s.r.append(t)
class Bot:
    def __init__(s): s.sent=[]
    async def send_message(s,cid,t,**k): s.sent.append((cid,t))
def upd(uid):
    return types.SimpleNamespace(effective_user=types.SimpleNamespace(id=uid,full_name="T"),message=M())
A,B,C=990001,990002,990003
async def go():
    bt=Bot()
    ctx=lambda args: types.SimpleNamespace(args=args,bot=bt)
    await bot.cmd_start(upd(A),ctx([]))
    link=bot.ref_link(A); code=link.split("r_")[1]
    chk("link format", link.startswith("https://t.me/lum_nursing_bot?start=r_") and str(A) not in link)
    await bot.cmd_start(upd(B),ctx(["r_"+code]))
    chk("B counted", bot.STATE["users"][str(A)].get("ref_count")==1 and bot.STATE["users"][str(B)].get("ref_by")==A)
    chk("A notified once", len(bt.sent)==1 and bt.sent[0][0]==A and "1" in bt.sent[0][1])
    await bot.cmd_start(upd(B),ctx(["r_"+code]))
    chk("existing user re-click not counted", bot.STATE["users"][str(A)]["ref_count"]==1)
    await bot.cmd_start(upd(A),ctx(["r_"+code]))
    chk("self-ref ignored", bot.STATE["users"][str(A)]["ref_count"]==1 and "ref_by" not in bot.STATE["users"][str(A)])
    await bot.cmd_start(upd(C),ctx(["r_zzzzzz"]))
    chk("bad code harmless", "ref_by" not in bot.STATE["users"][str(C)])
    chk("home has ref button","ref" in [b.callback_data for r in bot.home_keyboard().inline_keyboard for b in r])
asyncio.run(go())
for x in (A,B,C): bot.STATE["users"].pop(str(x),None)
bot.save_state()
print("fails",fails)
