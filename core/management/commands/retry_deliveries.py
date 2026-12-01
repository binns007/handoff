from django.core.management.base import BaseCommand

from core import services


class Command(BaseCommand):
    help = "Retry failed webhook deliveries with backoff. Run every few minutes from cron."

    def handle(self, *args, **opts):
        self.stdout.write(f"delivered={services.retry_due_deliveries()}")
