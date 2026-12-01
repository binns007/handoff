"""Business logic. Views and API stay thin and call these functions."""
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import time
import urllib.error
import urllib.request
import uuid
from datetime import timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from . import audit, notifications, validation
from .models import DOCUMENT, TEXT, ItemStatus, Request, RequestItem, Submission


class ServiceError(Exception):
    """A message that is safe to show to the person who triggered it."""


def _clean_items(items):
    out = []
    for n, i in enumerate(items):
        label = (i.get("label") or "").strip()
        if not label or len(label) > 120:
            raise ServiceError("Each item needs a name of up to 120 characters.")
        kind = i.get("kind") or DOCUMENT
        if kind not in (DOCUMENT, TEXT):
            raise ServiceError(f"Unknown item type: {kind}")
        out.append(dict(label=label, help_text=(i.get("help_text") or "")[:300], kind=kind,
                        required=bool(i.get("required", True)), rules=i.get("rules") or {}, order=n))
    if not out:
        raise ServiceError("Add at least one item to request.")
    if len(out) > 30:
        raise ServiceError("A request can have up to 30 items.")
    if not any(i["required"] for i in out):
        for i in out:
            i["required"] = True
    return out


@transaction.atomic
def create_request(org, user, title, recipient_name, email="", phone="", items=None, pack=None,
                   due_at=None, message="", external_ref="", notify=True):
    if not (email or phone):
        raise ServiceError("Add an email address or a phone number for the recipient.")
    if pack is not None:
        items = [dict(label=p.label, help_text=p.help_text, kind=p.kind, required=p.required, rules=p.rules)
                 for p in pack.items.all()]
    req = Request.objects.create(
        org=org, created_by=user, title=title.strip()[:160], recipient_name=recipient_name.strip()[:120],
        recipient_email=email, recipient_phone=phone, due_at=due_at, message=message[:1000],
        external_ref=external_ref[:120],
        delivery_status=Request.PENDING if org.webhook_url else Request.NOT_CONFIGURED)
    RequestItem.objects.bulk_create([RequestItem(request=req, **i) for i in _clean_items(items or [])])
    audit.log(org, "request.created", req, actor=_actor(user), detail={"items": req.items.count()})
    if notify:
        sent = notifications.notify_recipient(req, "invite", note=message)
        audit.log(org, "request.invite_sent" if sent else "request.invite_failed", req)
    return req


def _actor(user):
    return f"staff:{user.email or user.username}" if user else "api"


def _ensure_open(req):
    if req.status == Request.CANCELLED:
        raise ServiceError("This request was cancelled.")
    if req.status == Request.COMPLETE:
        raise ServiceError("This request is already complete.")
    if req.is_expired:
        raise ServiceError("This link has expired.")


def _finalize(req):
    """Call after any item change. Returns True if the request just completed."""
    return req.refresh_status()


def _on_complete(req):
    audit.log(req.org, "request.completed", req)
    if req.created_by and req.created_by.email:
        notifications.send_email(
            req.created_by.email, f"Complete: {req.title}",
            f"{req.recipient_name} finished everything for \"{req.title}\".\n{settings.SITE_URL}/requests/{req.id}/")
    deliver_webhook(req)


