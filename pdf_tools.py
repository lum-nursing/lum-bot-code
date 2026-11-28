# -*- coding: utf-8 -*-
"""PDF toolbox for students, built on PyMuPDF (fitz). Pure pip, no system deps."""
import os
import re

import fitz  # PyMuPDF


def parse_page_spec(spec, page_count):
    """'1-3,5,8-10' -> sorted list of 0-based page indices. Raises ValueError."""
    pages = set()
    for part in re.split(r'[،,\s]+', spec.strip()):
        if not part:
            continue
        m = re.fullmatch(r'(\d+)(?:-(\d+))?', part)
        if not m:
            raise ValueError(f"صيغة مش مفهومة: {part}")
        a = int(m.group(1))
        b = int(m.group(2) or a)
        if a < 1 or b > page_count or a > b:
            raise ValueError(f"الصفحات لازم تبقى بين 1 و {page_count}")
        pages.update(range(a - 1, b))
    if not pages:
        raise ValueError("مفيش صفحات اتختارت")
    return sorted(pages)


def merge_pdfs(paths, out_path):
    out = fitz.open()
    for p in paths:
        src = fitz.open(p)
        out.insert_pdf(src)
        src.close()
    out.save(out_path, garbage=3, deflate=True)
    out.close()
    return os.path.getsize(out_path)


def extract_pages(path, spec, out_path):
    src = fitz.open(path)
    pages = parse_page_spec(spec, src.page_count)
    src.select(pages)
    src.save(out_path, garbage=4, deflate=True)
    n = src.page_count
    src.close()
    return n, os.path.getsize(out_path)


def compress_pdf(path, out_path):
    src = fitz.open(path)
    src.save(out_path, garbage=4, deflate=True, clean=True)
    src.close()
    return os.path.getsize(path), os.path.getsize(out_path)


def page_to_png(path, page_no, out_path, dpi=130):
    src = fitz.open(path)
    page = src.load_page(page_no)
    pix = page.get_pixmap(dpi=dpi)
    pix.save(out_path)
    src.close()
    return os.path.getsize(out_path)


def page_count(path):
    src = fitz.open(path)
    n = src.page_count
    src.close()
    return n


def delete_pages(path, spec, out_path):
    src = fitz.open(path)
    pages = set(parse_page_spec(spec, src.page_count))
    if len(pages) >= src.page_count:
        src.close()
        raise ValueError("مينفعش تمسح كل الصفحات 😅")
    keep = [i for i in range(src.page_count) if i not in pages]
    src.select(keep)
    src.save(out_path, garbage=4, deflate=True)
    src.close()
    return os.path.getsize(out_path)


def parse_order_spec(spec, page_count):
    """Full new order like '3,1,2,4-6' -> 0-based permutation of all pages."""
    order = []
    for part in re.split(r'[،,\s]+', spec.strip()):
        if not part:
            continue
        m = re.fullmatch(r'(\d+)(?:-(\d+))?', part)
        if not m:
            raise ValueError(f"صيغة مش مفهومة: {part}")
        a = int(m.group(1)); b = int(m.group(2) or a)
        if a < 1 or b > page_count or a > b:
            raise ValueError(f"الصفحات لازم تبقى بين 1 و {page_count}")
        order.extend(range(a - 1, b))
    if sorted(order) != list(range(page_count)):
        raise ValueError(f"الترتيب لازم يغطي كل الصفحات من 1 لـ {page_count} مرة واحدة بالظبط")
    return order


def reorder_pages(path, spec, out_path):
    src = fitz.open(path)
    order = parse_order_spec(spec, src.page_count)
    src.select(order)
    src.save(out_path, garbage=4, deflate=True)
    src.close()
    return os.path.getsize(out_path)


def rotate_pages(path, spec, angle, out_path):
    src = fitz.open(path)
    if spec.strip().lower() in ("all", "كل", "الكل"):
        pages = range(src.page_count)
    else:
        pages = parse_page_spec(spec, src.page_count)
    for i in pages:
        page = src.load_page(i)
        page.set_rotation((page.rotation + angle) % 360)
    src.save(out_path, garbage=3, deflate=True)
    src.close()
    return os.path.getsize(out_path)


