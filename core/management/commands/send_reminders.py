from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from core import services
from core.models import Request


class Command(BaseCommand):
    help = "Expire stale requests, send due reminders, and tell staff about stuck ones. Run hourly from cron."

    def handle(self, *args, **opts):
        now = timezone.now()
        expired = Request.objects.filter(status=Request.OPEN, expires_at__lte=now).update(status=Request.EXPIRED)
        sent = escalated = 0
        for req in Request.objects.filter(status=Request.OPEN).select_related("org", "created_by").prefetch_related("items"):
            org = req.org
            if services.escalate_if_stuck(req, now):
                escalated += 1
            if req.reminder_count >= org.max_reminders or req.recipient_done:
                continue
            last = req.last_reminded_at or req.created_at
            if now - last < timedelta(days=org.reminder_every_days):
                continue
            try:
                services.send_reminder(req)
                sent += 1
            except services.ServiceError:
                pass
        self.stdout.write(f"expired={expired} reminders_sent={sent} escalated={escalated}")
