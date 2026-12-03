import re

from django.conf import settings

PHONE_RE = re.compile(r"^\+?[0-9 ()\-.]{7,20}$")


def client_ip(request):
    if settings.TRUST_X_FORWARDED_FOR:
        fwd = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if fwd:
            return fwd.split(",")[0].strip() or None
    return request.META.get("REMOTE_ADDR") or None


def normalize_phone(value, region=None):
    """Return E.164, "" for blank, or None if it doesn't look like a phone number.

    Numbers with a + are accepted as they are. Bare numbers are read using DEFAULT_COUNTRY (IN or US).
    """
    value = (value or "").strip()
    if not value:
        return ""
    if not PHONE_RE.match(value):
        return None
    digits = re.sub(r"\D", "", value)
    if value.startswith("+"):
        return f"+{digits}" if 8 <= len(digits) <= 15 else None
    region = (region or settings.DEFAULT_COUNTRY).upper()
    if region == "IN":
        if len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        return f"+91{digits}" if len(digits) == 10 and digits[0] in "6789" else None
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return None


def phone_hint():
    return "like 98765 43210" if settings.DEFAULT_COUNTRY.upper() == "IN" else "like 555 123 4567"


def initials(name):
    parts = [p for p in re.split(r"\s+", (name or "").strip()) if p]
    return ("".join(p[0] for p in parts[:2]) or "?").upper()
