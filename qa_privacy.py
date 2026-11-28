import json, requests, llm, translate as tr
sent=[]
class R:
    status_code=200
    def __init__(s,j): s._j=j
    def json(s): return s._j
    def raise_for_status(s): pass
def fake_post(url,**kw):
    sent.append(json.dumps(kw.get("json",{}),ensure_ascii=False)); return R({"candidates":[{"content":{"parts":[{"text":"ok"}]}}]})
def fake_get(url,**kw):
    sent.append(json.dumps(kw.get("params",{}),ensure_ascii=False)); return R([[["x","y"]]])
requests.post=fake_post; requests.get=fake_get
cfg=json.load(open('config.json'))
PII=["01012998975","test.user@example.com","@some_handle","الاسم: احمد علي حسن","phone: +20 100 123 4567","الرقم القومي: 29801011234567"]
txt="Patient note. "+" | ".join(PII)+" Hypertension is high BP."
fails=0
def chk(n,ok):
    global fails
    print("PASS" if ok else "FAIL",n); fails+= (not ok)
def leaked(): 
    j=" ".join(sent)
    return [p for p in ("01012998975","test.user@example.com","some_handle","احمد علي حسن","100 123 4567","29801011234567") if p in j]
for mode in ("gai","lit","acad","exp"):
    sent.clear(); tr.ai_translate(txt,mode,cfg); chk("ai_translate "+mode+" no leak",not leaked() and sent)
sent.clear(); tr.google_translate(txt,"ar"); chk("google no leak",not leaked() and sent)
sent.clear(); tr.google_translate_long(txt*200,"ar"); chk("google long no leak",not leaked())
sent.clear(); llm.answer_question(txt,[{"page":1,"text":txt}],"c",cfg); chk("answer no leak",not leaked() and sent)
sent.clear(); llm.make_quiz([{"page":1,"text":txt}],"c",cfg); chk("quiz no leak",not leaked())
sent.clear(); llm.make_flashcards([{"page":1,"text":txt}],"c",cfg); chk("cards no leak",not leaked())
sent.clear()
try: llm.translate_image(b"\xff\xd8rawimage","image/jpeg",cfg); ok=False
except RuntimeError: ok=True
chk("image blocked by default, nothing sent",ok and not sent)
chk("image flag default off",not llm.image_ai_allowed(cfg))
print("fails",fails)
