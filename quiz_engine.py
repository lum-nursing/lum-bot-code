# -*- coding: utf-8 -*-
"""
Heuristic MCQ quiz generation from course text (no LLM needed).

Strategies:
1. Definition cloze: "X is/are ..." or Arabic "الـ X هو/هي ..." -> blank the term.
2. Number cloze: sentences with measurements -> blank the number.
Distractors come from a term bank built from the same course.

When a Gemini key is configured, llm.make_quiz() is used instead (richer questions).
"""
import random
import re

from search_engine import tokenize

SENT_SPLIT = re.compile(r'(?<=[.!؟?])\s+')

EN_DEF = re.compile(
    r'\b([A-Z][A-Za-z\-]+(?: [A-Za-z\-]+){0,3})\s+(?:is|are|refers to|means|is defined as)\s+([^.;]{15,220})')
AR_DEF = re.compile(
    r'([\u0621-\u064A][\u0621-\u064A ]{2,40}?)\s+(?:هو|هي|عبارة عن|يعني|تعرف بأنها|يُقصد به)\s+([^.;؟]{15,220})')
NUM_FACT = re.compile(r'([^.;؟]{20,220}?\d+(?:[./]\d+)?(?:\s?(?:mg|mmHg|bpm|%|cm|kg|ml|weeks?|days?|hours?|°C|C|mm|g/dL|g|L|mL))\b[^.;؟]{0,80})')

TF_OPTS = ["✅ صح", "❌ غلط"]

MIN_TERM_LEN = 4
BAD_ANSWER_START = tuple(w.lower() for w in (
    "the a an what which who explain ensure note describe list state define discuss there here "
    "according following mentioned methods it this that these those in on at to for "
    "is are was were be been has have had does do can could will would may "
    "assumes include includes included means refer refers called known considered "
    "introduction summary conclusion chapter unit section page "
    "and or of no yes if as by".split()))


def _ok_term(t):
    tl = t.strip().lower()
    if len(tl) < MIN_TERM_LEN or len(tl) > 50 or tl.isdigit():
        return False
    words = tl.split()
    if len(words) != len(set(words)):          # "Reflection Reflection"
        return False
    if any(w in BAD_ANSWER_START for w in words):  # over-captured junk ("Rigid thinking assumes there")
        return False
    # needs at least one letter-heavy word of 4+ chars
    return any(len(w) >= 4 and w.isalpha() for w in words)


def build_term_bank(chunks):
    """Collect candidate answer terms from a list of chunk dicts."""
    en_terms = set()
    ar_terms = set()
    for c in chunks:
        for m in EN_DEF.finditer(c["text"]):
            t = m.group(1).strip()
            if _ok_term(t):
                en_terms.add(t)
        for m in AR_DEF.finditer(c["text"]):
            t = m.group(1).strip()
            if _ok_term(t):
                ar_terms.add(t)
        # capitalized multiword terms
        for m in re.finditer(r'\b([A-Z][a-z]{3,}(?: [A-Z][a-z]{3,}){1,2})\b', c["text"]):
            if _ok_term(m.group(1)):
                en_terms.add(m.group(1))
    return sorted(en_terms), sorted(ar_terms)


def _mk_question(sentence, answer, distractors, page, source_sentence):
    if not _ok_term(answer):
        return None
    if len(sentence) < 40 or len(sentence) > 320:
        return None
    opts = [answer] + [d for d in distractors if d.lower() != answer.lower() and _ok_term(d)][:3]
    if len(opts) < 4:
        return None
    random.shuffle(opts)
    blanked = sentence.replace(answer, "………", 1)
    if blanked == sentence:
        return None
    return {
        "q": blanked.strip(),
        "options": opts,
        "answer": opts.index(answer),
        "explain": source_sentence.strip(),
        "page": page,
    }


def generate_flashcards(chunks, n=8, seed=None):
    """Local flashcards from definition sentences: front=term, back=definition."""
    if seed is not None:
        random.seed(seed)
    shuffled = list(chunks)
    random.shuffle(shuffled)
    cards = []
    seen = set()
    for c in shuffled:
        if len(cards) >= n:
            break
        page = c.get("page", 0)
        for m in EN_DEF.finditer(c["text"]):
            term, defin = m.group(1).strip(), m.group(2).strip()
            if _ok_term(term) and 25 <= len(defin) <= 240 and term.lower() not in seen:
                cards.append({"front": term, "back": defin, "page": page})
                seen.add(term.lower())
        for m in AR_DEF.finditer(c["text"]):
            term, defin = m.group(1).strip(), m.group(2).strip()
            if _ok_term(term) and 25 <= len(defin) <= 240 and term.lower() not in seen:
                cards.append({"front": term, "back": defin, "page": page})
                seen.add(term.lower())
    return cards[:n]


