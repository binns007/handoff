"""Tiny cache-backed rate limiter. Counts per (scope, identifier) in a fixed window.

Uses Django's cache: per-process with the default locmem cache, shared across workers with REDIS_URL.
"""
from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse

from .utils import client_ip


def allow(scope, ident):
    """Count one hit. Returns True while the caller is under the limit."""
    limit, window = settings.THROTTLE[scope]
    key = f"thr:{scope}:{ident}"
    cache.add(key, 0, window)
    try:
        n = cache.incr(key)
    except ValueError:  # expired between add and incr
        cache.set(key, 1, window)
        n = 1
    return n <= limit


def wants_json(request):
    return "application/json" in request.headers.get("Accept", "") or request.headers.get("X-Requested-With") == "fetch"


def too_many(request, message="Too many attempts. Please wait a minute and try again."):
    if wants_json(request):
        resp = JsonResponse({"ok": False, "error": message}, status=429)
    else:
        resp = HttpResponse(message, status=429, content_type="text/plain")
    resp["Retry-After"] = "60"
    return resp


def throttled(scope, ident=None):
    """Decorator. `ident(request, *args, **kwargs)` defaults to the client IP."""
    def deco(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            who = ident(request, *args, **kwargs) if ident else (client_ip(request) or "unknown")
            if not allow(scope, who):
                return too_many(request)
            return view(request, *args, **kwargs)
        return wrapper
    return deco
