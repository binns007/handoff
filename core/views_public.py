from functools import wraps

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from . import audit, services
from .forms import TextAnswerForm, UploadForm
from .models import DOCUMENT, ItemStatus, Request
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


@recipient_view
@require_http_methods(["GET", "POST"])
def home(request, req):
    if request.method == "POST" and request.POST.get("consent") and not req.consent_at:
        req.consent_at = timezone.now()
        req.save(update_fields=["consent_at"])
        audit.log(req.org, "recipient.consented", req, actor="recipient", ip=client_ip(request))
        return redirect("r_home", token=req.token)
    return render(request, "core/r_home.html", {"req": req, "items": req.items.all()})


@recipient_view
@require_http_methods(["GET", "POST"])
def item(request, req, item_id):
    obj = get_object_or_404(req.items, pk=item_id)
    if not req.consent_at:
        return redirect("r_home", token=req.token)
    if req.status == Request.COMPLETE or obj.status == ItemStatus.VERIFIED:
        return redirect("r_home", token=req.token)
    form_cls = UploadForm if obj.kind == DOCUMENT else TextAnswerForm
    form = form_cls(request.POST or None, request.FILES or None)
    if request.method == "POST":
        if form.is_valid():
            try:
                if obj.kind == DOCUMENT:
                    done = services.submit_file(obj, form.cleaned_data["file"], client_ip(request))
                else:
                    done = services.submit_text(obj, form.cleaned_data["value"], client_ip(request))
            except services.ServiceError as exc:
                messages.error(request, str(exc))
                return redirect("r_item", token=req.token, item_id=obj.pk)
            level = {ItemStatus.VERIFIED: messages.success, ItemStatus.NEEDS_FIX: messages.error}.get(done.status, messages.info)
            level(request, done.message)
            return redirect("r_item" if done.status == ItemStatus.NEEDS_FIX else "r_home",
                            **({"token": req.token, "item_id": obj.pk} if done.status == ItemStatus.NEEDS_FIX else {"token": req.token}))
        messages.error(request, "Please choose a file." if obj.kind == DOCUMENT else "Please enter an answer.")
    return render(request, "core/r_item.html", {"req": req, "item": obj, "form": form})
