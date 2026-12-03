from django import template

register = template.Library()

EVENTS = {
    "org.created": "Account created", "request.created": "Request created", "request.invite_sent": "Link sent to recipient",
    "request.invite_failed": "Couldn't send the link", "request.reminded": "Reminder sent", "request.reminder_failed": "Reminder failed",
    "request.completed": "Everything verified", "request.cancelled": "Cancelled", "request.extended": "Given more time",
    "request.escalated": "You were told this one is stuck", "request.purged": "Deleted under retention policy",
    "recipient.opened": "Recipient opened the link", "recipient.consented": "Recipient agreed to share",
    "item.verified": "Item verified", "item.needs_fix": "Item needs a fix", "item.needs_review": "Item sent for review",
    "item.approved": "Item approved", "item.rejected": "Item sent back", "file.viewed": "File viewed", "file.downloaded": "File downloaded",
    "zip.downloaded": "Packet downloaded", "webhook.delivered": "Delivered to your system", "webhook.failed": "Delivery failed",
}
ICONS = {"txt": "i-file", "pdf": "i-file", "png": "i-file", "jpg": "i-file"}


@register.filter
def event_label(action):
    return EVENTS.get(action, str(action).replace(".", " ").replace("_", " ").capitalize())


@register.filter
def kind_icon(kind):
    return {"document": "i-file", "text": "i-text", "longtext": "i-long", "choice": "i-list", "date": "i-cal",
            "yesno": "i-yn", "signature": "i-pen"}.get(kind, "i-file")


@register.filter
def kind_label(kind):
    return {"document": "Document", "text": "Short answer", "longtext": "Long answer", "choice": "Pick one", "date": "Date",
            "yesno": "Yes or no", "signature": "Signature"}.get(kind, kind)


@register.filter
def check_class(ok):
    return "st-verified" if ok is True else "st-needs_fix" if ok is False else "st-pending"
