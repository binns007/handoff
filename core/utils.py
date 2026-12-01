import re

from django.conf import settings

PHONE_RE = re.compile(r"^\+?[0-9 ()\-.]{7,20}$")


def client_ip(request):
    if settings.TRUST_X_FORWARDED_FOR:
        fwd = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if fwd:
            return fwd.split(",")[0].strip() or None
    return request.META.get("REMOTE_ADDR") or None


def normalize_phone(value):
    """Return E.164 (assumes US for 10 digits) or None if it doesn't look like a phone number."""
    value = (value or "").strip()
    if not value:
        return ""
    if not PHONE_RE.match(value):
        return None
    digits = re.sub(r"\D", "", value)
    if value.startswith("+"):
        return f"+{digits}" if 8 <= len(digits) <= 15 else None
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return None
