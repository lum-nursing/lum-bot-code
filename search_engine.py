# -*- coding: utf-8 -*-
"""
BM25 search engine over per-page text chunks of the course PDFs.
Pure python, no external deps, so any free host can run it.
Index is stored as JSON in data/index.json.
"""
import json
import math
import os
import re
from collections import Counter

AR_DIACRITICS = re.compile(r'[ً-ْٰـ]')
TOKEN_RE = re.compile(r'[A-Za-z][A-Za-z0-9\-+/.]*|[ء-ي]+|\d+(?:[./]\d+)?')

STOP = set("""
the a an and or of to in is are was were be been for on with as at by it its this that these those from not
can could will would may might shall should must do does did have has had than then so such no nor too very
من على الى في ان هو هي ما لا لم لن كان كانت التي الذي هذا هذه ذلك مع او ثم كما بعد قبل عند كل بين حتى اذا قد لقد تم غير له لها لهم بها به عن حول نحو لدى اي ايضا فقط جدا حيث يكون تكون يتم الي علي عليه عليها فيه فيها ده دي دول كده لكن بس مش مفيش اه لا ايوه
""".split())


def normalize(tok):
    tok = AR_DIACRITICS.sub('', tok)
    tok = (tok.replace('أ', 'ا').replace('إ', 'ا').replace('آ', 'ا')
              .replace('ى', 'ي').replace('ؤ', 'و').replace('ئ', 'ي'))
    return tok.lower()


def tokenize(text):
    toks = [normalize(t) for t in TOKEN_RE.findall(text)]
    return [t for t in toks if len(t) > 1 and t not in STOP]


class SearchEngine:
    def __init__(self):
        self.docs = []          # list of dicts: course, page, chunk, text
        self.df = Counter()     # document frequency per term
        self.tf = []            # term frequency Counter per doc
        self.dl = []            # doc length
        self.avgdl = 0.0
        self.k1 = 1.5
        self.b = 0.75

    def add_doc(self, course, page, chunk, text):
        toks = tokenize(text)
        if not toks:
            return
        tf = Counter(toks)
        for t in tf:
            self.df[t] += 1
        self.docs.append({"course": course, "page": page, "chunk": chunk, "text": text})
        self.tf.append(tf)
        self.dl.append(len(toks))
        self.avgdl = sum(self.dl) / len(self.dl)

    def idf(self, term):
        n = self.df.get(term, 0)
        if n == 0:
            return 0.0
        N = len(self.docs)
        return math.log(1 + (N - n + 0.5) / (n + 0.5))

    def search(self, query, course=None, top_k=5):
        qtoks = [t for t in tokenize(query)]
        if not qtoks:
            return []
        scores = []
        for i, tf in enumerate(self.tf):
            if course and self.docs[i]["course"] != course:
                continue
            s = 0.0
            for t in qtoks:
                f = tf.get(t, 0)
                if f == 0:
                    continue
                idf = self.idf(t)
                denom = f + self.k1 * (1 - self.b + self.b * self.dl[i] / (self.avgdl or 1))
                s += idf * (f * (self.k1 + 1)) / denom
            if s > 0:
                scores.append((s, i))
        scores.sort(reverse=True)
        out = []
        for s, i in scores[:top_k]:
            d = dict(self.docs[i])
            d["score"] = round(s, 3)
            out.append(d)
        return out

    def save(self, path):
        data = {
            "docs": self.docs,
            "tf": [dict(c) for c in self.tf],
            "dl": self.dl,
            "avgdl": self.avgdl,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    @classmethod
    def load(cls, path):
        eng = cls()
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        eng.docs = data["docs"]
        eng.tf = [Counter(d) for d in data["tf"]]
        eng.dl = data["dl"]
        eng.avgdl = data["avgdl"]
        for tf in eng.tf:
            for t in tf:
                eng.df[t] += 1
        return eng


def chunk_pages(pages, max_chars=900, overlap=120):
    """pages: list of (page_no, text). Yields (page_no, chunk_idx, chunk_text)."""
    for page_no, text in pages:
        text = re.sub(r'\s+', ' ', text).strip()
        if len(text) < 40:
            continue
        start = 0
        idx = 0
        while start < len(text):
            end = min(start + max_chars, len(text))
            if end < len(text):
                # try to break at a sentence or word boundary
                cut = text.rfind('. ', start + max_chars // 2, end)
                if cut == -1:
                    cut = text.rfind(' ', start + max_chars // 2, end)
                if cut != -1:
                    end = cut + 1
            piece = text[start:end].strip()
            if piece:
                yield page_no, idx, piece
                idx += 1
            start = max(end - overlap, start + 1)
            if end >= len(text):
                break