def generate_tf(chunks, n=5, seed=None):
    """True/False questions from definition sentences. False variants keep the
    definition but swap the subject term for a distractor from the term bank."""
    if seed is not None:
        random.seed(seed)
    en_terms, ar_terms = build_term_bank(chunks)
    out = []
    seen = set()
    shuffled = list(chunks)
    random.shuffle(shuffled)
    for c in shuffled:
        if len(out) >= n:
            break
        text, page = c["text"], c.get("page", 0)
        for rx, joiner, bank in ((EN_DEF, "is", en_terms), (AR_DEF, "هو", ar_terms)):
            for m in rx.finditer(text):
                if len(out) >= n:
                    break
                term, rest = m.group(1).strip(), m.group(2).strip()
                true_sent = f"{term} {joiner} {rest}."
                if true_sent in seen or not _ok_term(term) or len(bank) < 2:
                    continue
                if random.random() < 0.5:
                    stmt, ans = true_sent, 0
                else:
                    cand = [t for t in bank if t.lower() != term.lower()]
                    if not cand:
                        continue
                    stmt = f"{random.choice(cand)} {joiner} {rest}."
                    ans = 1
                out.append({"q": stmt, "options": list(TF_OPTS), "answer": ans,
                            "explain": true_sent, "page": page, "type": "tf"})
                seen.add(true_sent)
                break
    return out[:n]


def generate_quiz(chunks, n=5, seed=None):
    """chunks: list of dicts {text, page, course}. Returns list of question dicts."""
    if seed is not None:
        random.seed(seed)
    en_terms, ar_terms = build_term_bank(chunks)
    questions = []
    seen_q = set()

    shuffled = list(chunks)
    random.shuffle(shuffled)

    for c in shuffled:
        if len(questions) >= n:
            break
        text = c["text"]
        page = c.get("page", 0)
        for m in EN_DEF.finditer(text):
            term, rest = m.group(1).strip(), m.group(2).strip()
            sent = f"{term} is {rest}."
            if sent in seen_q or len(en_terms) < 4:
                continue
            distractors = random.sample([t for t in en_terms if t != term],
                                        min(6, len(en_terms) - 1))
            q = _mk_question(sent, term, distractors, page, sent)
            if q:
                q["type"] = "definition"
                questions.append(q)
                seen_q.add(sent)
                break
        if len(questions) >= n:
            break
        for m in AR_DEF.finditer(text):
            term, rest = m.group(1).strip(), m.group(2).strip()
            sent = f"{term} هو {rest}."
            if sent in seen_q or len(ar_terms) < 4:
                continue
            distractors = random.sample([t for t in ar_terms if t != term],
                                        min(6, len(ar_terms) - 1))
            q = _mk_question(sent, term, distractors, page, sent)
            if q:
                q["type"] = "definition"
                questions.append(q)
                seen_q.add(sent)
                break

    # number facts as backup
    if len(questions) < n:
        for c in shuffled:
            if len(questions) >= n:
                break
            for m in NUM_FACT.finditer(c["text"]):
                sent = m.group(1).strip()
                num_m = re.search(r'\d+(?:[./]\d+)?', sent)
                if not num_m or sent in seen_q:
                    continue
                val = num_m.group(0)
                try:
                    base = float(val.replace("/", "."))
                except ValueError:
                    continue
                variants = {val}
                for mul in (0.5, 0.75, 1.25, 1.5, 2.0):
                    v = base * mul
                    variants.add(str(int(v)) if v == int(v) else f"{v:g}")
                variants.discard(val)
                distractors = list(variants)[:3]
                q = _mk_question(sent + ".", val, distractors, c.get("page", 0), sent + ".")
                if q:
                    q["type"] = "number"
                    questions.append(q)
                    seen_q.add(sent)
                    break

    return questions[:n]
