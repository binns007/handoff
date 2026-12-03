"""Business logic. Views and API stay thin and call these functions."""
import csv
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from datetime import timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import audit, checklist, notifications, validation
from .models import (ANSWER_KINDS, FILE_KINDS, ItemStatus, Pack, PackItem, Request, RequestItem, Submission)
from .utils import normalize_phone

log = logging.getLogger(__name__)


class ServiceError(Exception):
    """A message that is safe to show to the person who triggered it."""


def _clean_items(items, trusted=False):
    try:
        return checklist.clean_items(items, strict=True, allow_pattern=trusted)
    except ValueError as exc:
        raise ServiceError(str(exc)) from exc


def _actor(user):
    return f"staff:{user.email or user.username}" if user else "api"


# ---------------- Creating requests ----------------
@transaction.atomic
def create_request(org, user, title, recipient_name, email="", phone="", items=None, pack=None,
                   due_at=None, message="", external_ref="", notify=True, trusted_rules=False):
    if not (email or phone):
        raise ServiceError("Add an email address or a phone number for the recipient.")
    if pack is not None:
        items, trusted_rules = checklist.pack_items(pack), True
    cleaned = _clean_items(items or [], trusted=trusted_rules)
    title = (title or "").strip() or checklist.suggest_title(cleaned)
    req = Request.objects.create(
        org=org, created_by=user, title=title[:160], recipient_name=recipient_name.strip()[:120],
        recipient_email=email, recipient_phone=phone, due_at=due_at, message=message[:1000],
        external_ref=external_ref[:120],
        delivery_status=Request.PENDING if org.webhook_url else Request.NOT_CONFIGURED)
    RequestItem.objects.bulk_create([RequestItem(request=req, **i) for i in cleaned])
    audit.log(org, "request.created", req, actor=_actor(user), detail={"items": len(cleaned)})
    if notify:
        sent = notifications.notify_recipient(req, "invite", note=message)
        audit.log(org, "request.invite_sent" if sent else "request.invite_failed", req)
    return req


