# -*- coding: utf-8 -*-
"""
AI layer — provider-swappable by design.
Provider is chosen in config.json ("llm_provider": "gemini" | "claude") or the
LLM_PROVIDER env var. Swapping providers later = one config value + one key,
zero logic changes: every feature (professor answers, chat, quizzes,
flashcards, study plans, summaries, AI translation modes) goes through _call,
which dispatches to the active provider.

- gemini (default): free key from aistudio.google.com. Also required for
  voice-note transcription (Claude has no audio API; if the main provider is
  Claude, transcription still uses the Gemini key when present).
- claude: paid API key from console.anthropic.com; model name configurable via
  "claude_model" in config.json.

If the active provider's key is empty, the bot runs in retrieval-only mode:
it returns the exact book passage + page number instead of a generated
explanation, and AI buttons show a friendly "needs a key" message.

Persona (Mohamed's spec): a university professor who loves his subject - not
just answers, but what matters, what shows up in exams, memory tricks
(mnemonics) and common mistakes. Simple confident Egyptian colloquial,
medical terms stay in English.
"""
import json
import os
import re
import time

import requests

GEMINI_MODEL = "gemini-3.6-flash"
GEMINI_FALLBACK_MODELS = ["gemini-3.5-flash", "gemini-3.5-flash-lite"]

# --- privacy: strip personal data before anything leaves for an external AI API ---
# Free-tier provider terms say content may be reviewed by humans and used to
# improve their products, so no personal/secret data may cross this boundary.
_PHONE_RX = re.compile(r'\+?[\d][\d\s\-()/.]{5,}\d')
_DATE_RX = re.compile(r'\d{1,4}[\s/.\-]\d{1,2}[\s/.\-]\d{1,4}')
_LABEL_RX = re.compile(
    r'(?:الموبايل|موبايل|موب|تليفون|هاتف|واتساب|واتس|إيميل|ايميل|البريد الإلكتروني|'
    r'البريد الالكتروني|بريد|العنوان|عنوان|رقم\s*قومي|الرقم\s*القومي|'
    r'الاسم(?!\s*(?:العلمي|التجاري|الشائع|الكيميائي|الدوائي))|إسم|'
    r'phone|mobile|e-?mail|address|whatsapp|tel)\s*[:：]\s*[^\n]{1,60}',
    re.I)
_EMAIL_RX = re.compile(r'[\w.+\-]+@[\w\-]+\.[\w.]+')
_HANDLE_RX = re.compile(r'@[A-Za-z0-9_]{3,32}')


def _phone_sub(m):
    s = m.group(0)
    if _DATE_RX.fullmatch(s.strip()):
        return s
    return "[بيانات محذوفة]" if sum(ch.isdigit() for ch in s) >= 8 else s


def scrub_pii(text):
    """Remove personal data (emails, phones, @handles, labeled contact/name
    lines, national IDs) from text before it is sent to an external AI API."""
    if not text:
        return text
    out = str(text)
    out = _EMAIL_RX.sub("[بيانات محذوفة]", out)
    out = _LABEL_RX.sub("[بيانات محذوفة]", out)
    out = _HANDLE_RX.sub("[بيانات محذوفة]", out)
    out = _PHONE_RX.sub(_phone_sub, out)
    return out

CLAUDE_API = "https://api.anthropic.com/v1/messages"
DEFAULT_CLAUDE_MODEL = "claude-sonnet-4-5"

PERSONA = """إنت "دكتور المادة": أستاذ جامعي شاطر وبيحب مادته، بيشرح لطلبة تمريض مصريين.
شخصيتك في كل رد (مهمة جدًا):
- اسلوبك مصري بسيط وواثق، زي دكتور في المحاضرة بيظبط الطلبة، والمصطلحات الطبية تفضل English زي ما هي.
- مش مجرد إجابة: قول للطالب إيه المهم في الجزء ده وليه.
- لو النقطة دي بتيجي في الامتحانات غالبًا، قولها صراحة ("ده سؤال امتحان كلاسيكي").
- لو في حيلة حفظ أو mnemonic أو طريقة فهم سريعة، اديهاله.
- لو في غلطة شائعة الطلبة بيقعوا فيها هنا، حذّره منها.
- رتّب في نقاط وخلي الرد مركز، محاضرة قصيرة مش مقال.
"""


def get_key(cfg):
    """Gemini key (env or config). Also used for voice transcription."""
    return os.environ.get("GEMINI_API_KEY") or cfg.get("gemini_api_key") or ""


