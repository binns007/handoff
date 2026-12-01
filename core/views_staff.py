import io
import zipfile
from functools import wraps

from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import audit, services
from .forms import OrgSettingsForm, RequestForm, SignupForm
from .models import APIKey, ItemStatus, Membership, Organization, Request, RequestItem, Submission
from django.conf import settings

User = get_user_model()


def org_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        membership = getattr(request.user, "membership", None)
        if membership is None:
            return render(request, "core/no_org.html", status=403)
        request.org = membership.org
        return view(request, *args, **kwargs)
    return login_required(wrapper)


def signup(request):
    if not settings.ALLOW_SIGNUP:
        raise Http404()
    if request.user.is_authenticated:
        return redirect("dashboard")
    form = SignupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        with transaction.atomic():
            user = User.objects.create_user(username=d["email"], email=d["email"], password=d["password"])
            org = Organization.objects.create(name=d["org_name"].strip())
            Membership.objects.create(user=user, org=org)
            audit.log(org, "org.created", actor=f"staff:{d['email']}")
        login(request, user)
        messages.success(request, "Welcome! Start by sending your first request.")
        return redirect("request_new")
    return render(request, "core/signup.html", {"form": form})


@org_required
def dashboard(request):
    status = request.GET.get("status", "")
    qs = Request.objects.filter(org=request.org).prefetch_related("items")
    if status in dict(Request.STATUS_CHOICES):
        qs = qs.filter(status=status)
    return render(request, "core/dashboard.html", {"requests": qs[:200], "status": status,
                                                    "choices": Request.STATUS_CHOICES})


@org_required
def request_new(request):
    from .models import Pack
    form = RequestForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        try:
            req = services.create_request(
                request.org, request.user, d["title"], d["recipient_name"], d["recipient_email"],
                d["recipient_phone"], items=d["custom_items"], pack=d["pack"], due_at=d["due_at"], message=d["message"])
        except services.ServiceError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f"Sent to {req.recipient_name}. We'll chase them for you.")
            return redirect("request_detail", pk=req.pk)
    return render(request, "core/request_new.html", {"form": form, "packs": Pack.objects.prefetch_related("items")})


@org_required
def request_detail(request, pk):
    req = get_object_or_404(Request.objects.prefetch_related("items__submissions"), pk=pk, org=request.org)
    events = req.audit_events.all()[:100]
    return render(request, "core/request_detail.html", {"req": req, "events": events,
                                                         "link": f"{settings.SITE_URL}/r/{req.token}/"})


@org_required
@require_POST
def request_action(request, pk):
    req = get_object_or_404(Request, pk=pk, org=request.org)
    action = request.POST.get("action")
    try:
        if action == "remind":
            sent = services.send_reminder(req, request.user)
            (messages.success if sent else messages.warning)(
                request, "Reminder sent." if sent else "We couldn't deliver the reminder. Check their contact details.")
        elif action == "cancel":
            services.cancel_request(req, request.user)
            messages.success(request, "Request cancelled. The link no longer works.")
        elif action == "redeliver":
            if req.status != Request.COMPLETE:
                raise services.ServiceError("Only completed requests can be delivered.")
            ok = services.deliver_webhook(req)
            (messages.success if ok else messages.error)(request, "Delivered." if ok else "Delivery failed. See the activity log.")
        else:
            raise services.ServiceError("Unknown action.")
    except services.ServiceError as exc:
        messages.error(request, str(exc))
    return redirect("request_detail", pk=req.pk)


@org_required
@require_POST
def item_review(request, pk, item_id):
    req = get_object_or_404(Request, pk=pk, org=request.org)
    item = get_object_or_404(RequestItem, pk=item_id, request=req)
    approve = request.POST.get("decision") == "approve"
    try:
        services.review_item(item, approve, request.user, request.POST.get("note", ""))
        messages.success(request, "Approved." if approve else "Sent back with your note.")
    except services.ServiceError as exc:
        messages.error(request, str(exc))
    return redirect(request.POST.get("next") if request.POST.get("next") == "/review/" else
                    f"/requests/{req.pk}/")


@org_required
def review_queue(request):
    items = (RequestItem.objects.filter(request__org=request.org, request__status=Request.OPEN,
                                        status=ItemStatus.NEEDS_REVIEW)
             .select_related("request").prefetch_related("submissions").order_by("updated_at"))
    return render(request, "core/review_queue.html", {"items": items})


def _download(sub, inline=False):
    try:
        resp = FileResponse(sub.file.open("rb"), as_attachment=not inline,
                            filename=f"{sub.item.label}-{sub.pk}.{sub.content_type}".replace("/", "-"))
    except FileNotFoundError:
        raise Http404()
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Cache-Control"] = "private, no-store"
    resp["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return resp


@org_required
def submission_file(request, pk, sub_id):
    sub = get_object_or_404(Submission.objects.select_related("item__request"), pk=sub_id,
                            item__request__pk=pk, item__request__org=request.org)
    audit.log(request.org, "file.downloaded", sub.item.request, actor=f"staff:{request.user.email}", detail={"submission": sub.pk})
    return _download(sub, inline=request.GET.get("view") == "1")


@org_required
def request_zip(request, pk):
    req = get_object_or_404(Request, pk=pk, org=request.org)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        lines = []
        for item in req.items.all():
            sub = item.submissions.filter(status=ItemStatus.VERIFIED).first()
            if sub:
                z.writestr(f"{item.order + 1:02d}-{item.label.replace('/', '-')}.{sub.content_type}", _read(sub))
            lines.append(f"{item.label}: {item.status}" + (f" = {item.text_value}" if item.text_value else ""))
        z.writestr("summary.txt", f"{req.title}\n{req.recipient_name}\n\n" + "\n".join(lines))
    audit.log(request.org, "zip.downloaded", req, actor=f"staff:{request.user.email}")
    resp = HttpResponse(buf.getvalue(), content_type="application/zip")
    resp["Content-Disposition"] = f'attachment; filename="packet-{str(req.pk)[:8]}.zip"'
    resp["Cache-Control"] = "private, no-store"
    return resp


def _read(sub):
    with sub.file.open("rb") as fh:
        return fh.read()


@org_required
def settings_view(request):
    org = request.org
    form = OrgSettingsForm(instance=org)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "org":
            form = OrgSettingsForm(request.POST, instance=org)
            if form.is_valid():
                org = form.save(commit=False)
                if org.webhook_url and not org.webhook_secret:
                    org.webhook_secret = services.new_webhook_secret()
                org.save()
                messages.success(request, "Settings saved.")
                return redirect("settings")
        elif action == "rotate_secret":
            org.webhook_secret = services.new_webhook_secret()
            org.save(update_fields=["webhook_secret"])
            messages.success(request, "New signing secret created. Update your receiver.")
            return redirect("settings")
        elif action == "new_key":
            if org.api_keys.filter(revoked_at__isnull=True).count() >= 10:
                messages.error(request, "You can have up to 10 active API keys. Revoke one first.")
            else:
                _, raw = APIKey.issue(org, (request.POST.get("name") or "API key")[:80])
                request.session["new_key"] = raw
            return redirect("settings")
        elif action == "revoke_key":
            key = get_object_or_404(APIKey, pk=request.POST.get("key_id"), org=org)
            key.revoked_at = timezone.now()
            key.save(update_fields=["revoked_at"])
            messages.success(request, "Key revoked.")
            return redirect("settings")
    return render(request, "core/settings.html", {
        "form": form, "org": org, "keys": org.api_keys.filter(revoked_at__isnull=True),
        "new_key": request.session.pop("new_key", None), "site_url": settings.SITE_URL})
