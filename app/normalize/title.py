"""Seniority, employment type and a cleaned title for grouping (04 §2-3). Only what the title says; never a default level."""

import re

from app.normalize.gazetteer import fold
from app.normalize.location import resolve_one

GENDER = re.compile(
    r"[(\[]\s*(?:[mfwdxhig*]\s*[/|,\s-]\s*){1,3}[mfwdxhinga*]+\.?\s*[)\]]|[(\[]\s*(?:all genders?|gn|alle geschlechter)\s*[)\]]|"
    r"\b[mw]/[wf]/[dx]\b|\bh/f\b|\bf/h\b|[:*_]in(?:nen)?\b",
    re.I,
)
REQUISITION = re.compile(
    r"#LI-\w+|[(\[]?\b(?:JR|REQ|R|Job ID|ID|Req(?:uisition)?)[-_:# ]*\d{3,}\b[)\]]?|[(\[]\s*#?\d{4,}\s*[)\]]", re.I
)
ABBREVIATIONS = [
    (re.compile(p, re.I), full)
    for p, full in [
        (r"\bsr\b\.?", "senior"), (r"\bjr\b\.?", "junior"), (r"\bengr?\b\.?", "engineer"), (r"\bmgr\b\.?", "manager"),
        (r"\bswe\b", "software engineer"), (r"\bsde\b", "software engineer"), (r"\bdir\b\.", "director"),
        (r"\bassoc\b\.?", "associate"), (r"\basst\b\.?", "assistant"), (r"\bfull[- ]stack\b", "fullstack"),
        (r"\bfront[- ]end\b", "frontend"), (r"\bback[- ]end\b", "backend"),
    ]
]  # fmt: skip

# Manager titles that name a craft, not people management. "Senior Product Manager" is senior, not manager.
CRAFT_MANAGER = (
    r"account|accounts|product|project|program|programme|success|customer success|community|case|care|partner|partnerships?|"
    r"campaign|content|media|social media|relationship|territory|category|event|events|release|brand|lifecycle|portfolio|"
    r"alliance|alliances|growth|digital|performance|channel|crm|seo|delivery|engagement|implementation|onboarding|contract|contracts|"
    r"development|enablement|proposal|bid|change|grants?|property|marketing|influencer|affiliate"
)
TECH = (
    r"engineer\w*|scientist|developer|designer|researcher|architect|analyst|programmer|data|software|machine|ml|ai|"
    r"product|backend|frontend|fullstack|platform|security|site|infrastructure|mechanical|electrical|hardware|firmware|"
    r"systems?|research|technical|technologist|android|ios|mobile|devops|cloud|network|embedded|robotics|solutions?"
)


def _c(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.I)


# (level, pattern, words that may be dropped from the grouping title). First match wins.
LEVELS: list[tuple[str, re.Pattern]] = [
    ("intern", _c(r"\b(intern|interns|internships?|praktikant(?:in)?|praktikum|werkstudent(?:in)?|stagiaire|alternance|alternant|"
                  r"becari[oa]|pr[áa]cticas|stagiair|praktik|tirocinio|(?:industrial|student|summer) placement|placement year|"
                  r"co-?op (?:student|intern)|(?:student|summer|fall|spring|winter) co-?op|working student)\b")),
    ("vp", _c(r"\b(vp|svp|evp|avp|vice[- ]president|vice-pr[ée]sident\w*|vicepresident[ea]|bereichsleit(?:er|ung|erin))\b")),
    ("executive", _c(r"(?:^|[(/&] ?|\bfield )(?:ceo|cto|cfo|coo|cmo|cpo|ciso)\b(?! insights)|\b(chief(?: [\w&,]+){1,4} officer|"
                     r"gesch[äa]ftsf[üu]hrer(?:in)?|vorstand|(?:directeur|directrice) g[ée]n[ée]rale?|"
                     r"^president|president (?:and|&) \w+|managing director|general counsel)\b")),
    ("director", _c(r"\b((?<!art )(?<!creative )(?<!funeral )director|head of|direktor(?:in)?|"
                  r"directeur|directrice|(?:group|deputy|regional|global|department) head|head(?=$|,| -))\b")),
    ("manager", _c(r"\b(manager|teamleit(?:er|ung|erin)|leiter(?:in)?|"
                   r"responsable|chef d['e ]\w+|jef[ea] de|supervisor)\b")),
    ("principal", _c(rf"\b((?<!assistant )(?<!vice )(?<!school )principal|distinguished(?= (?:{TECH})\b))\b")),
    ("staff", _c(rf"\bstaff\+?(?= (?:[\w/&+.-]+ ){{0,3}}?(?:{TECH})\b)|(?<=engineer )staff\b|(?<=engineer, )staff\b|"
                 r"\bmember of technical staff\b")),
    ("lead", _c(r"\b((?:tech(?:nical)?|team) lead|lead(?! (?:gen|generation|qualif\w+|management|nurtur\w+|source)\b)|l[íi]der)\b")),
    ("senior", _c(r"\b(senior|seni[oó]r|confirm[ée]e?|iii)\b(?! (?:living|care|citizens?|home|community|communities|center|housing|"
                  r"advantage|services)\b)")),
    ("mid", _c(r"\b(mid[- ]?level|mid[- ]senior|intermediate|mid(?![- ]\w))\b")),
    ("junior", _c(r"\b(junior|d[ée]butante?)\b")),
    ("entry", _c(r"\b(entry[- ]level|new grad(?:uate)?s?|recent graduates?|graduate(?! (?:school|program manager|admissions?|medical|"
                 r"education|studies)\b)|early[- ]careers?|trainee|apprentice(?:ship)?|berufseinsteiger|nyutexaminerad|"
                 r"auszubildende[r]?|ausbildung|university grad(?:uate)?)\b")),
]  # fmt: skip
NOT_A_LEVEL = _c(r"\b(chief of staff|executive assistant|assistant to|personal assistant|administrative assistant|"
                 r"assistant director|executive business partner)\b")  # fmt: skip