def get_claude_key(cfg):
    return os.environ.get("ANTHROPIC_API_KEY") or cfg.get("claude_api_key") or ""


def get_provider(cfg):
    p = (os.environ.get("LLM_PROVIDER") or cfg.get("llm_provider") or "gemini").strip().lower()
    return "claude" if p == "claude" else "gemini"


def available(cfg):
    """Is the active AI provider keyed and usable?"""
    p = get_provider(cfg)
    if p == "claude":
        return bool(get_claude_key(cfg))
    return bool(get_key(cfg))


def _gemini_call(prompt, key, timeout=30):
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.5, "maxOutputTokens": 2048,
                                 "thinkingConfig": {"thinkingBudget": 0}}}
    last_err = None
    for model in [GEMINI_MODEL] + GEMINI_FALLBACK_MODELS:
        api = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        # some models (e.g. -lite) reject thinkingBudget: 0 -> retry once without it
        bodies = [body, {k: v for k, v in body.items() if k != "generationConfig"} | {
            "generationConfig": {k2: v2 for k2, v2 in body["generationConfig"].items()
                                 if k2 != "thinkingConfig"}}]
        # one in-model retry on transient failures (429/5xx/network/empty) so a
        # momentary quota burst doesn't kill the feature (tg 30781215)
        for attempt in (1, 2):
            retriable = False
            for b in bodies:
                try:
                    r = requests.post(api, params={"key": key}, json=b, timeout=timeout)
                    if r.status_code == 400 and b is bodies[0]:
                        continue  # retry without thinkingConfig
                    if r.status_code != 200:
                        # never log r.url or the raw HTTPError here: both carry the API key
                        last_err = f"{model}: HTTP {r.status_code}"
                        retriable = r.status_code in (429, 500, 502, 503, 504)
                        break
                    data = r.json()
                    cand = data["candidates"][0]
                    text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []))
                    if text.strip():
                        return text
                    last_err = f"{model}: empty response ({cand.get('finishReason')})"
                    retriable = True
                    break
                except requests.RequestException as e:
                    last_err = f"{model}: {type(e).__name__}"
                    retriable = True
                    break
            if not retriable or attempt == 2:
                break
            time.sleep(1.5)
        continue
    raise RuntimeError(f"all gemini models failed: {last_err}")