def parse_recipients(text):
    """One person per line: 'Name, email or mobile'. Returns (recipients, problems)."""
    people, problems = [], []
    for n, line in enumerate((text or "").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        name, _, contact = (p.strip() for p in line.partition(","))
        contact = contact.replace(",", " ").strip()
        if not name or not contact:
            problems.append(f"Line {n}: write it as Name, email or mobile number.")
        elif "@" in contact:
            people.append({"name": name, "email": contact.lower(), "phone": ""})
        else:
            phone = normalize_phone(contact)
            if not phone:
                problems.append(f"Line {n}: \"{contact}\" isn't a valid mobile number or email.")
            else:
                people.append({"name": name, "email": "", "phone": phone})
    return people, problems


def create_bulk(org, user, recipients, **common):
    """Same checklist for many people. Returns (requests, failures)."""
    made, failed = [], []
    for r in recipients:
        try:
            made.append(create_request(org, user, recipient_name=r["name"], email=r.get("email", ""),
                                       phone=r.get("phone", ""), **common))
        except ServiceError as exc:
            failed.append((r["name"], str(exc)))
    return made, failed


def available_packs(org):
    return Pack.objects.filter(Q(org__isnull=True) | Q(org=org)).prefetch_related("items")


def save_template(org, name, items, description=""):
    cleaned = _clean_items(items, trusted=False)
    pack = Pack.objects.create(slug=f"t-{uuid.uuid4().hex[:12]}", name=name.strip()[:120] or "My template",
                               industry="My templates", description=description[:300], org=org)
    PackItem.objects.bulk_create([PackItem(pack=pack, label=i["label"], help_text=i["help_text"], kind=i["kind"],
                                           required=i["required"], rules=i["rules"], order=n)
                                  for n, i in enumerate(cleaned)])
    return pack


# ---------------- Recipient actions ----------------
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


def _touch(req):
    req.last_activity_at = timezone.now()
    req.save(update_fields=["last_activity_at"])


def mark_opened(req, ip=None):
    if req.opened_at:
        return
    Request.objects.filter(pk=req.pk, opened_at__isnull=True).update(opened_at=timezone.now())
    req.opened_at = timezone.now()
    audit.log(req.org, "recipient.opened", req, actor="recipient", ip=ip)


def _on_complete(req):
    audit.log(req.org, "request.completed", req)
    if req.org.notify_on_complete and req.created_by and req.created_by.email:
        notifications.send_email(
            req.created_by.email, f"Complete: {req.title}",
            f"{req.recipient_name} finished everything for \"{req.title}\".\n{settings.SITE_URL}/requests/{req.id}/")
    deliver_webhook(req)


def _check_can_submit(req, item, files):
    _ensure_open(req)
    if files and not item.is_file:
        raise ServiceError("This item needs a typed answer, not a file.")
    if not files and item.kind not in ANSWER_KINDS:
        raise ServiceError("This item needs a file.")
    if item.status == ItemStatus.VERIFIED:
        raise ServiceError("This item is already verified.")
    if files and item.submissions.count() >= settings.MAX_ATTEMPTS_PER_ITEM:
        raise ServiceError(f"Too many attempts. Please contact {req.org.name}.")


def submit_file(item, uploaded, ip=None):
    # Validation (which may call an AI model) happens before we take any database lock.
    req = Request.objects.select_related("org").get(pk=item.request_id)
    item = RequestItem.objects.get(pk=item.pk)
    _check_can_submit(req, item, files=True)
    limit = settings.MAX_UPLOAD_MB * 1024 * 1024
    if uploaded.size > limit:
        raise ServiceError(f"That file is too large. The limit is {settings.MAX_UPLOAD_MB} MB.")
    data = validation.normalize_upload(uploaded.read())
    digest = hashlib.sha256(data).hexdigest()
    result = validation.validate_document(item, data)

    with transaction.atomic():
        req = Request.objects.select_for_update().select_related("org").get(pk=item.request_id)
        item = RequestItem.objects.get(pk=item.pk)
        _check_can_submit(req, item, files=True)  # re-check: someone may have acted while we were validating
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
        _touch(req)
        done = _finalize(req)
    if done:
        _on_complete(req)
    return item


def submit_answer(item, value, ip=None):
    req = Request.objects.select_related("org").get(pk=item.request_id)
    item = RequestItem.objects.get(pk=item.pk)
    _check_can_submit(req, item, files=False)
    result = validation.validate_answer(item, value)
    with transaction.atomic():
        req = Request.objects.select_for_update().select_related("org").get(pk=item.request_id)
        item = RequestItem.objects.get(pk=item.pk)
        _check_can_submit(req, item, files=False)
        item.status, item.message = result.status, result.message
        if result.status == ItemStatus.VERIFIED:
            item.text_value = result.value or (value or "").strip()
        item.save(update_fields=["status", "message", "text_value", "updated_at"])
        audit.log(req.org, f"item.{result.status}", req, actor="recipient", ip=ip, detail={"item": item.label})
        _touch(req)
        done = _finalize(req)
    if done:
        _on_complete(req)
    return item


submit_text = submit_answer  # older name


# ---------------- Staff actions ----------------
def review_item(item, approve, user, note=""):
    with transaction.atomic():
        req = Request.objects.select_for_update().select_related("org").get(pk=item.request_id)
        item = RequestItem.objects.get(pk=item.pk)
        if req.status != Request.OPEN:
            raise ServiceError("This request is closed.")
        if item.status not in (ItemStatus.NEEDS_REVIEW, ItemStatus.NEEDS_FIX):
            raise ServiceError("Only items in review or needing a fix can be reviewed.")
        sub = item.submissions.first()
        if approve and item.is_file and not sub:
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


def extend_request(req, user, days=14):
    """Give the recipient more time. Also reopens a request whose link had expired."""
    if req.status not in (Request.OPEN, Request.EXPIRED):
        raise ServiceError("Only open or expired requests can be extended.")
    req.expires_at = timezone.now() + timedelta(days=days)
    req.status = Request.OPEN
    req.escalated_at = None
    req.save(update_fields=["expires_at", "status", "escalated_at"])
    audit.log(req.org, "request.extended", req, actor=_actor(user), detail={"days": days})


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


def escalate_if_stuck(req, now=None):
    """Tell the person who created the request, once, when chasing isn't working. Returns True if staff was told."""
    now = now or timezone.now()
    if req.escalated_at or req.status != Request.OPEN or req.recipient_done:
        return False
    org = req.org
    last = req.last_reminded_at or req.created_at
    out_of_reminders = req.reminder_count >= org.max_reminders and now - last >= timedelta(days=org.reminder_every_days)
    if not (req.is_overdue or out_of_reminders):
        return False
    why = "is past its due date" if req.is_overdue else "has had all its reminders without a full reply"
    if req.created_by and req.created_by.email:
        notifications.send_email(
            req.created_by.email, f"Needs a nudge: {req.title}",
            f"\"{req.title}\" for {req.recipient_name} {why}. {req.verified_count} of {req.required_count} items are verified.\n"
            f"{settings.SITE_URL}/requests/{req.id}/\n\nYou can call them, send a reminder or give them more time from that page.")
    req.escalated_at = now
    req.save(update_fields=["escalated_at"])
    audit.log(org, "request.escalated", req, detail={"reason": "overdue" if req.is_overdue else "reminders_exhausted"})
    return True


# ---------------- Dashboard numbers ----------------
def org_stats(org):
    qs = Request.objects.filter(org=org)
    complete = qs.filter(status=Request.COMPLETE)
    n_complete = complete.count()
    finished = qs.exclude(status=Request.OPEN).count()
    days = [(r.completed_at - r.created_at).total_seconds() / 86400
            for r in complete.order_by("-completed_at")[:200] if r.completed_at]  # fractional, so 3d23h is not rounded down to 3
    return {
        "open": qs.filter(status=Request.OPEN).count(),
        "complete": n_complete,
        "to_review": RequestItem.objects.filter(request__org=org, request__status=Request.OPEN,
                                                status=ItemStatus.NEEDS_REVIEW).count(),
        "overdue": qs.filter(status=Request.OPEN, due_at__lt=timezone.localdate()).count(),
        "completion_rate": round(100 * n_complete / finished) if finished else None,
        "avg_days": round(sum(days) / len(days), 1) if days else None,
        "hours_saved": round(n_complete * settings.HOURS_SAVED_PER_PACKET, 1),
    }


# ---------------- Evidence packet ----------------
def _read(sub):
    with sub.file.open("rb") as fh:
        return fh.read()


def _safe(name):
    return re.sub(r"[^\w.\- ]+", "-", name).strip(" .-") or "item"


def build_packet(req):
    """Zip of verified files, answers, an audit log and a manifest with SHA-256 hashes (the evidence bundle)."""
    buf = io.BytesIO()
    manifest_items, lines = [], []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for item in req.items.all():
            entry = {"label": item.label, "kind": item.kind, "status": item.status}
            sub = item.submissions.filter(status=ItemStatus.VERIFIED).first() if item.is_file else None
            if sub:
                data = _read(sub)
                name = f"{item.order + 1:02d}-{_safe(item.label)}.{sub.content_type}"
                z.writestr(name, data)
                actual = hashlib.sha256(data).hexdigest()
                entry.update(file=name, sha256=actual, hash_matches_upload=(actual == sub.sha256),
                             uploaded_at=sub.created_at.isoformat(), approved_by=(sub.reviewed_by.email if sub.reviewed_by else "auto"))
            if item.text_value:
                entry["answer"] = item.text_value
            manifest_items.append(entry)
            lines.append(f"{item.label}: {item.status}" + (f" = {item.text_value}" if item.text_value else ""))
        z.writestr("summary.txt", f"{req.title}\n{req.recipient_name}\n\n" + "\n".join(lines))
        z.writestr("manifest.json", json.dumps({
            "request_id": str(req.id), "title": req.title, "recipient": req.recipient_name,
            "created_at": req.created_at.isoformat(), "consent_at": req.consent_at.isoformat() if req.consent_at else None,
            "completed_at": req.completed_at.isoformat() if req.completed_at else None, "items": manifest_items}, indent=2))
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["time", "actor", "action", "ip", "detail"])
        for e in reversed(list(req.audit_events.all())):
            w.writerow([e.created_at.isoformat(), e.actor, e.action, e.ip or "", json.dumps(e.detail)])
        z.writestr("audit.csv", out.getvalue())
    return buf.getvalue()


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
        sub = i.submissions.filter(status=ItemStatus.VERIFIED).first() if i.is_file else None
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
