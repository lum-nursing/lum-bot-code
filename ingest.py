# -*- coding: utf-8 -*-
"""
Indexing pipeline. Text extraction via PyMuPDF (pure pip - no poppler needed
on the host), one page at a time so every chunk keeps its book page number.

Library use:
  from ingest import index_pdf_into
  info = index_pdf_into(engine, path, course_id, display_name)

CLI:
  python3 ingest.py                       # rebuild index from config.json courses
  python3 ingest.py --out INDEX_PATH      # rebuild to a specific index file
"""
import json
import os
import sys

import fitz  # PyMuPDF

from search_engine import SearchEngine, chunk_pages

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
PDF_DIR = os.path.join(DATA, "pdfs")
INDEX_PATH = os.path.join(DATA, "index.json")
COURSES_PATH = os.path.join(DATA, "courses_index.json")
CONFIG_PATH = os.path.join(BASE, "config.json")


def pdf_pages(pdf_path):
    src = fitz.open(pdf_path)
    pages = []
    for i in range(src.page_count):
        text = src.load_page(i).get_text("text").strip()
        pages.append((i + 1, text))
    src.close()
    return pages


def index_pdf_into(engine, pdf_path, course_id, display_name=""):
    """Add one PDF's pages to an existing engine. Returns {pages, chunks}."""
    pages = pdf_pages(pdf_path)
    n = 0
    for page_no, chunk_idx, chunk_text in chunk_pages(pages):
        engine.add_doc(course_id, page_no, chunk_idx, chunk_text)
        n += 1
    return {"pages": len(pages), "chunks": n, "name": display_name}


def remove_course(engine, course_id):
    from collections import Counter
    from search_engine import tokenize
    engine.docs = [d for d in engine.docs if d["course"] != course_id]
    engine.tf, engine.dl, engine.df = [], [], Counter()
    for d in engine.docs:
        tf = Counter(tokenize(d["text"]))
        for t in tf:
            engine.df[t] += 1
        engine.tf.append(tf)
        engine.dl.append(sum(tf.values()))
    engine.avgdl = sum(engine.dl) / max(len(engine.dl), 1)


def main():
    out_path = INDEX_PATH
    if "--out" in sys.argv:
        i = sys.argv.index("--out")
        out_path = sys.argv[i + 1]
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)

    eng = SearchEngine()
    courses_meta = {}
    for course in cfg.get("courses", []):
        cid = course["id"]
        pdf = os.path.join(PDF_DIR, course["file"])
        if not os.path.exists(pdf):
            print(f"[skip] {cid}: no file ({course['file']})")
            continue
        info = index_pdf_into(eng, pdf, cid, course["name"])
        courses_meta[cid] = {"pages": info["pages"], "chunks": info["chunks"],
                             "name": course["name"], "emoji": course.get("emoji", "📚")}
        print(f"[ok] {cid}: {info['pages']} pages -> {info['chunks']} chunks")

    os.makedirs(DATA, exist_ok=True)
    eng.save(out_path)
    if out_path == INDEX_PATH:
        with open(COURSES_PATH, "w", encoding="utf-8") as f:
            json.dump(courses_meta, f, ensure_ascii=False, indent=2)
    print(f"index saved: {len(eng.docs)} chunks -> {out_path}")


if __name__ == "__main__":
    main()
