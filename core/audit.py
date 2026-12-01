from .models import AuditEvent


def log(org, action, request=None, actor="system", detail=None, ip=None):
    return AuditEvent.objects.create(
        org=org, request=request, request_title=(request.title if request else ""),
        action=action, actor=actor[:160], detail=detail or {}, ip=ip or None,
    )
