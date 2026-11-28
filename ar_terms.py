# -*- coding: utf-8 -*-
"""Arabic -> English medical term expansion so Egyptian-student queries find
English book content. Applied to the search query (both forms are searched)."""

AR_EN = {
    "رحم": "uterus", "الرحم": "uterus", "مشيمة": "placenta", "جنين": "fetus",
    "مخاض": "labor", "ولادة": "delivery labor", "حمل": "pregnancy", "حامل": "pregnant",
    "عنق الرحم": "cervix", "قناة فالوب": "fallopian tube", "مبيض": "ovary",
    "دورة شهرية": "menstrual cycle", "تبويض": "ovulation", "إجهاض": "abortion miscarriage",
    "نزيف": "bleeding hemorrhage", "ضغط": "blood pressure hypertension",
    "ارتعاج": "eclampsia", "تسمم الحمل": "preeclampsia", "سكر الحمل": "gestational diabetes",
    "أنيميا": "anemia", "انيميا": "anemia", "الولادة الطبيعية": "normal vaginal delivery",
    "قيصرية": "cesarean section", "مولود": "newborn", "رضاعة": "breastfeeding lactation",
    "نفاس": "puerperium postpartum", "سدى": "lochia", "ماء الراس": "amniotic fluid",
    "حوض": "pelvis", "مبيضين": "ovaries", "هرمون": "hormone",
    "استروجين": "estrogen", "بروجستيرون": "progesterone",
    "عدوى": "infection", "غسيل الايدين": "hand washing hand hygiene",
    "غسل اليدين": "hand washing hand hygiene", "قسطرة": "catheter",
    "علامات حيوية": "vital signs", "جرعة": "dose", "تقييم": "assessment evaluation",
    "جودة": "quality", "سلامة": "safety", "حادثة": "incident",
    "معلوماتية": "informatics", "سجل طبي": "health record EHR",
    "تدريس": "teaching", "تعلم": "learning", "منهج": "curriculum",
    "محاضرة": "lecture", "امتحان": "exam test", "بحث علمي": "research",
    "عينة": "sample", "متغير": "variable", "فرضية": "hypothesis",
    "تمريض": "nursing", "ممرضة": "nurse", "مريض": "patient",
    "تشريح": "anatomy", "ألم": "pain", "حمى": "fever",
}


import re

AL_PREFIX = re.compile(r'\bال')


def _norm_ar(text):
    """Strip the Arabic definite article from word starts so key matching
    works for السجل الطبي / سجل طبي alike."""
    return AL_PREFIX.sub('', text)


def expand_query(text):
    """Append English equivalents of any Arabic terms found in the query."""
    extras = []
    norm_text = _norm_ar(text)
    for ar, en in AR_EN.items():
        if ar in text or _norm_ar(ar) in norm_text:
            extras.append(en)
    if extras:
        return text + " " + " ".join(dict.fromkeys(extras))
    return text
