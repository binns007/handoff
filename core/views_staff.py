import json
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import ai, audit, checklist, notifications, services, throttle
from .forms import OrgSettingsForm, RequestForm, SignupForm
from .models import APIKey, ItemStatus, Membership, Organization, Pack, Request, RequestItem, Submission
from .utils import client_ip, phone_hint

User = get_user_model()

EXAMPLES = [
    "Need his PAN card, Aadhaar and ask him how he heard about this role",
    "W-9 and a current certificate of insurance",
    "Last 3 salary slips, bank statement and notice period",
    "Photo ID, proof of address and signature",
]


def org_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        membership = getattr(request.user, "membership", None)
        if membership is None:
            return render(request, "core/no_org.html", status=403)
        request.org = membership.org
        return view(request, *args, **kwargs)
    return login_required(wrapper)


class ThrottledLoginView(auth_views.LoginView):
    def get_context_data(self, **kwargs):
        return super().get_context_data(allow_signup=settings.ALLOW_SIGNUP, **kwargs)

    def post(self, request, *args, **kwargs):
        if not throttle.allow("login", client_ip(request) or "unknown"):
            return throttle.too_many(request, "Too many sign-in attempts. Please wait a few minutes and try again.")
        return super().post(request, *args, **kwargs)


@throttle.throttled("signup")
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
        messages.success(request, "Welcome! Start by describing what you need.")
        return redirect("request_new")
    return render(request, "core/signup.html", {"form": form})


@org_required
def dashboard(request):
    status = request.GET.get("status", "")
    q = (request.GET.get("q") or "").strip()[:100]
    qs = Request.objects.filter(org=request.org).prefetch_related("items")
    if status == "review":
        qs = qs.filter(status=Request.OPEN, items__status=ItemStatus.NEEDS_REVIEW).distinct()
    elif status in dict(Request.STATUS_CHOICES):
        qs = qs.filter(status=status)
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(recipient_name__icontains=q) | Q(recipient_email__icontains=q)
                       | Q(recipient_phone__icontains=q) | Q(external_ref__icontains=q))
    page = Paginator(qs, 20).get_page(request.GET.get("page"))
    chips = [("", "All"), ("open", "Open"), ("review", "To review"), ("complete", "Complete"),
             ("expired", "Expired"), ("cancelled", "Cancelled")]
    return render(request, "core/dashboard.html", {
        "page": page, "status": status, "q": q, "chips": chips, "stats": services.org_stats(request.org),
        "total": Request.objects.filter(org=request.org).count()})


def _pack_cards(org):
    return [{"slug": p.slug, "name": p.name, "industry": p.industry, "count": len(p.items.all()), "custom": p.is_custom}
            for p in services.available_packs(org)]


@org_required
def request_new(request):
    form = RequestForm(request.POST or None, org=request.org)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        common = dict(title=d["title"], items=d["items"], pack=d["pack"], due_at=d["due_at"], message=d["message"])
        primary = {"name": d["recipient_name"], "email": d["recipient_email"].lower(), "phone": d["recipient_phone"]}
        try:
            if form.extra_people:
                made, failed = services.create_bulk(request.org, request.user, [primary] + form.extra_people, **common)
            else:
                made = [services.create_request(request.org, request.user, d["title"], primary["name"], primary["email"],
                                                primary["phone"], items=d["items"], pack=d["pack"], due_at=d["due_at"],
                                                message=d["message"])]
                failed = []
            if not made:
                raise services.ServiceError("; ".join(f"{n}: {e}" for n, e in failed))
        except services.ServiceError as exc:
            form.add_error(None, str(exc))
        else:
            if d["save_template"] and d["items"]:
                try:
                    services.save_template(request.org, d["title"] or "My template", d["items"])
                except services.ServiceError:
                    pass
            for name, err in failed:
                messages.error(request, f"Couldn't send to {name}: {err}")
            if len(made) == 1:
                messages.success(request, f"Sent to {made[0].recipient_name}. We'll chase them for you.")
                return redirect("request_detail", pk=made[0].pk)
            messages.success(request, f"Sent to {len(made)} people. We'll chase them for you.")
            return redirect("dashboard")
    return render(request, "core/request_new.html", {
        "form": form, "packs": _pack_cards(request.org), "examples": EXAMPLES, "ai_on": ai.ai_enabled(),
        "items_json_value": (form.data.get("items_json") if form.is_bound else "") or "",
        "step": 3 if form.is_bound else 1, "phone_hint": phone_hint()})