def submit_file(item, uploaded, ip=None):
    with transaction.atomic():
        req = Request.objects.select_for_update().select_related("org").get(pk=item.request_id)
        item = RequestItem.objects.get(pk=item.pk)
        _ensure_open(req)
        if item.kind != DOCUMENT:
            raise ServiceError("This item needs a typed answer, not a file.")
        if item.status == ItemStatus.VERIFIED:
            raise ServiceError("This item is already verified.")
        if item.submissions.count() >= settings.MAX_ATTEMPTS_PER_ITEM:
            raise ServiceError(f"Too many attempts. Please contact {req.org.name}.")
        limit = settings.MAX_UPLOAD_MB * 1024 * 1024
        if uploaded.size > limit:
            raise ServiceError(f"That file is too large. The limit is {settings.MAX_UPLOAD_MB} MB.")
        data = uploaded.read()
        digest = hashlib.sha256(data).hexdigest()
        result = validation.validate_document(item, data)
        if result.status == ItemStatus.NEEDS_FIX and item.submissions.filter(sha256=digest).exists():
            result.message += " (This is the same file as before.)"
        kind = result.kind or validation.sniff(data) or "bin"
        sub = Submission(item=item, original_name=os.path.basename(uploaded.name or "upload")[:200],
                         content_type=kind, size=len(data), sha256=digest, status=result.status,
                         result=result.as_dict(), ip=ip)
        sub.file.save(f"{uuid.uuid4().hex}.{validation.EXT.get(kind, 'bin')}", ContentFile(data), save=False)
        sub.save()
        item.status, item.message = result.status, result.message[:300]
        item.save(update_fields=["status", "message", "updated_at"])
        audit.log(req.org, f"item.{result.status}", req, actor="recipient", ip=ip,
                  detail={"item": item.label, "submission": sub.id, "sha256": digest})
        done = _finalize(req)
    if done:
        _on_complete(req)
    return item


def submit_text(item, value, ip=None):
    with transaction.atomic():
        req = Request.objects.select_for_update().select_related("org").get(pk=item.request_id)
        item = RequestItem.objects.get(pk=item.pk)
        _ensure_open(req)
        if item.kind != TEXT:
            raise ServiceError("This item needs a file.")
        if item.status == ItemStatus.VERIFIED:
            raise ServiceError("This item is already verified.")
        result = validation.validate_text(item, value)
        item.status, item.message = result.status, result.message
        if result.status == ItemStatus.VERIFIED:
            item.text_value = value.strip()
        item.save(update_fields=["status", "message", "text_value", "updated_at"])
        audit.log(req.org, f"item.{result.status}", req, actor="recipient", ip=ip, detail={"item": item.label})
        done = _finalize(req)
    if done:
        _on_complete(req)
    return item


def review_item(item, approve, user, note=""):
    with transaction.atomic():
        req = Request.objects.select_for_update().select_related("org").get(pk=item.request_id)
        item = RequestItem.objects.get(pk=item.pk)
        if req.status != Request.OPEN:
            raise ServiceError("This request is closed.")
        if item.status not in (ItemStatus.NEEDS_REVIEW, ItemStatus.NEEDS_FIX):
            raise ServiceError("Only items in review or needing a fix can be reviewed.")
        sub = item.submissions.first()
        if approve and item.kind == DOCUMENT and not sub:
            raise ServiceError("There is no file to approve yet.")
        if approve:
            item.status, item.message = ItemStatus.VERIFIED, "Approved."
            if sub:
                sub.status, sub.reviewed_by = ItemStatus.VERIFIED, user
                sub.save(update_fields=["status", "reviewed_by"])
        else:
            item.status = ItemStatus.NEEDS_FIX
            item.message = (note.strip() or "Please upload a clearer or correct version.")[:300]
            if sub:
                sub.status, sub.reviewed_by = ItemStatus.NEEDS_FIX, user
                sub.save(update_fields=["status", "reviewed_by"])
        item.save(update_fields=["status", "message", "updated_at"])
        audit.log(req.org, "item.approved" if approve else "item.rejected", req, actor=_actor(user),
                  detail={"item": item.label, "note": note[:300]})
        done = _finalize(req)
    if done:
        _on_complete(req)
    elif not approve:
        notifications.notify_recipient(req, "reminder", note=f"About \"{item.label}\": {item.message}")
    return item


def cancel_request(req, user):
    if req.status != Request.OPEN:
        raise ServiceError("Only open requests can be cancelled.")
    req.status = Request.CANCELLED
    req.save(update_fields=["status"])
    audit.log(req.org, "request.cancelled", req, actor=_actor(user))


