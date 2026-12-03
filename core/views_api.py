import json
from datetime import date
from functools import wraps

from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import ai, services, throttle
from .models import APIKey, Pack, Request, Submission
from .notifications import request_link
from .utils import normalize_phone
from .views_staff import _download


def _err(msg, status=400):
    return JsonResponse({"error": msg}, status=status)


def api_auth(view):
    @csrf_exempt
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        header = request.META.get("HTTP_AUTHORIZATION", "")
        key = APIKey.authenticate(header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else "")
        if not key:
            return _err("Missing or invalid API key. Send 'Authorization: Bearer <key>'.", 401)
        if not throttle.allow("api", f"key{key.pk}"):
            resp = _err("Rate limit reached. Try again in a minute.", 429)
            resp["Retry-After"] = "60"
            return resp
        if not key.last_used_at or (timezone.now() - key.last_used_at).total_seconds() > 60:
            key.last_used_at = timezone.now()
            key.save(update_fields=["last_used_at"])
        request.org = key.org
        return view(request, *args, **kwargs)
    return wrapper


def _body(request):
    if len(request.body) > 100_000:
        return None, _err("Body too large.", 413)
    try:
        body = json.loads(request.body or b"{}")
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return None, _err("Body must be a JSON object.")
    return body, None


def _serialize(req):
    return {"id": str(req.id), "status": req.status, "title": req.title, "external_ref": req.external_ref,
            "link": request_link(req), "delivery_status": req.delivery_status,
            "created_at": req.created_at.isoformat(), "opened_at": req.opened_at.isoformat() if req.opened_at else None,
            "due_date": req.due_at.isoformat() if req.due_at else None,
            "completed_at": req.completed_at.isoformat() if req.completed_at else None,
            "recipient": {"name": req.recipient_name, "email": req.recipient_email, "phone": req.recipient_phone},
            "progress": {"verified": req.verified_count, "required": req.required_count},
            "items": [{"id": i.id, "label": i.label, "kind": i.kind, "status": i.status, "message": i.message,
                       "value": i.text_value or None} for i in req.items.all()]}


def _create(request):
    body, error = _body(request)
    if error:
        return error
    rec = body.get("recipient") or {}
    title, name = (body.get("title") or "").strip(), (rec.get("name") or "").strip()
    text = str(body.get("text") or "").strip()
    if not name or not (title or text):
        return _err("'title' (or 'text') and 'recipient.name' are required.")
    phone = normalize_phone(rec.get("phone", ""))
    if phone is None:
        return _err("recipient.phone isn't a valid phone number.")
    email = (rec.get("email") or "").strip().lower()
    if email and ("@" not in email or len(email) > 254):
        return _err("recipient.email isn't valid.")
    pack = None
    if body.get("pack"):
        pack = Pack.objects.filter(slug=body["pack"]).filter(org__isnull=True).first() or \
            Pack.objects.filter(slug=body["pack"], org=request.org).first()
        if not pack:
            return _err(f"Unknown pack '{body['pack']}'.")
    due = None
    if body.get("due_date"):
        try:
            due = date.fromisoformat(body["due_date"])
        except (ValueError, TypeError):
            return _err("due_date must look like 2026-12-31.")
    items = body.get("items") if not pack else None
    if not pack and not isinstance(items, list):
        if not text:
            return _err("Send 'pack', a list of 'items', or plain-English 'text'.")
        built = ai.build_checklist(text)  # e.g. "Need his PAN card, Aadhaar and ask how he heard about us"
        if not built["items"]:
            return _err("We couldn't find anything to ask for in 'text'.", 422)
        items, title = built["items"], title or built["title"]
    try:
        req = services.create_request(
            request.org, None, title, name, email, phone, items=items, pack=pack, due_at=due,
            message=str(body.get("message") or ""), external_ref=str(body.get("external_ref") or ""),
            notify=body.get("notify", True) is not False, trusted_rules=True)
    except services.ServiceError as exc:
        return _err(str(exc))
    return JsonResponse(_serialize(req), status=201)


def _list(request):
    qs = Request.objects.filter(org=request.org).prefetch_related("items")
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    if request.GET.get("external_ref"):
        qs = qs.filter(external_ref=request.GET["external_ref"])
    try:
        limit = max(1, min(int(request.GET.get("limit", 25)), 100))
        offset = max(0, int(request.GET.get("offset", 0)))
    except ValueError:
        return _err("limit and offset must be numbers.")
    total = qs.count()
    return JsonResponse({"total": total, "results": [_serialize(r) for r in qs[offset:offset + limit]]})


@api_auth
@require_http_methods(["GET", "POST"])
def requests_collection(request):
    return _create(request) if request.method == "POST" else _list(request)


create = requests_collection  # older name


@api_auth
@require_http_methods(["POST"])
def draft(request):
    """Plain English in, checklist items out. Nothing is created or sent."""
    body, error = _body(request)
    if error:
        return error
    text = str(body.get("text") or "").strip()
    if len(text) < 3:
        return _err("'text' is required.")
    built = ai.build_checklist(text)
    return JsonResponse(built, status=200 if built["items"] else 422)


@api_auth
@require_http_methods(["GET"])
def detail(request, pk):
    return JsonResponse(_serialize(get_object_or_404(Request.objects.prefetch_related("items"), pk=pk, org=request.org)))


@api_auth
@require_http_methods(["POST"])
def cancel(request, pk):
    req = get_object_or_404(Request, pk=pk, org=request.org)
    try:
        services.cancel_request(req, None)
    except services.ServiceError as exc:
        return _err(str(exc), 409)
    return JsonResponse(_serialize(req))


@api_auth
@require_http_methods(["POST"])
def remind(request, pk):
    req = get_object_or_404(Request, pk=pk, org=request.org)
    try:
        sent = services.send_reminder(req, None)
    except services.ServiceError as exc:
        return _err(str(exc), 409)
    return JsonResponse({"sent": bool(sent)})


@api_auth
@require_http_methods(["GET"])
def file(request, pk, sub_id):
    sub = get_object_or_404(Submission.objects.select_related("item__request"), pk=sub_id,
                            item__request__pk=pk, item__request__org=request.org)
    return _download(sub)
