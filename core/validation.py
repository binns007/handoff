"""Document and answer validation.

Policy (the "fool-proof" rule): a document is only auto-VERIFIED when we actually checked its content and
it passed. Anything we could not machine-check (photos, scans, always_review items) goes to a human
(NEEDS_REVIEW) and is never silently approved. Hard problems (wrong type, unreadable, expired) are
NEEDS_FIX with a plain-language message the recipient can act on.

Supported rules (per item, in `rules`):
  doc_type                    : what the document should be, in words. Used by the AI check when a key is set
  keywords_any / keywords_all : text the document must contain (PDFs with a text layer)
  expiry                      : latest date found must not be in the past
  min_pages                   : minimum PDF page count
  always_review               : always send to a person, even if all checks pass
  auto_approve                : integrity checks alone are enough (use sparingly)
  options                     : allowed answers for "choice" items
  format                      : pan, aadhaar, ifsc, gstin, phone, email, pincode, number (text answers)
  pattern / pattern_message   : regex for text answers (trusted callers only)
  not_future / not_past       : for "date" answers
Plug in your own validator with settings.VALIDATION_HOOKS: callables hook(item, data, kind, text) -> Result | None.
"""
import io
import re
from dataclasses import dataclass, field
from datetime import date

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils.module_loading import import_string

from .models import CHOICE, DATE, LONGTEXT, SIGNATURE, YESNO, ItemStatus
from .utils import normalize_phone

VERIFIED, NEEDS_FIX, NEEDS_REVIEW = ItemStatus.VERIFIED, ItemStatus.NEEDS_FIX, ItemStatus.NEEDS_REVIEW
EXT = {"pdf": "pdf", "png": "png", "jpg": "jpg"}
MIN_IMAGE_SIDE = 400
MIN_TEXT_CHARS = 40
HEIC_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis")

_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_D1 = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})\b")
_D2 = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_D3 = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})\b", re.I)


@dataclass
class Result:
    status: str
    message: str
    checks: list = field(default_factory=list)
    kind: str = ""
    value: str = ""  # the cleaned-up answer, for typed answers
    ai: dict = field(default_factory=dict)  # what the AI read, shown to reviewers only

    def as_dict(self):
        out = {"status": self.status, "message": self.message, "checks": self.checks, "kind": self.kind}
        if self.ai:
            out["ai"] = self.ai
        return out


def sniff(data: bytes):
    head = data[:1024]
    if b"%PDF-" in head:
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[4:8] == b"ftyp" and data[8:12] in HEIC_BRANDS:
        return "heic"
    return None


def normalize_upload(data: bytes):
    """Phones often send HEIC photos. Convert them to JPEG so every browser and reviewer can open them."""
    if sniff(data) != "heic":
        return data
    try:
        import pillow_heif
        from PIL import Image, ImageOps
        pillow_heif.register_heif_opener()
        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=90)
            return buf.getvalue()
    except Exception:
        return data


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


def validate_signature(data: bytes) -> Result:
    """A drawn signature arrives as a PNG. We only check that someone actually drew something."""
    checks = []
    if sniff(data) != "png":
        return _fix("We couldn't read that signature. Please sign again.", checks)
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            im = im.convert("RGBA")
            alpha = im.getchannel("A")
            if alpha.getextrema()[0] == 255:  # opaque background: count dark pixels instead
                ink = sum(im.convert("L").histogram()[:150])
            else:
                ink = sum(alpha.histogram()[40:])
    except Exception:
        return _fix("We couldn't read that signature. Please sign again.", checks)
    checks.append({"name": "signature drawn", "ok": ink >= 120, "detail": ""})
    if ink < 120:
        return _fix("Please sign in the box, then tap Save.", checks, "png")
    return Result(VERIFIED, "Signed. Thank you!", checks, "png")


def validate_document(item, data: bytes, today=None) -> Result:
    today = today or date.today()
    rules, checks = item.rules or {}, []
    if not data:
        return _fix("That file is empty. Please choose the file again.", checks)
    if getattr(item, "kind", "") == SIGNATURE:
        return validate_signature(data)
    kind = sniff(data)
    if kind == "heic":
        return _fix("We couldn't read this photo format. Please share it as a JPG or PNG, or a PDF.", checks)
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

    # AI reads what plain text extraction can't (photos, scans). Returns None when it isn't configured.
    try:
        from . import ai
        res = ai.check_document(item, data, kind, text, checks)
    except Exception:
        res = None
    if res:
        res.kind = kind
        return res

    for path in settings.VALIDATION_HOOKS:  # plug-in point for your own validators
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


