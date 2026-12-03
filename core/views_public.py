from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from . import audit, services, throttle
from .forms import TextAnswerForm, UploadForm
from .models import ANSWER_KINDS, ItemStatus, Request
from .utils import client_ip


def _private(resp):
    resp["Cache-Control"] = "private, no-store"
    resp["Referrer-Policy"] = "no-referrer"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _notice(request, title, text, status):
    return _private(render(request, "core/r_message.html", {"title": title, "text": text}, status=status))


def recipient_view(view):
    """Resolve the secret token to a request; show friendly pages for bad, cancelled and expired links."""
    @wraps(view)
    def wrapper(request, token, *args, **kwargs):
        if not throttle.allow("recipient", client_ip(request) or "unknown"):
            return _private(throttle.too_many(request))
        req = Request.objects.select_related("org").prefetch_related("items").filter(token=token).first()
        if req is None:  # same answer for "never existed" and "wrong token"
            return _notice(request, "This link isn't valid", "Check that you copied the whole link, or ask the sender for a new one.", 404)
        if req.status == Request.CANCELLED:
            return _notice(request, "This request was cancelled", f"{req.org.name} no longer needs these items. Nothing more to do.", 410)
        if req.is_expired and req.status != Request.COMPLETE:
            if req.status == Request.OPEN:
                Request.objects.filter(pk=req.pk, status=Request.OPEN).update(status=Request.EXPIRED)
            return _notice(request, "This link has expired", f"Ask {req.org.name} to send you a new one.", 410)
        resp = view(request, req, *args, **kwargs)
        return _private(resp)
    return wrapper


def item_state(i, token):
    return {"id": i.id, "label": i.label, "help": i.help_text, "kind": i.kind, "required": i.required,
            "status": i.status, "message": i.message, "options": i.options,
            "format": (i.rules or {}).get("format", ""), "notFuture": bool((i.rules or {}).get("not_future")),
            "notPast": bool((i.rules or {}).get("not_past")),
            "value": i.text_value if i.status == ItemStatus.VERIFIED and i.kind in ANSWER_KINDS else "",
            "href": reverse("r_item", args=[token, i.id])}


def _fresh(req):
    fresh = Request.objects.select_related("org").prefetch_related("items").get(pk=req.pk)
    return fresh, [item_state(i, fresh.token) for i in fresh.items.all()]


def _req_state(req):
    return {"status": req.status, "recipient_done": req.recipient_done}


@recipient_view
@require_http_methods(["GET", "POST"])
def home(request, req):
    if request.method == "POST":
        if request.POST.get("consent") and not req.consent_at:
            req.consent_at = timezone.now()
            req.save(update_fields=["consent_at"])
            audit.log(req.org, "recipient.consented", req, actor="recipient", ip=client_ip(request))
        if throttle.wants_json(request):
            if not req.consent_at:
                return JsonResponse({"ok": False, "error": "Please tick the box to continue."}, status=400)
            return JsonResponse({"ok": True})
        return redirect("r_home", token=req.token)
    if req.status == Request.OPEN:
        services.mark_opened(req, client_ip(request))
    first_name = (req.recipient_name or "").split(" ")[0] or "there"
    data = {"token": req.token, "org": req.org.name, "name": req.recipient_name, "firstName": first_name,
            "note": req.message, "consent": bool(req.consent_at), "request": _req_state(req),
            "items": [item_state(i, req.token) for i in req.items.all()], "maxMb": settings.MAX_UPLOAD_MB,
            "consentUrl": reverse("r_home", args=[req.token]), "itemUrl": reverse("r_item", args=[req.token, 0])}
    return render(request, "core/r_flow.html", {"req": req, "items": req.items.all(), "data": data})


@recipient_view
@require_http_methods(["GET", "POST"])
def item(request, req, item_id):
    obj = get_object_or_404(req.items, pk=item_id)
    wants_json = throttle.wants_json(request)

    def fail(message, status=400):
        if wants_json:
            return JsonResponse({"ok": False, "error": message}, status=status)
        messages.error(request, message)
        return redirect("r_item", token=req.token, item_id=obj.pk)

    if not req.consent_at:
        if wants_json:
            return JsonResponse({"ok": False, "error": "Please agree to share these items first."}, status=403)
        return redirect("r_home", token=req.token)
    if req.status == Request.COMPLETE or obj.status == ItemStatus.VERIFIED:
        if wants_json and request.method == "POST":
            return JsonResponse({"ok": False, "error": "This item is already done."}, status=400)
        return redirect("r_home", token=req.token)

    form_cls = UploadForm if obj.is_file else TextAnswerForm
    form = form_cls(request.POST or None, request.FILES or None)
    if request.method == "POST":
        if not throttle.allow("upload", req.token):
            return throttle.too_many(request, "That's a lot of tries in a row. Please wait a few minutes.")
        if form.is_valid():
            try:
                if obj.is_file:
                    done = services.submit_file(obj, form.cleaned_data["file"], client_ip(request))
                else:
                    done = services.submit_answer(obj, form.cleaned_data["value"], client_ip(request))
            except services.ServiceError as exc:
                return fail(str(exc))
            if wants_json:
                fresh, states = _fresh(req)
                return JsonResponse({"ok": True, "status": done.status, "message": done.message, "items": states,
                                     "request": _req_state(fresh)})
            level = {ItemStatus.VERIFIED: messages.success, ItemStatus.NEEDS_FIX: messages.error}.get(done.status, messages.info)
            level(request, done.message)
            if done.status == ItemStatus.NEEDS_FIX:
                return redirect("r_item", token=req.token, item_id=obj.pk)
            return redirect("r_home", token=req.token)
        return fail("Please choose a file." if obj.is_file else "Please enter an answer.")
    return render(request, "core/r_item.html", {"req": req, "item": obj, "form": form})