def send_reminder(req, user=None):
    if req.status != Request.OPEN or req.is_expired:
        raise ServiceError("Only open requests can be reminded.")
    if req.recipient_done:
        raise ServiceError("The recipient has already sent everything. It's waiting on your review.")
    sent = notifications.notify_recipient(req, "reminder")
    req.last_reminded_at, req.reminder_count = timezone.now(), req.reminder_count + 1
    req.save(update_fields=["last_reminded_at", "reminder_count"])
    audit.log(req.org, "request.reminded" if sent else "request.reminder_failed", req, actor=_actor(user) if user else "system")
    return sent


# ---------------- Webhook delivery ----------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # never follow redirects: prevents SSRF bounce to internal hosts


def safe_webhook_url(url):
    p = urlparse(url)
    if p.scheme not in ("https", "http") or not p.hostname:
        return False
    if p.scheme == "http" and not settings.WEBHOOK_ALLOW_PRIVATE:
        return False
    if settings.WEBHOOK_ALLOW_PRIVATE:
        return True
    try:
        for info in socket.getaddrinfo(p.hostname, p.port or 443, proto=socket.IPPROTO_TCP):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
    except (socket.gaierror, ValueError):
        return False
    return True


def build_payload(req):
    items = []
    for i in req.items.all():
        sub = i.submissions.filter(status=ItemStatus.VERIFIED).first()
        items.append({
            "id": i.id, "label": i.label, "kind": i.kind, "status": i.status,
            "value": i.text_value or None,
            "file": ({"submission_id": sub.id, "filename": sub.original_name, "size": sub.size, "sha256": sub.sha256,
                      "download_path": f"/api/v1/requests/{req.id}/files/{sub.id}/"} if sub else None)})
    return {"event": "request.completed", "id": str(req.id), "external_ref": req.external_ref, "title": req.title,
            "recipient": {"name": req.recipient_name, "email": req.recipient_email, "phone": req.recipient_phone},
            "completed_at": req.completed_at.isoformat() if req.completed_at else None, "items": items}


def _post(url, body, headers):
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with opener.open(request, timeout=10) as resp:
        return resp.status


def sign(secret, timestamp, body):
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def deliver_webhook(req):
    org = req.org
    if not org.webhook_url:
        req.delivery_status = Request.NOT_CONFIGURED
        req.save(update_fields=["delivery_status"])
        return False
    body = json.dumps(build_payload(req)).encode()
    ts = str(int(time.time()))
    headers = {"Content-Type": "application/json", "X-Handoff-Event": "request.completed", "X-Handoff-Timestamp": ts,
               "X-Handoff-Signature": "sha256=" + sign(org.webhook_secret, ts, body), "User-Agent": "Handoff/1.0"}
    ok, err = False, ""
    try:
        if not safe_webhook_url(org.webhook_url):
            raise ServiceError("blocked destination")
        ok = 200 <= _post(org.webhook_url, body, headers) < 300
        if not ok:
            err = "non-2xx response"
    except (urllib.error.URLError, OSError, ValueError, ServiceError) as exc:
        err = str(exc)[:200]
    req.delivery_attempts += 1
    req.last_delivery_attempt_at = timezone.now()
    req.delivery_status = Request.DELIVERED if ok else Request.FAILED
    if ok:
        req.delivered_at = timezone.now()
    req.save(update_fields=["delivery_attempts", "last_delivery_attempt_at", "delivery_status", "delivered_at"])
    audit.log(org, "webhook.delivered" if ok else "webhook.failed", req, detail={"error": err, "attempt": req.delivery_attempts})
    return ok


def retry_due_deliveries():
    """Exponential backoff: wait 2^attempts minutes between tries, up to MAX_DELIVERY_ATTEMPTS."""
    n = 0
    for req in Request.objects.filter(status=Request.COMPLETE, delivery_status=Request.FAILED,
                                      delivery_attempts__lt=settings.MAX_DELIVERY_ATTEMPTS).select_related("org"):
        wait = timedelta(minutes=2 ** req.delivery_attempts)
        if req.last_delivery_attempt_at and timezone.now() - req.last_delivery_attempt_at < wait:
            continue
        n += deliver_webhook(req)
    return n


def new_webhook_secret():
    return secrets.token_hex(24)
