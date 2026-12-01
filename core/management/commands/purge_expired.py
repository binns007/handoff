from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from core import audit
from core.models import Organization, Request, Submission


class Command(BaseCommand):
    help = "Delete files and records of finished requests older than each organization's retention period."

    def handle(self, *args, **opts):
        purged = 0
        for org in Organization.objects.all():
            cutoff = timezone.now() - timedelta(days=org.retention_days)
            for req in Request.objects.filter(org=org, created_at__lt=cutoff).exclude(status=Request.OPEN):
                for sub in Submission.objects.filter(item__request=req):
                    sub.file.delete(save=False)
                audit.log(org, "request.purged", req, detail={"title": req.title})
                req.delete()
                purged += 1
        self.stdout.write(f"purged={purged}")