def add_page_numbers(path, out_path):
    src = fitz.open(path)
    n = src.page_count
    for i in range(n):
        page = src.load_page(i)
        r = page.rect
        page.insert_text((r.width / 2 - 12, r.height - 20), f"{i+1} / {n}",
                         fontsize=9, color=(0.35, 0.35, 0.35))
    src.save(out_path, garbage=3, deflate=True)
    src.close()
    return os.path.getsize(out_path)


def add_watermark(path, text, out_path):
    src = fitz.open(path)
    for i in range(src.page_count):
        page = src.load_page(i)
        r = page.rect
        fs = max(28, min(54, int(r.width / max(len(text) * 0.6, 8))))
        for frac in (0.3, 0.55, 0.8):
            try:
                page.insert_text((r.width * 0.12, r.height * frac), text,
                                 fontsize=fs, color=(0.6, 0.6, 0.6),
                                 fill_opacity=0.22, overlay=True)
            except TypeError:
                page.insert_text((r.width * 0.12, r.height * frac), text,
                                 fontsize=fs, color=(0.8, 0.8, 0.8), overlay=True)
    src.save(out_path, garbage=4, deflate=True)
    src.close()
    return os.path.getsize(out_path)


def lock_pdf(path, password, out_path):
    src = fitz.open(path)
    src.save(out_path, encryption=fitz.PDF_ENCRYPT_AES_256,
             user_pw=password, owner_pw=password)
    src.close()
    return os.path.getsize(out_path)


def unlock_pdf(path, password, out_path):
    src = fitz.open(path)
    if src.needs_pass:
        if not src.authenticate(password):
            src.close()
            raise ValueError("الرمز السري غلط")
    src.save(out_path, encryption=fitz.PDF_ENCRYPT_NONE)
    src.close()
    return os.path.getsize(out_path)


def extract_text(path, out_txt):
    src = fitz.open(path)
    with open(out_txt, "w", encoding="utf-8") as f:
        for i in range(src.page_count):
            f.write(f"\n===== صفحة {i+1} =====\n")
            f.write(src.load_page(i).get_text("text"))
    src.close()
    return os.path.getsize(out_txt)


def pdf_to_docx(path, out_path):
    from docx import Document
    src = fitz.open(path)
    doc = Document()
    for i in range(src.page_count):
        doc.add_heading(f"صفحة {i+1}", level=2)
        for para in src.load_page(i).get_text("text").split("\n"):
            if para.strip():
                doc.add_paragraph(para)
    src.close()
    doc.save(out_path)
    return os.path.getsize(out_path)


def pdf_to_pptx(path, out_path, max_slides=30):
    from pptx import Presentation
    from pptx.util import Inches
    src = fitz.open(path)
    prs = Presentation()
    blank = prs.slide_layouts[6]
    n = min(src.page_count, max_slides)
    for i in range(n):
        pix = src.load_page(i).get_pixmap(dpi=110)
        img = out_path + f"_tmp{i}.png"
        pix.save(img)
        slide = prs.slides.add_slide(blank)
        slide.shapes.add_picture(img, Inches(0.4), Inches(0.3), height=Inches(6.9))
        os.remove(img)
    src.close()
    prs.save(out_path)
    return n, os.path.getsize(out_path)


def images_to_pdf(paths, out_path):
    out = fitz.open()
    for p in paths:
        img = fitz.open(p)
        rect = img[0].rect
        page = out.new_page(width=rect.width, height=rect.height)
        page.insert_image(rect, filename=p)
        img.close()
    out.save(out_path, garbage=3, deflate=True)
    out.close()
    return os.path.getsize(out_path)


def office_to_pdf_available():
    import shutil
    return bool(shutil.which("soffice") or shutil.which("libreoffice"))


def office_to_pdf(path, out_dir):
    import shutil, subprocess
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        raise RuntimeError("LibreOffice مش متسطب على السيرفر")
    subprocess.run([exe, "--headless", "--convert-to", "pdf", "--outdir", out_dir, path],
                   check=True, capture_output=True, timeout=180)
    out = os.path.join(out_dir, os.path.splitext(os.path.basename(path))[0] + ".pdf")
    if not os.path.exists(out):
        raise RuntimeError("التحويل فشل")
    return out, os.path.getsize(out)