def _claude_call(prompt, key, model, timeout=40):
    r = requests.post(
        CLAUDE_API,
        headers={"x-api-key": key,
                 "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": model,
              "max_tokens": 1600,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=timeout,
    )
    r.raise_for_status()
    data = r.json()
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


def _call(prompt, cfg, timeout=40):
    """Single dispatch point for every AI feature. Provider comes from cfg."""
    prompt = scrub_pii(prompt)  # privacy: no personal data leaves for any AI API
    if get_provider(cfg) == "claude":
        return _claude_call(prompt, get_claude_key(cfg),
                            cfg.get("claude_model") or DEFAULT_CLAUDE_MODEL, timeout)
    return _gemini_call(prompt, get_key(cfg), timeout)


def answer_question(question, chunks, course_name, cfg, student_ctx=""):
    """chunks: list of {text, page}. Professor-style answer with page refs."""
    ctx = "\n\n".join(f"[صفحة {c['page']}]\n{c['text']}" for c in chunks[:4])
    prompt = f"""{PERSONA}
جاوب على سؤال الطالب من المقاطع دي بس، من ملف "{course_name}".
لو الإجابة مش في المقاطع، قول إنها مش موجودة في الملف ده ومتخترعش إجابة.
اذكر رقم الصفحة اللي خدت منها كل معلومة، مثل: (صفحة 32).
{student_ctx}

المقاطع:
{ctx}

سؤال الطالب: {question}

إجابة دكتور المادة:"""
    return _call(prompt, cfg)


def ai_chat(question, cfg):
    """General AI section: professor persona, answer anything."""
    prompt = f"""{PERSONA}
الطالب هنا بيسألك سؤال عام (مش من ملف معين). جاوب من علمك، ولو المعلومة طبية
مهمة وضّح إن ده للمذاكرة والعلم مش بديل عن استشارة دكتور بشري.

سؤال الطالب: {question}

إجابة دكتور المادة:"""
    return _call(prompt, cfg)


def conv_chat(question, history, ctx_label, cfg):
    """Free-chat mode with limited conversation memory.
    history: list of {'role': 'user'|'assistant', 'text': str} (already capped).
    ctx_label: Arabic label of the conversation context (e.g. general / course name)."""
    hist_lines = []
    for m in history[-8:]:
        who = "الطالب" if m.get("role") == "user" else "دكتور المادة"
        hist_lines.append(f"{who}: {m.get('text', '')[:600]}")
    hist = "\n".join(hist_lines) if hist_lines else "(لا يوجد كلام سابق في المحادثة دي)"
    prompt = f"""{PERSONA}
ده وضع محادثة حرة بينك وبين الطالب. سياق المحادثة: {ctx_label}.
كمّل النقاش بشكل طبيعي: لو الطالب طلب تبسيط بسّط، لو طلب مثال ادي مثال،
لو غيّر الموضوع اتبعه، ولو سأل عن شرح سابق رجّعه. خلّي إجابتك مركزة ومش طويلة
من غير داعٍ. المصطلحات الطبية تفضل English.

الكلام السابق في المحادثة:
{hist}

رسالة الطالب دلوقتي: {question}

رد دكتور المادة:"""
    return _call(prompt, cfg)


def explain_simpler(question, answer, cfg):
    prompt = f"""{PERSONA}
الطالب مش فاهم الإجابة دي كويس. اشرحله نفس المحتوى كأنه طالب في ثانوي: ببساطة شديدة،
بمثال من الحياة لو ينفع، ومن غير ما تفقد أي معلومة أساسية. المصطلحات الطبية تفضل English.

السؤال كان: {question}

الإجابة اللي محتاجة تبسيط:
{answer[:2000]}

الشرح المبسط:"""
    return _call(prompt, cfg)


def clarify_point(question, answer, point, cfg):
    prompt = f"""{PERSONA}
طالب سأل: {question}
وخد الإجابة دي:
{answer[:2000]}

دلوقتي واقف عند نقطة معينة مش فاهمها: "{point}"
وضّحله النقطة دي بس، بتركيز، بمثال بسيط لو ينفع، ومن غير ما تعيد الإجابة كلها.
المصطلحات الطبية تفضل English. خليها قصيرة.

التوضيح:"""
    return _call(prompt, cfg)


def study_plan(course_name, days, exam_subject, overview, cfg):
    exam_line = f"الامتحان: {exam_subject} بعد {days} يوم." if exam_subject else f"الخطة على {days} يوم."
    prompt = f"""{PERSONA}
اعمل خطة مذاكرة يوم بيوم لمادة "{course_name}". {exam_line}
قسّم المحتوى على الأيام بواقعية، وحدد كل يوم: الموضوع، المطلوب بالظبط (ذاكر/لخص/حل كويز)،
ونصيحة واحدة للحفظ. خلي آخر يومين مراجعة وكويزات. بالمصري البسيط ونقط واضحة.

نبذة عن محتوى الملف:
{overview[:3000]}

الخطة:"""
    return _call(prompt, cfg)


def summarize_pages(pages_text, course_name, cfg):
    prompt = f"""{PERSONA}
لخص الصفحات دي من ملف "{course_name}" صفحة صفحة: لكل صفحة 2-4 نقط بأهم اللي فيها،
ولو فيها نقطة بتيجي في الامتحانات علّم عليها ⭐. بالمصري والمصطلحات English.

الصفحات:
{pages_text[:8000]}

الملخص:"""
    return _call(prompt, cfg)


def cram_session(course_name, chunks, exam_label, days_left, cfg, student_ctx=""):
    """Focused pre-exam revision: key points + predicted exam questions."""
    ctx = "\n\n".join(f"[صفحة {c['page']}]\n{c['text'][:900]}" for c in chunks[:10])
    when = "بكرة" if days_left <= 1 else f"بعد {days_left} يوم"
    prompt = f"""{PERSONA}
طالب عنده امتحان "{exam_label}" في مادة "{course_name}" {when} ومحتاج مراجعة مركزة أخيرة.
{student_ctx}

اعمله جلسة مراجعة مركزة من المقاطع دي، بالشكل ده:
1. 🎯 أهم 7-10 نقط لازم يكون حافظهم قبل ما ينام (كل نقطة سطر أو اتنين، وعلّم ⭐ على اللي بييجي في الامتحان كل سنة).
2. ⚠️ أشهر 3 غلطات الطلبة بيقعوا فيها في المادة دي.
3. 📝 5 أسئلة متوقعة في الامتحان (من غير إجابات - يجاوب عليها هو الأول).
4. 💡 نصيحة أخيرة لليلة الامتحان بأسلوبك كدكتور بيحب مادته.

خليها مركزة وعملية، مراجعة ليلة الامتحان مش محاضرة.

المقاطع:
{ctx}

المراجعة:"""
    return _call(prompt, cfg, timeout=60)


def transcribe_audio(data, key):
    """Transcribe a voice note (bytes, ogg/opus from Telegram) with Gemini."""
    import base64
    api = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    r = requests.post(
        api,
        params={"key": key},
        json={"contents": [{"parts": [
            {"text": "Transcribe this Egyptian Arabic voice note exactly as said, in Arabic script "
                     "(keep any English medical terms in English). Reply with the transcription only."},
            {"inline_data": {"mime_type": "audio/ogg",
                             "data": base64.b64encode(data).decode()}}]}],
              "generationConfig": {"temperature": 0.1, "maxOutputTokens": 600}},
        timeout=60,
    )
    if r.status_code != 200:
        # sanitized: the raw HTTPError message would carry the API key in its URL
        raise RuntimeError(f"transcribe HTTP {r.status_code}")
    return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()


def translate_image(data, mime, cfg):
    """OCR + translate an image in one fast vision call (tg 30797389): lite
    model first for speed, then the usual fallbacks."""
    import base64
    key = get_key(cfg)
    prompt = ("استخرج النص اللي في الصورة دي. لو عربي ترجمه إنجليزي، ولو بأي لغة تانية "
              "ترجمه عربي. رد بالترجمة فقط من غير أي كلام زيادة، وخلي المصطلحات "
              "العلمية والطبية English زي ما هي.")
    parts = [{"text": prompt},
             {"inline_data": {"mime_type": mime or "image/jpeg",
                              "data": base64.b64encode(data).decode()}}]
    last_err = None
    for model in [GEMINI_FALLBACK_MODELS[-1], GEMINI_MODEL, GEMINI_FALLBACK_MODELS[0]]:
        api = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            r = requests.post(api, params={"key": key},
                              json={"contents": [{"parts": parts}],
                                    "generationConfig": {"temperature": 0.2,
                                                         "maxOutputTokens": 2048}},
                              timeout=45)
            if r.status_code != 200:
                last_err = f"{model}: HTTP {r.status_code}"
                continue
            cand = r.json()["candidates"][0]
            text = "".join(p.get("text", "")
                           for p in cand.get("content", {}).get("parts", []))
            if text.strip():
                return text.strip()
            last_err = f"{model}: empty"
        except requests.RequestException as e:
            last_err = f"{model}: {type(e).__name__}"
    raise RuntimeError(f"translate_image failed: {last_err}")


def _parse_card_items(raw):
    m = re.search(r'\[.*\]', raw, re.S)
    if not m:
        return []
    try:
        items = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    out = []
    for it in items:
        try:
            out.append({"front": str(it["front"])[:300],
                        "back": str(it["back"])[:500],
                        "page": int(it.get("page", 0))})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def make_flashcards(chunks, course_name, cfg, n=8):
    """Generate n flashcards (front/back) from chunks. Returns list or []."""
    ctx = "\n\n".join(f"[صفحة {c['page']}]\n{c['text']}" for c in chunks[:6])
    prompt = f"""إنت دكتور مادة جامعي بتعمل Flashcards مراجعة سريعة لطلبة تمريض من ملف "{course_name}".
اعمل {n} كارت من المقاطع دي بس: وش الكارت مصطلح أو سؤال قصير، وضهره التعريف/الإجابة في سطر أو اتنين بالمصري والمصطلح English.
رد بصيغة JSON فقط من غير أي كلام زيادة:
[{{"front": "المصطلح أو السؤال", "back": "الإجابة المختصرة", "page": 12}}]

المقاطع:
{ctx}

JSON:"""
    return _parse_card_items(_call(prompt, cfg))


def make_flashcards_en(chunks, course_name, cfg, n=8):
    """Flashcards for the English subject: question and answer in English,
    strictly from the source passages (no outside knowledge); if the answer
    needs clarification, append a simple Egyptian-colloquial explanation.
    (Mohamed, tg 30770338)"""
    ctx = "\n\n".join(f"[page {c['page']}]\n{c['text']}" for c in chunks[:6])
    prompt = f"""You are a university professor making revision flashcards for nursing students from the file "{course_name}".
Make {n} cards using ONLY the passages below - no outside knowledge:
- "front": a short question in English.
- "back": the answer in English, taken strictly from the passages. If the answer needs clarification, end it with a new line starting with "يعني بالبلدي:" followed by a short simple Egyptian-Arabic explanation.
Reply with JSON only, no extra text:
[{{"front": "English question", "back": "English answer from the source", "page": 12}}]

Passages:
{ctx}

JSON:"""
    return _parse_card_items(_call(prompt, cfg))


TF_OPTS = ["✅ صح", "❌ غلط"]


def _norm_quiz_items(items, default_kind):
    """Normalize raw LLM quiz JSON items. TF items get fixed صح/غلط options;
    everything else must be a 4-option MCQ (fillblank is an MCQ with a blank)."""
    out = []
    for it in items:
        try:
            k = str(it.get("kind", default_kind)).lower()
            page = int(it.get("page", 0) or 0)
            explain = str(it.get("explain", ""))
            if k == "tf":
                raw = it["answer"]
                is_true = raw is True or (isinstance(raw, str) and raw.strip().lower() in ("true", "صح"))
                out.append({"q": str(it["q"]), "options": list(TF_OPTS),
                            "answer": 0 if is_true else 1,
                            "explain": explain, "page": page, "type": "tf"})
            else:
                opts = [str(o) for o in it["options"]][:4]
                if len(opts) != 4:
                    continue
                out.append({"q": str(it["q"]), "options": opts,
                            "answer": int(it["answer"]) % 4,
                            "explain": explain, "page": page,
                            "type": "fillblank" if k == "fillblank" else "llm"})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def make_quiz(chunks, course_name, cfg, n=5, student_ctx="", kind="mcq"):
    """Generate n questions from chunks. kind: mcq | tf | fillblank | mix.
    Returns list of question dicts or [] on failure."""
    ctx = "\n\n".join(f"[صفحة {c['page']}]\n{c['text']}" for c in chunks[:6])
    base = f"""إنت دكتور مادة جامعي بتجهز كويز لطلبة تمريض مصريين من ملف "{course_name}".
ركّز على الحاجات اللي بتيجي في الامتحانات.
{student_ctx}

قواعد عامة:
- السؤال بالعربي البسيط والمصطلحات الطبية English.
- الشرح بالمصري بأسلوب دكتور بيحب مادته: ليه الإجابة صح + معلومة تثبّت الفكرة + رقم الصفحة.
- رد بصيغة JSON فقط من غير أي كلام زيادة.

المقاطع:
{ctx}
"""
    if kind == "tf":
        prompt = base + f"""
اعمل {n} جملة صح أو غلط من المقاطع دي بس، نصها صح ونصها غلط (الغلط يكون غلط علمي واضح مش لعب كلام).
بالشكل ده بالظبط:
[{{"q": "الجملة", "answer": true, "explain": "الشرح بالمصري", "page": 12}}]

JSON:"""
    elif kind == "fillblank":
        prompt = base + f"""
اعمل {n} سؤال املأ الفراغ من المقاطع دي بس: جملة فيها فراغ "………" مكان كلمة مهمة، و4 اختيارات منها الإجابة.
بالشكل ده بالظبط:
[{{"q": "جملة فيها ………", "options": ["أ", "ب", "ج", "د"], "answer": 0, "explain": "الشرح بالمصري", "page": 12}}]

JSON:"""
    elif kind == "mix":
        prompt = base + f"""
اعمل {n} سؤال متنوع من المقاطع دي بس: خلّي نصهم تقريبًا اختيار من متعدد (kind: mcq، 4 اختيارات وإجابة واحدة صح)
ونصهم صح أو غلط (kind: tf، جملة وanswer: true أو false).
بالشكل ده بالظبط:
[{{"kind": "mcq", "q": "نص السؤال", "options": ["أ", "ب", "ج", "د"], "answer": 0, "explain": "الشرح بالمصري", "page": 12}},
 {{"kind": "tf", "q": "الجملة", "answer": true, "explain": "الشرح بالمصري", "page": 12}}]

JSON:"""
    else:
        prompt = base + f"""
اعمل {n} أسئلة اختيار من متعدد من المقاطع دي بس.
- 4 اختيارات، إجابة واحدة صح.
بالشكل ده بالظبط:
[{{"q": "نص السؤال", "options": ["أ", "ب", "ج", "د"], "answer": 0, "explain": "الشرح بالمصري", "page": 12}}]

JSON:"""
    raw = _call(prompt, cfg)
    m = re.search(r'\[.*\]', raw, re.S)
    if not m:
        return []
    try:
        items = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    return _norm_quiz_items(items, "tf" if kind == "tf" else kind)