CRAFT_ONLY = _c(rf"\b(?:{CRAFT_MANAGER})\s+manager\b")
DROPPABLE = {"principal", "staff", "lead", "senior", "mid", "junior"}  # adjectives; "engineering manager" keeps its noun

WORK_MODE = _c(r"^(?:fully |100% )?(?:remote(?:ly)?|hybrid|on-?\s?site|in[- ]office|home ?office|work from home|wfh|remote[- ]first|"
               r"remoto|remote ok|remote eligible)(?: ok| eligible)?$")  # fmt: skip
EMPLOYMENT = [
    ("working_student", _c(r"\b(working student|werkstudent(?:in)?)\b")),
    ("internship", _c(r"\b(intern|interns|internships?|praktikum|praktikant(?:in)?|stagiaire|becari[oa]|stagiair|co-?op (?:student|intern))\b")),
    ("apprenticeship", _c(r"\b(apprentice(?:ship)?|ausbildung|auszubildende[r]?|alternance|alternant)\b")),
    ("part_time", _c(r"\b(part[- ]time|teilzeit|temps partiel|media jornada)\b")),
    ("full_time", _c(r"\b(full[- ]time|vollzeit|temps plein)\b")),
    ("contract", _c(r"(?:[(\[,–-]\s*|^)(?:\d+[- ]months? )?(contract|contractor|freelance|fixed[- ]term(?: contract)?|ftc|cdd|befristet)\b")),
    ("temporary", _c(r"\b(temporary|seasonal|temp|maternity cover|parental leave cover)\b")),
    ("volunteer", _c(r"\bvolunteer\b(?! (?:coordinator|manager|program))")),
]  # fmt: skip
STATED = [  # what sources write in their own employment type field
    ("internship", _c(r"intern|praktik|stage\b|co-?op")),
    ("working_student", _c(r"working student|werkstudent")),
    ("apprenticeship", _c(r"apprentic|ausbildung|alternance")),
    ("part_time", _c(r"part[- ]?time|teilzeit|temps partiel")),
    ("full_time", _c(r"full[- ]?time|vollzeit|temps plein|permanent|regular|cdi\b|unbefristet|salaried")),
    ("temporary", _c(r"(?<!non-)temporary|\btemp\b|seasonal")),
    ("contract", _c(r"contract|freelance|fixed[- ]term|consult|cdd\b|\bb2b\b|befristet(?<!unbefristet)")),
    ("volunteer", _c(r"volunteer")),
]  # fmt: skip

EVERGREEN = _c(r"\b(talent (?:pool|community|network)|general (?:application|interest|consideration)|future (?:opportunit|opening|role)\w*|"
               r"expression of interest|speculative application|initiativbewerbung|open application|don'?t see (?:a|the|your)|"
               r"join our (?:talent|team)|candidature spontan[ée]e)\b")  # fmt: skip
SUSPICIOUS = _c(r"https?://|www\.|[\w.+-]+@[\w-]+\.\w+|(?:\+\d[\d ()-]{8,}\d)")


def seniority(title: str) -> str:
    text = expand(title)
    if NOT_A_LEVEL.search(text):
        return "unknown"
    people = CRAFT_ONLY.sub(" ", text)  # what is left if craft titles don't count as managers
    for level, rx in LEVELS:
        if rx.search(people if level == "manager" else text):
            return level
    return "unknown"


def employment_types(title: str, stated: str | None) -> list[str]:
    found = [t for t, rx in STATED if stated and rx.search(stated)]
    found += [t for t, rx in EMPLOYMENT if rx.search(title)]
    return list(dict.fromkeys(found))


def title_workplace(title: str) -> str | None:
    """Only a part of its own after the job name, like '(Remote)' or '- Hybrid, Berlin'. Not 'Remote Support Technician'."""
    for part in _parts(title)[1:]:
        p = part.strip().lower()
        if WORK_MODE.match(p) or (re.match(r"(remote|hybrid)\b", p) and len(p.split()) <= 3):
            if "hybrid" in p:
                return "hybrid"
            return "onsite" if re.search(r"site|office", p) and "home" not in p else "remote"
    return None


def expand(title: str) -> str:
    text = REQUISITION.sub(" ", GENDER.sub(" ", title))
    for rx, full in ABBREVIATIONS:
        text = rx.sub(full, text)
    return " ".join(text.split())


def normalize_title(title: str, level: str, place_ids: set[int]) -> str:
    """The grouping form: no gender markers, ids, level word, work mode, or a location the job already lists."""
    head, *rest = _parts(expand(title)) or [title]
    kept = [head]
    for part in rest:
        text = part.strip()
        if not text or WORK_MODE.match(text):
            continue
        place = resolve_one(text)
        if place and place.id in place_ids:
            continue
        kept.append(text)
    text = " ".join(kept)
    if level in DROPPABLE:
        text = dict(LEVELS)[level].sub(" ", text, count=1)
    return fold(text) or fold(title) or title.lower()


def _parts(title: str) -> list[str]:
    """'Engineer (Remote) - Berlin' -> ['Engineer', 'Remote', 'Berlin']"""
    return [p for p in re.split(r"\s+[-–—|]+\s+|\s*[()\[\]|]\s*|\s*,\s+|\s+@\s+", title) if p and p.strip()]


def quality_flags(title: str) -> list[str]:
    flags = []
    if EVERGREEN.search(title):
        flags.append("evergreen")
    if SUSPICIOUS.search(title):
        flags.append("title_suspicious")
    return flags
