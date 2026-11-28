# -*- coding: utf-8 -*-
"""Translation section: fast Google translate (free, no key) + Gemini AI modes."""
import re
import time

import requests

ARABIC_RE = re.compile(r'[ء-ي]')

MODES = {
    "g":   "ترجمة جوجل السريعة (مجانية للجميع ⚡)",
    "gai": "ترجمة جوجل + ذكاء اصطناعي (أسلوب أنضف)",
    "lit": "ترجمة حرفية دقيقة بالـ AI 📖",
    "acad": "ترجمة أكاديمية مفهومة بالـ AI 🎓",
    "exp": "ترجمة + شرح مبسط للمفاهيم بالـ AI 💡",
}
AI_MODES = {"gai", "lit", "acad", "exp"}


def target_lang(text):
    """Arabic text -> English, anything else -> Arabic."""
    return "en" if ARABIC_RE.search(text) else "ar"


def google_translate(text, target):
    from llm import scrub_pii  # privacy: free Google endpoint gets no personal data
    text = scrub_pii(text)
    # Render's datacenter IP gets burst-429s from the free endpoint; short
    # backoff absorbs them (live incident tg 30800733)
    last = None
    for wait in (0, 1.5, 3.0):
        if wait:
            time.sleep(wait)
        try:
            r = requests.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "auto", "tl": target, "dt": "t", "q": text},
                timeout=20)
            if r.status_code == 429:
                last = "HTTP 429"
                continue
            r.raise_for_status()
            data = r.json()
            return "".join(seg[0] for seg in data[0] if seg and seg[0])
        except requests.RequestException as e:
            last = type(e).__name__
    raise RuntimeError(f"google translate failed after retries: {last}")


def google_translate_long(text, target, max_chunk=4500):
    """Chunked fast Google translation for long documents (tg 30797389)."""
    text = text.strip()
    if len(text) <= max_chunk:
        return google_translate(text, target)
    chunks, cur = [], ""
    for para in text.split("\n"):
        if cur and len(cur) + len(para) + 1 > max_chunk:
            chunks.append(cur)
            cur = para
        else:
            cur = (cur + "\n" + para) if cur else para
    if cur:
        chunks.append(cur)
    out = []
    for c in chunks:
        while len(c) > max_chunk:  # a single huge paragraph: hard-split it
            out.append(google_translate(c[:max_chunk], target))
            c = c[max_chunk:]
        if c.strip():
            out.append(google_translate(c, target))
    return "\n".join(out)


def ai_translate(text, mode, cfg):
    """Gemini translation modes. gai does Google first then AI polish."""
    from llm import _call
    tgt = target_lang(text)
    lang = "الإنجليزي" if tgt == "en" else "العربي"
    base = None
    if mode == "gai":
        base = google_translate(text, tgt)
        prompt = f"""خد الترجمة الآلية دي وحسّنها: صياغة طبيعية وسليمة في {lang}، مع الحفاظ على المعنى بالظبط والمصطلحات الطبية/العلمية English زي ما هي. رد بالترجمة المحسنة فقط من غير أي تعليق.

النص الأصلي:
{text}

الترجمة الآلية:
{base}

الترجمة المحسنة:"""
    elif mode == "lit":
        prompt = f"""ترجم النص ده ترجمة حرفية دقيقة (literal) إلى {lang}. التزم بالمعنى والترتيب قدر الإمكان، والمصطلحات العلمية English زي ما هي. رد بالترجمة فقط من غير تعليق.

النص:
{text}

الترجمة الحرفية:"""
    elif mode == "acad":
        prompt = f"""ترجم النص ده إلى {lang} ترجمة أكاديمية مفهومة: لغة علمية راقية بس واضحة، والمصطلحات الطبية/العلمية English مع شرحها المختصر بين قوسين عند أول ذكر. رد بالترجمة فقط من غير تعليق.

النص:
{text}

الترجمة الأكاديمية:"""
    else:  # exp
        prompt = f"""ترجم النص ده إلى {lang} وبعدها اشرح المفاهيم الأساسية اللي فيه بأسلوب مبسط بالمصري (نقط قصيرة)، والمصطلحات الطبية/العلمية English زي ما هي. الشكل:
أولًا الترجمة، وبعدين سطر فاضي، وبعدين "💡 شرح المفاهيم:" وتحته النقط.

النص:
{text}"""
    return _call(prompt, cfg, timeout=60)
