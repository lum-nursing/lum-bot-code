# -*- coding: utf-8 -*-
"""Exam-date parsing (numeric + Arabic month names) and reminder text."""
import re
from datetime import date

AR_MONTHS = {
    "يناير": 1, "فبراير": 2, "مارس": 3, "ابريل": 4, "أبريل": 4, "مايو": 5,
    "يونيو": 6, "يونية": 6, "يوليو": 7, "يولية": 7, "اغسطس": 8, "أغسطس": 8,
    "سبتمبر": 9, "اكتوبر": 10, "أكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12,
}


def parse_exam_date(text, today=None):
    """'15/12', '15-12-2026', '15 ديسمبر' -> date. Raises ValueError."""
    today = today or date.today()
    text = text.strip()
    iso = re.fullmatch(r'(\d{4})\s*[/\-\.]\s*(\d{1,2})\s*[/\-\.]\s*(\d{1,2})', text)
    if iso:
        y, mo, d = int(iso.group(1)), int(iso.group(2)), int(iso.group(3))
        try:
            return date(y, mo, d)
        except ValueError:
            raise ValueError("تاريخ مش صح")
    m = re.fullmatch(r'(\d{1,2})\s*[/\-\.]\s*(\d{1,2})(?:\s*[/\-\.]\s*(\d{2,4}))?', text)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else None
        if y and y < 100:
            y += 2000
    else:
        m = re.fullmatch(r'(\d{1,2})\s+([ء-ي]+)(?:\s+(\d{4}))?', text)
        if not m or m.group(2) not in AR_MONTHS:
            raise ValueError("اكتب التاريخ زي: 15/12 أو 15 ديسمبر")
        d, mo = int(m.group(1)), AR_MONTHS[m.group(2)]
        y = int(m.group(3)) if m.group(3) else None
    if y is None:
        y = today.year
        try:
            if date(y, mo, d) < today:
                y += 1
        except ValueError:
            raise ValueError("تاريخ مش صح")
    try:
        return date(y, mo, d)
    except ValueError:
        raise ValueError("تاريخ مش صح")


def reminder_text(subject, days_left, date_str):
    if days_left > 0:
        d = f"فاضل {days_left} " + ("يوم" if days_left == 1 else "أيام" if days_left <= 10 else "يومًا")
    else:
        d = "النهاردة"
    if days_left == 7:
        return (f"⏳ أسبوع على امتحان *{subject}* ({date_str})!\n"
                f"وقت المراجعة الأولى: افتح الملف هنا واسأل في اللي مش ثابت 📚")
    if days_left == 3:
        return (f"⏳ ٣ أيام بس على امتحان *{subject}* ({date_str})!\n"
                f"ركز على الأجزاء اللي دكتور المادة بيقول عليها أسئلة امتحانات، واطلب كويز يقيس مستواك 💪")
    if days_left == 1:
        return (f"⏳ بكرة امتحان *{subject}*!\n"
                f"النهاردة مراجعة سريعة بالفلاش كاردز، ونوم بدري - السهر قبل الامتحان عدوك 😴")
    return (f"🏆 يوم الامتحان يا دكتور - *{subject}* النهاردة!\n"
            f"ريفيو سريع على الفلاش كاردز في السكة، وربنا يوفقك 💪")
