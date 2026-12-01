import hashlib
import hmac
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone


def new_token():
    return secrets.token_urlsafe(32)  # 256 bits: unguessable recipient link


def default_expiry():
    return timezone.now() + timedelta(days=settings.REQUEST_TTL_DAYS)


def _sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Organization(models.Model):
    name = models.CharField(max_length=120)
    webhook_url = models.URLField(blank=True)
    webhook_secret = models.CharField(max_length=64, blank=True)
    reminder_every_days = models.PositiveSmallIntegerField(default=2)
    max_reminders = models.PositiveSmallIntegerField(default=4)
    retention_days = models.PositiveIntegerField(default=365)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class Membership(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="membership")
    org = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=10, default="owner")

    def __str__(self):
        return f"{self.user} @ {self.org}"


class APIKey(models.Model):
    org = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(max_length=80)
    prefix = models.CharField(max_length=12, unique=True)
    key_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def issue(cls, org, name):
        raw = "hf_" + secrets.token_urlsafe(32)
        return cls.objects.create(org=org, name=name, prefix=raw[:11], key_hash=_sha(raw)), raw

    @classmethod
    def authenticate(cls, raw):
        if not raw or not raw.startswith("hf_") or len(raw) < 20:
            return None
        key = cls.objects.select_related("org").filter(prefix=raw[:11], revoked_at__isnull=True).first()
        if key and hmac.compare_digest(key.key_hash, _sha(raw)):
            return key
        return None

    def __str__(self):
        return f"{self.name} ({self.prefix}...)"


class ItemStatus:
    PENDING, VERIFIED, NEEDS_FIX, NEEDS_REVIEW = "pending", "verified", "needs_fix", "needs_review"
    CHOICES = [(PENDING, "Waiting"), (VERIFIED, "Verified"), (NEEDS_FIX, "Needs a fix"), (NEEDS_REVIEW, "In review")]


DOCUMENT, TEXT = "document", "text"
KIND_CHOICES = [(DOCUMENT, "Document"), (TEXT, "Text answer")]


class Pack(models.Model):
    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=120)
    industry = models.CharField(max_length=80)
    description = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["industry", "name"]

    def __str__(self):
        return f"{self.industry}: {self.name}"


class PackItem(models.Model):
    pack = models.ForeignKey(Pack, on_delete=models.CASCADE, related_name="items")
    label = models.CharField(max_length=120)
    help_text = models.CharField(max_length=300, blank=True)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=DOCUMENT)
    required = models.BooleanField(default=True)
    rules = models.JSONField(default=dict, blank=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]


class Request(models.Model):
    OPEN, COMPLETE, CANCELLED, EXPIRED = "open", "complete", "cancelled", "expired"
    STATUS_CHOICES = [(OPEN, "Open"), (COMPLETE, "Complete"), (CANCELLED, "Cancelled"), (EXPIRED, "Expired")]
    NOT_CONFIGURED, PENDING, DELIVERED, FAILED = "not_configured", "pending", "delivered", "failed"
    DELIVERY_CHOICES = [(NOT_CONFIGURED, "No webhook"), (PENDING, "Pending"), (DELIVERED, "Delivered"), (FAILED, "Failed")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    org = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="requests")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    title = models.CharField(max_length=160)
    message = models.TextField(blank=True, max_length=1000)
    recipient_name = models.CharField(max_length=120)
    recipient_email = models.EmailField(blank=True)
    recipient_phone = models.CharField(max_length=20, blank=True)
    external_ref = models.CharField(max_length=120, blank=True, db_index=True)
    token = models.CharField(max_length=64, unique=True, default=new_token, editable=False)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=OPEN)
    due_at = models.DateField(null=True, blank=True)
    expires_at = models.DateTimeField(default=default_expiry)
    consent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    last_reminded_at = models.DateTimeField(null=True, blank=True)
    reminder_count = models.PositiveSmallIntegerField(default=0)
    delivery_status = models.CharField(max_length=15, choices=DELIVERY_CHOICES, default=NOT_CONFIGURED)
    delivery_attempts = models.PositiveSmallIntegerField(default=0)
    last_delivery_attempt_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["org", "status"])]

    def __str__(self):
        return self.title

    @property
    def is_expired(self):
        return self.status == self.EXPIRED or (self.status == self.OPEN and timezone.now() >= self.expires_at)

    @property
    def required_items(self):
        return [i for i in self.items.all() if i.required]

    @property
    def verified_count(self):
        return sum(1 for i in self.required_items if i.status == ItemStatus.VERIFIED)

    @property
    def required_count(self):
        return len(self.required_items)

    @property
    def recipient_done(self):
        req = self.required_items
        return bool(req) and all(i.status in (ItemStatus.VERIFIED, ItemStatus.NEEDS_REVIEW) for i in req)

    def refresh_status(self):
        """Mark complete when every required item is verified. Returns True only on the transition."""
        if self.status != self.OPEN:
            return False
        required = self.items.filter(required=True)
        if required.exists() and not required.exclude(status=ItemStatus.VERIFIED).exists():
            self.status, self.completed_at = self.COMPLETE, timezone.now()
            self.save(update_fields=["status", "completed_at"])
            return True
        return False


class RequestItem(models.Model):
    request = models.ForeignKey(Request, on_delete=models.CASCADE, related_name="items")
    label = models.CharField(max_length=120)
    help_text = models.CharField(max_length=300, blank=True)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=DOCUMENT)
    required = models.BooleanField(default=True)
    rules = models.JSONField(default=dict, blank=True)
    order = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=15, choices=ItemStatus.CHOICES, default=ItemStatus.PENDING)
    message = models.CharField(max_length=300, blank=True)
    text_value = models.CharField(max_length=500, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.label


def submission_path(instance, filename):
    item = instance.item
    return f"org{item.request.org_id}/{item.request_id}/{filename}"


class Submission(models.Model):
    item = models.ForeignKey(RequestItem, on_delete=models.CASCADE, related_name="submissions")
    file = models.FileField(upload_to=submission_path, max_length=300)
    original_name = models.CharField(max_length=200)
    content_type = models.CharField(max_length=40)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64, db_index=True)
    status = models.CharField(max_length=15, choices=ItemStatus.CHOICES)
    result = models.JSONField(default=dict)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class AuditEvent(models.Model):
    """Append-only log of who did what, and when."""
    org = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="audit_events")
    request = models.ForeignKey(Request, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_events")
    request_title = models.CharField(max_length=160, blank=True)
    action = models.CharField(max_length=60)
    actor = models.CharField(max_length=160, default="system")
    detail = models.JSONField(default=dict, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise PermissionError("Audit events are append-only.")
        super().save(*args, **kwargs)
