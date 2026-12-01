"""Document validation.

Policy (the "fool-proof" rule): a document is only auto-VERIFIED when we actually checked its content and
it passed. Anything we could not machine-check (photos, scans, always_review items) goes to a human
(NEEDS_REVIEW) and is never silently approved. Hard problems (wrong type, unreadable, expired) are
NEEDS_FIX with a plain-language message the recipient can act on.

Supported rules (per item, in `rules`):
  keywords_any / keywords_all : text the document must contain (PDFs with a text layer)
  expiry                      : latest date found must not be in the past
  min_pages                   : minimum PDF page count
  always_review               : always send to a person, even if all checks pass
  auto_approve                : integrity checks alone are enough (use sparingly)
  pattern / pattern_message   : regex for text answers
Plug in your own (e.g. AI/OCR) validator with settings.VALIDATION_HOOKS: callables
hook(item, data, kind, text) -> Result | None.
"""
import io
import re
from dataclasses import dataclass, field
from datetime import date

from django.conf import settings
from django.utils.module_loading import import_string

from .models import ItemStatus

VERIFIED, NEEDS_FIX, NEEDS_REVIEW = ItemStatus.VERIFIED, ItemStatus.NEEDS_FIX, ItemStatus.NEEDS_REVIEW
EXT = {"pdf": "pdf", "png": "png", "jpg": "jpg"}
MIN_IMAGE_SIDE = 400
MIN_TEXT_CHARS = 40

_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_D1 = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b")
_D2 = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_D3 = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})\b", re.I)


@dataclass
class Result:
    status: str
    message: str
    checks: list = field(default_factory=list)
    kind: str = ""

    def as_dict(self):
        return {"status": self.status, "message": self.message, "checks": self.checks, "kind": self.kind}


def sniff(data: bytes):
    head = data[:1024]
    if b"%PDF-" in head:
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    return None


def find_dates(text):
    found = []

    def add(y, m, d):
        try:
            y = int(y)
            y = y + 2000 if y < 100 else y
            found.append(date(y, int(m), int(d)))
        except ValueError:
            pass

    for m, d, y in _D1.findall(text):
        add(y, m, d)
    for y, m, d in _D2.findall(text):
        add(y, m, d)
    for mon, d, y in _D3.findall(text):
        add(y, _MONTHS[mon[:3].lower()], d)
    return [d for d in found if 1990 <= d.year <= 2100]


def _fix(msg, checks, kind=""):
    return Result(NEEDS_FIX, msg, checks, kind)


def _pdf(data):
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data), strict=False)
    if reader.is_encrypted:
        return None, 0, "locked"
    pages = len(reader.pages)
    text = []
    for page in reader.pages[:15]:
        try:
            text.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n".join(text), pages, None


def validate_document(item, data: bytes, today=None) -> Result:
    today = today or date.today()
    rules, checks = item.rules or {}, []
    if not data:
        return _fix("That file is empty. Please choose the file again.", checks)
    kind = sniff(data)
    if not kind:
        return _fix("We can only read PDF, JPG or PNG files. Please upload one of those.", checks)
    checks.append({"name": "file type", "ok": True, "detail": kind})

    text, pages = "", 1
    try:
        if kind == "pdf":
            text, pages, err = _pdf(data)
            if err:
                return _fix("This PDF is password protected. Please upload an unlocked copy.", checks, kind)
            if pages < 1:
                return _fix("This PDF has no pages. Please upload it again.", checks, kind)
        else:
            from PIL import Image
            with Image.open(io.BytesIO(data)) as im:
                im.verify()
            with Image.open(io.BytesIO(data)) as im:
                if min(im.size) < MIN_IMAGE_SIDE:
                    return _fix("This image is too small to read. Please retake it closer, in good light.", checks, kind)
    except Exception:
        return _fix("We couldn't open this file. It may be damaged. Please upload it again.", checks, kind)
    checks.append({"name": "readable", "ok": True, "detail": f"{pages} page(s)" if kind == "pdf" else "image"})

    for path in settings.VALIDATION_HOOKS:  # plug-in point for AI / OCR validators
        try:
            res = import_string(path)(item, data, kind, text)
        except Exception:
            res = None  # a broken hook must never break uploads; fall back to built-in policy
        if res:
            res.kind = kind
            return res

    label = item.label
    content_rules = bool(rules.get("keywords_any") or rules.get("keywords_all") or rules.get("expiry") or rules.get("min_pages"))
    machine_checked = False
    if kind == "pdf" and len((text or "").strip()) >= MIN_TEXT_CHARS:
        low = text.lower()
        if rules.get("keywords_any"):
            ok = any(k.lower() in low for k in rules["keywords_any"])
            checks.append({"name": "document type", "ok": ok, "detail": ""})
            if not ok:
                return _fix(f"This doesn't look like the {label} we asked for. Please upload the right document.", checks, kind)
        if rules.get("keywords_all"):
            ok = all(k.lower() in low for k in rules["keywords_all"])
            checks.append({"name": "required content", "ok": ok, "detail": ""})
            if not ok:
                return _fix(f"This is missing information we need for the {label}. Please upload the complete document.", checks, kind)
        if rules.get("min_pages") and pages < int(rules["min_pages"]):
            checks.append({"name": "page count", "ok": False, "detail": f"{pages}"})
            return _fix(f"This looks incomplete. We expected at least {rules['min_pages']} pages.", checks, kind)
        if rules.get("expiry"):
            dates = find_dates(text)
            if not dates:
                checks.append({"name": "expiry", "ok": None, "detail": "no date found"})
                return Result(NEEDS_REVIEW, "Received. A person will confirm the dates.", checks, kind)
            latest = max(dates)
            ok = latest >= today
            checks.append({"name": "not expired", "ok": ok, "detail": latest.isoformat()})
            if not ok:
                return _fix(f"This looks expired (latest date {latest:%b %d, %Y}). Please upload the current one.", checks, kind)
        machine_checked = content_rules
    else:
        if content_rules:
            checks.append({"name": "content", "ok": None, "detail": "not machine-readable"})

    if rules.get("always_review"):
        return Result(NEEDS_REVIEW, "Looks good. A person will take a quick look.", checks, kind)
    if machine_checked or (rules.get("auto_approve") and not content_rules):
        return Result(VERIFIED, "Verified. Thank you!", checks, kind)
    return Result(NEEDS_REVIEW, "Received. A person will review it.", checks, kind)


def validate_text(item, value) -> Result:
    value = (value or "").strip()
    rules = item.rules or {}
    if not value:
        return Result(NEEDS_FIX, "Please enter an answer.")
    if len(value) > 500:
        return Result(NEEDS_FIX, "That answer is too long. Please keep it under 500 characters.")
    pattern = rules.get("pattern")
    if pattern and not re.fullmatch(pattern, value):
        return Result(NEEDS_FIX, rules.get("pattern_message", "That doesn't look right. Please check it and try again."))
    return Result(VERIFIED, "Thank you!", [{"name": "format", "ok": True, "detail": ""}])
