import json
from datetime import date
from functools import wraps

from django.conf import settings
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import services
from .models import Pack, Request, Submission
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
        key = APIKey_auth(header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else "")
        if not key:
            return _err("Missing or invalid API key. Send 'Authorization: Bearer <key>'.", 401)
        if not key.last_used_at or (timezone.now() - key.last_used_at).seconds > 60:
            key.last_used_at = timezone.now()
            key.save(update_fields=["last_used_at"])
        request.org = key.org
        return view(request, *args, **kwargs)
    return wrapper


def APIKey_auth(raw):
    from .models import APIKey
    return APIKey.authenticate(raw)


def _serialize(req):
    return {"id": str(req.id), "status": req.status, "title": req.title, "external_ref": req.external_ref,
            "link": request_link(req), "delivery_status": req.delivery_status,
            "progress": {"verified": req.verified_count, "required": req.required_count},
            "items": [{"id": i.id, "label": i.label, "kind": i.kind, "status": i.status, "value": i.text_value or None}
                      for i in req.items.all()]}


@api_auth
@require_http_methods(["POST"])
def create(request):
    if len(request.body) > 100_000:
        return _err("Body too large.", 413)
    try:
        body = json.loads(request.body or b"{}")
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return _err("Body must be a JSON object.")
    rec = body.get("recipient") or {}
    title, name = (body.get("title") or "").strip(), (rec.get("name") or "").strip()
    if not title or not name:
        return _err("'title' and 'recipient.name' are required.")
    phone = normalize_phone(rec.get("phone", ""))
    if phone is None:
        return _err("recipient.phone isn't a valid US number.")
    email = (rec.get("email") or "").strip().lower()
    if email and ("@" not in email or len(email) > 254):
        return _err("recipient.email isn't valid.")
    pack = None
    if body.get("pack"):
        pack = Pack.objects.filter(slug=body["pack"]).first()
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
        return _err("Send either 'pack' or a list of 'items'.")
    try:
        req = services.create_request(
            request.org, None, title, name, email, phone, items=items, pack=pack, due_at=due,
            message=str(body.get("message") or ""), external_ref=str(body.get("external_ref") or ""),
            notify=body.get("notify", True) is not False)
    except services.ServiceError as exc:
        return _err(str(exc))
    return JsonResponse(_serialize(req), status=201)


@api_auth
@require_http_methods(["GET"])
def detail(request, pk):
    return JsonResponse(_serialize(get_object_or_404(Request, pk=pk, org=request.org)))


@api_auth
@require_http_methods(["GET"])
def file(request, pk, sub_id):
    sub = get_object_or_404(Submission.objects.select_related("item__request"), pk=sub_id,
                            item__request__pk=pk, item__request__org=request.org)
    return _download(sub)