# ---------------- Typed answers ----------------
_VD = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
       [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
       [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
       [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]]
_VP = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
       [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
       [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8]]


def verhoeff_ok(number: str) -> bool:
    """Check digit used by Aadhaar numbers."""
    c = 0
    for i, ch in enumerate(reversed(number)):
        c = _VD[c][_VP[i % 8][int(ch)]]
    return c == 0


def _f_pan(v):
    v = re.sub(r"\s", "", v).upper()
    return bool(re.fullmatch(r"[A-Z]{5}[0-9]{4}[A-Z]", v)), v


def _f_aadhaar(v):
    d = re.sub(r"[\s-]", "", v)
    ok = bool(re.fullmatch(r"[2-9][0-9]{11}", d)) and verhoeff_ok(d)
    return ok, (f"{d[:4]} {d[4:8]} {d[8:]}" if ok else v)


def _f_ifsc(v):
    v = re.sub(r"\s", "", v).upper()
    return bool(re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", v)), v


def _f_gstin(v):
    v = re.sub(r"\s", "", v).upper()
    return bool(re.fullmatch(r"[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]", v)), v


def _f_phone(v):
    p = normalize_phone(v)
    return bool(p), (p or v)


def _f_email(v):
    try:
        validate_email(v.strip())
        return True, v.strip().lower()
    except ValidationError:
        return False, v


def _f_pincode(v):
    v = re.sub(r"\s", "", v)
    return bool(re.fullmatch(r"[1-9][0-9]{5}", v)), v


def _f_number(v):
    v = v.strip().replace(",", "")
    return bool(re.fullmatch(r"-?\d+(\.\d+)?", v)), v


FORMATS = {
    "pan": (_f_pan, "That doesn't look like a PAN. It has 10 characters, like ABCDE1234F."),
    "aadhaar": (_f_aadhaar, "That Aadhaar number doesn't look right. It has 12 digits. Please check and try again."),
    "ifsc": (_f_ifsc, "That doesn't look like an IFSC code, like HDFC0001234."),
    "gstin": (_f_gstin, "That doesn't look like a GSTIN. It has 15 characters, like 22AAAAA0000A1Z5."),
    "phone": (_f_phone, "That doesn't look like a valid mobile number."),
    "email": (_f_email, "That doesn't look like an email address."),
    "pincode": (_f_pincode, "A PIN code has 6 digits."),
    "number": (_f_number, "Please enter a number."),
}


def validate_answer(item, value) -> Result:
    value = (value or "").strip()
    rules = item.rules or {}
    kind = item.kind
    if not value:
        return Result(NEEDS_FIX, "Please choose an answer." if kind in (CHOICE, YESNO) else "Please enter an answer.")
    limit = 2000 if kind == LONGTEXT else 500
    if len(value) > limit:
        return Result(NEEDS_FIX, f"That answer is too long. Please keep it under {limit} characters.")

    if kind == CHOICE:
        match = next((o for o in (rules.get("options") or []) if o.strip().lower() == value.lower()), None)
        if not match:
            return Result(NEEDS_FIX, "Please pick one of the options.")
        value = match
    elif kind == YESNO:
        if value.lower() not in ("yes", "no"):
            return Result(NEEDS_FIX, "Please answer yes or no.")
        value = value.capitalize()
    elif kind == DATE:
        try:
            d = date.fromisoformat(value)
        except ValueError:
            return Result(NEEDS_FIX, "Please pick a valid date.")
        if not 1900 <= d.year <= 2100:
            return Result(NEEDS_FIX, "That date doesn't look right.")
        today = date.today()
        if rules.get("not_future") and d > today:
            return Result(NEEDS_FIX, "This date can't be in the future.")
        if rules.get("not_past") and d < today:
            return Result(NEEDS_FIX, "This date can't be in the past.")
        value = d.isoformat()
    else:
        fmt = rules.get("format")
        if fmt in FORMATS:
            ok, value = FORMATS[fmt][0](value)
            if not ok:
                return Result(NEEDS_FIX, FORMATS[fmt][1])
        pattern = rules.get("pattern")
        if pattern:
            try:
                matched = re.fullmatch(pattern, value) is not None
            except re.error:
                matched = True  # a broken pattern must not lock the recipient out
            if not matched:
                return Result(NEEDS_FIX, rules.get("pattern_message", "That doesn't look right. Please check it and try again."))
    return Result(VERIFIED, "Thank you!", [{"name": "format", "ok": True, "detail": ""}], value=value)


validate_text = validate_answer  # older name