@org_required
@require_POST
def draft(request):
    """Turns plain English (or a saved pack) into checklist items for the builder."""
    if not throttle.allow("draft", f"org{request.org.pk}"):
        return throttle.too_many(request, "Slow down a little. Try again in a minute.")
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if body.get("pack"):
        pack = services.available_packs(request.org).filter(slug=str(body["pack"])).first()
        if not pack:
            return JsonResponse({"ok": False, "error": "That template doesn't exist."}, status=404)
        items = checklist.clean_items(checklist.pack_items(pack), strict=False, allow_pattern=True)
        return JsonResponse({"ok": True, "title": pack.name, "items": items, "source": "template"})
    text = str(body.get("text") or "").strip()
    if len(text) < 3:
        return JsonResponse({"ok": False, "error": "Tell us what you need first."}, status=400)
    built = ai.build_checklist(text)
    if not built["items"]:
        return JsonResponse({"ok": False, "error": "We couldn't find anything to ask for. Try naming the documents, like \"PAN card and bank statement\"."}, status=422)
    return JsonResponse({"ok": True, **built})


@org_required
def request_detail(request, pk):
    req = get_object_or_404(Request.objects.select_related("created_by").prefetch_related("items__submissions"), pk=pk, org=request.org)
    events = req.audit_events.all()[:100]
    return render(request, "core/request_detail.html", {
        "req": req, "events": events, "link": notifications.request_link(req),
        "wa_link": notifications.whatsapp_link(req), "share_text": notifications.share_text(req)})


@org_required
@require_POST
def request_action(request, pk):
    req = get_object_or_404(Request.objects.prefetch_related("items"), pk=pk, org=request.org)
    action = request.POST.get("action")
    try:
        if action == "remind":
            sent = services.send_reminder(req, request.user)
            (messages.success if sent else messages.warning)(
                request, "Reminder sent." if sent else "We couldn't deliver the reminder. Check their contact details.")
        elif action == "cancel":
            services.cancel_request(req, request.user)
            messages.success(request, "Request cancelled. The link no longer works.")
        elif action == "extend":
            services.extend_request(req, request.user)
            messages.success(request, "Added 14 days. The link works again.")
        elif action == "template":
            items = [dict(label=i.label, help_text=i.help_text, kind=i.kind, required=i.required, rules=i.rules) for i in req.items.all()]
            services.save_template(request.org, req.title, items)
            messages.success(request, "Saved as a template. You'll find it when you create a new request.")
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
    if inline and sub.content_type == "pdf":
        # The browser's PDF viewer can't run in a sandboxed frame, so PDFs get a locked-down policy without `sandbox`.
        resp["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'"
    else:
        resp["Content-Security-Policy"] = "default-src 'none'; sandbox; frame-ancestors 'self'"
    resp["X-Frame-Options"] = "SAMEORIGIN"
    return resp


@org_required
def submission_file(request, pk, sub_id):
    sub = get_object_or_404(Submission.objects.select_related("item__request"), pk=sub_id,
                            item__request__pk=pk, item__request__org=request.org)
    inline = request.GET.get("view") == "1"
    audit.log(request.org, "file.viewed" if inline else "file.downloaded", sub.item.request,
              actor=f"staff:{request.user.email}", detail={"submission": sub.pk})
    return _download(sub, inline=inline)


@org_required
def request_zip(request, pk):
    req = get_object_or_404(Request.objects.prefetch_related("items__submissions"), pk=pk, org=request.org)
    data = services.build_packet(req)
    audit.log(request.org, "zip.downloaded", req, actor=f"staff:{request.user.email}")
    resp = HttpResponse(data, content_type="application/zip")
    resp["Content-Disposition"] = f'attachment; filename="packet-{str(req.pk)[:8]}.zip"'
    resp["Cache-Control"] = "private, no-store"
    return resp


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
        elif action == "delete_template":
            get_object_or_404(Pack, pk=request.POST.get("pack_id"), org=org).delete()
            messages.success(request, "Template deleted.")
            return redirect("settings")
    return render(request, "core/settings.html", {
        "form": form, "org": org, "keys": org.api_keys.filter(revoked_at__isnull=True),
        "templates": org.templates.prefetch_related("items"), "ai_on": ai.ai_enabled(),
        "new_key": request.session.pop("new_key", None), "site_url": settings.SITE_URL})
