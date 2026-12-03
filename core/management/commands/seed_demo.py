from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from core import services
from core.models import Membership, Organization, Pack


class Command(BaseCommand):
    help = "Create a demo account (demo@example.com / demo-password-123) with one sample request."

    def handle(self, *args, **opts):
        User = get_user_model()
        user, created = User.objects.get_or_create(username="demo@example.com", defaults={"email": "demo@example.com"})
        if created:
            user.set_password("demo-password-123")
            user.save()
            org = Organization.objects.create(name="Demo Contracting")
            Membership.objects.create(user=user, org=org)
            req = services.create_request(org, user, "Onboarding for Sample Roofing", "Sample Roofing", "roof@example.com",
                                          pack=Pack.objects.get(slug="subcontractor-onboarding"))
            hire = services.create_request(org, user, "Joining documents", "Priya Nair", phone="9876543210",
                                           pack=Pack.objects.get(slug="candidate-onboarding-india"))
            self.stdout.write(f"Recipient links: /r/{req.token}/  /r/{hire.token}/")
        self.stdout.write("Sign in as demo@example.com / demo-password-123")
