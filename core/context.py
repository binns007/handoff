from .models import ItemStatus, RequestItem


def staff(request):
    user = getattr(request, "user", None)
    membership = getattr(user, "membership", None) if user and user.is_authenticated else None
    if not membership:
        return {}
    count = RequestItem.objects.filter(request__org=membership.org, status=ItemStatus.NEEDS_REVIEW,
                                       request__status="open").count()
    return {"review_count": count, "current_org": membership.org}
