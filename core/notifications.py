import base64
import logging
import urllib.parse
import urllib.request

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

log = logging.getLogger(__name__)


def send_email(to, subject, body, html=None):
    if not to:
        return False
    try:
        msg = EmailMultiAlternatives(subject, body, settings.DEFAULT_FROM_EMAIL, [to])
        if html:
            msg.attach_alternative(html, "text/html")
        msg.send(fail_silently=False)
        return True
    except Exception:
        log.exception("email to %s failed", to)
        return False


def send_sms(to, body):
    if not to:
        return False
    if settings.SMS_BACKEND == "console":
        log.info("SMS to %s: %s", to, body)
        return True
    if settings.SMS_BACKEND == "twilio":
        try:
            sid = settings.TWILIO_ACCOUNT_SID
            data = urllib.parse.urlencode({"To": to, "From": settings.TWILIO_FROM_NUMBER, "Body": body}).encode()
            req = urllib.request.Request(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json", data=data)
            auth = base64.b64encode(f"{sid}:{settings.TWILIO_AUTH_TOKEN}".encode()).decode()
            req.add_header("Authorization", f"Basic {auth}")
            with urllib.request.urlopen(req, timeout=10) as resp:
                return 200 <= resp.status < 300
        except Exception:
            log.exception("sms to %s failed", to)
            return False
    log.error("unknown SMS_BACKEND %r", settings.SMS_BACKEND)
    return False


def request_link(req):
    return f"{settings.SITE_URL}/r/{req.token}/"


def share_text(req):
    return f"Hi {req.recipient_name}, {req.org.name} needs a few things from you ({req.title}). It takes a few minutes on your phone, no account needed: {request_link(req)}"


def whatsapp_link(req):
    """wa.me link that opens WhatsApp with the invite ready to send (to their number when we have it)."""
    phone = "".join(c for c in req.recipient_phone if c.isdigit())
    return f"https://wa.me/{phone}?text={urllib.parse.quote(share_text(req))}"


def notify_recipient(req, kind="invite", note=""):
    """Send the secure link by email and/or text. Returns True if at least one channel succeeded."""
    org = req.org.name
    link = request_link(req)
    if kind == "invite":
        subject, lead = f"{org} needs a few things from you", f"{org} asked for a few items: {req.title}."
    else:
        subject, lead = f"Reminder from {org}", f"A quick reminder: {org} is still waiting on items for {req.title}."
    if note:
        lead += f"\n\n{note}"
    body = f"Hi {req.recipient_name},\n\n{lead}\n\nIt takes a few minutes on your phone, no account needed:\n{link}\n\nThis link is private to you. Please don't forward it."
    html = render_to_string("core/email/invite.html", {
        "org": req.org, "name": req.recipient_name, "lead": lead.split("\n\n")[0], "note": note, "link": link,
        "items": [i.label for i in req.items.all()][:8], "due": req.due_at})
    sms = f"{org}: {req.title}. Quick upload, no account needed: {link}"
    sent_email = send_email(req.recipient_email, subject, body, html)
    sent_sms = send_sms(req.recipient_phone, sms)
    return sent_email or sent_sms
