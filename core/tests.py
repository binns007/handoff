import io
import json
import shutil
import tempfile
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from PIL import Image

from . import ai, checklist, services, validation
from .models import APIKey, AuditEvent, ItemStatus, Membership, Organization, Pack, Request, RequestItem, Submission
from .utils import normalize_phone

User = get_user_model()
TMP = tempfile.mkdtemp()


def make_pdf(text):
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offs:
        out += b"%010d 00000 n \n" % off
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, x)


def png(size=(800, 800)):
    buf = io.BytesIO()
    Image.new("RGB", size, "white").save(buf, "PNG")
    return buf.getvalue()


W9 = "Form W-9 Request for Taxpayer Identification Number and Certification Give Form to the requester"
COI = "CERTIFICATE OF LIABILITY INSURANCE Policy period 01/01/2024 to {d} Each occurrence 1,000,000"


def up(data, name="f.pdf"):
    return SimpleUploadedFile(name, data, content_type="application/octet-stream")


def fake_item(**rules):
    return RequestItem(label="Doc", kind="document", rules=rules)


@override_settings(MEDIA_ROOT=TMP)
class Base(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP, ignore_errors=True)

    def setUp(self):
        self.org = Organization.objects.create(name="Acme Co")
        self.user = User.objects.create_user("owner@acme.test", "owner@acme.test", "pw-long-enough-1")
        Membership.objects.create(user=self.user, org=self.org)
        self.pack = Pack.objects.get(slug="subcontractor-onboarding")

    def make_request(self, **kw):
        kw.setdefault("email", "sub@example.com")
        return services.create_request(self.org, self.user, "Onboarding", "Sam Sub", pack=kw.pop("pack", self.pack), **kw)

    def items(self, req):
        return {i.label: i for i in req.items.all()}


class ValidationTests(TestCase):
    def test_w9_pdf_verified(self):
        self.assertEqual(validation.validate_document(fake_item(keywords_any=["Form W-9"]), make_pdf(W9)).status, "verified")

    def test_wrong_document_needs_fix(self):
        r = validation.validate_document(fake_item(keywords_any=["Form W-9"]), make_pdf("Grocery list eggs milk bread butter cheese"))
        self.assertEqual(r.status, "needs_fix")
        self.assertIn("doesn't look like", r.message)

    def test_expired_needs_fix_and_future_verified(self):
        item = fake_item(keywords_any=["certificate"], expiry=True)
        self.assertEqual(validation.validate_document(item, make_pdf(COI.format(d="01/01/2020"))).status, "needs_fix")
        future = (date.today() + timedelta(days=200)).strftime("%m/%d/%Y")
        self.assertEqual(validation.validate_document(item, make_pdf(COI.format(d=future))).status, "verified")

    def test_no_date_goes_to_review_not_verified(self):
        r = validation.validate_document(fake_item(expiry=True), make_pdf("Certificate of insurance with no dates at all here ok"))
        self.assertEqual(r.status, "needs_review")

    def test_image_is_never_auto_verified_with_content_rules(self):
        self.assertEqual(validation.validate_document(fake_item(keywords_any=["W-9"]), png()).status, "needs_review")

    def test_image_without_rules_goes_to_review(self):
        self.assertEqual(validation.validate_document(fake_item(), png()).status, "needs_review")

    def test_auto_approve_only_without_content_rules(self):
        self.assertEqual(validation.validate_document(fake_item(auto_approve=True), png()).status, "verified")

    def test_always_review_overrides_passing_checks(self):
        r = validation.validate_document(fake_item(keywords_any=["Form W-9"], always_review=True), make_pdf(W9))
        self.assertEqual(r.status, "needs_review")

    def test_spoofed_extension_rejected(self):
        self.assertEqual(validation.validate_document(fake_item(), b"MZ\x90 not a pdf at all, just text renamed").status, "needs_fix")

    def test_empty_and_tiny_and_corrupt(self):
        self.assertEqual(validation.validate_document(fake_item(), b"").status, "needs_fix")
        self.assertEqual(validation.validate_document(fake_item(), png((50, 50))).status, "needs_fix")
        self.assertEqual(validation.validate_document(fake_item(), b"\x89PNG\r\n\x1a\n" + b"junk" * 50).status, "needs_fix")
        self.assertEqual(validation.validate_document(fake_item(), b"%PDF-1.4 garbage garbage").status, "needs_fix")

    def test_broken_hook_cannot_break_uploads(self):
        with override_settings(VALIDATION_HOOKS=["nonexistent.module.fn"]):
            self.assertEqual(validation.validate_document(fake_item(), png()).status, "needs_review")

    def test_text_validation(self):
        item = RequestItem(label="EIN", kind="text", rules={"pattern": r"\d{2}-\d{7}"})
        self.assertEqual(validation.validate_text(item, "12-3456789").status, "verified")
        self.assertEqual(validation.validate_text(item, "nope").status, "needs_fix")
        self.assertEqual(validation.validate_text(item, "   ").status, "needs_fix")

    def test_find_dates_handles_junk(self):
        self.assertEqual(validation.find_dates("13/45/2024 and 02/30/2024"), [])
        self.assertEqual(validation.find_dates("Expires Mar 5, 2031"), [date(2031, 3, 5)])

    @override_settings(DEFAULT_COUNTRY="US")
    def test_phone_normalization(self):
        self.assertEqual(normalize_phone("(555) 123-4567"), "+15551234567")
        self.assertEqual(normalize_phone(""), "")
        self.assertIsNone(normalize_phone("abc"))
        self.assertIsNone(normalize_phone("12345"))


class FlowTests(Base):
    def test_create_sends_invite_with_link(self):
        req = self.make_request()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f"/r/{req.token}/", mail.outbox[0].body)
        self.assertEqual(req.items.count(), 3)

    def test_needs_contact_method_and_items(self):
        with self.assertRaises(services.ServiceError):
            services.create_request(self.org, self.user, "x", "y", pack=self.pack)
        with self.assertRaises(services.ServiceError):
            services.create_request(self.org, self.user, "x", "y", email="a@b.co", items=[])

    def test_full_happy_path_completes_and_delivers(self):
        self.org.webhook_url, self.org.webhook_secret = "https://hooks.example.com/in", "s3cret"
        self.org.save()
        req = self.make_request()
        c = Client()
        url = f"/r/{req.token}/"
        self.assertContains(c.get(url), "I agree to share")
        c.post(url, {"consent": "1"})
        items = self.items(req)
        sent = {}

        def fake_post(u, body, headers):
            sent.update(url=u, body=body, headers=headers)
            return 200
        future = (date.today() + timedelta(days=300)).strftime("%m/%d/%Y")
        with mock.patch.object(services, "_post", fake_post):
            c.post(f"{url}i/{items['Form W-9'].pk}/", {"file": up(make_pdf(W9))})
            c.post(f"{url}i/{items['Certificate of insurance'].pk}/", {"file": up(make_pdf(COI.format(d=future)))})
            c.post(f"{url}i/{items['Contractor license'].pk}/", {"file": up(png(), "lic.png")})
            req.refresh_from_db()
            self.assertEqual(req.status, "open")  # license awaits a human
            self.assertContains(c.get(url), "reviewing it")
            self.client.force_login(self.user)
            self.client.post(f"/requests/{req.pk}/items/{items['Contractor license'].pk}/review/", {"decision": "approve"})
        req.refresh_from_db()
        self.assertEqual(req.status, "complete")
        self.assertEqual(req.delivery_status, "delivered")
        body = json.loads(sent["body"])
        self.assertEqual(body["event"], "request.completed")
        ts = sent["headers"]["X-Handoff-Timestamp"]
        self.assertEqual(sent["headers"]["X-Handoff-Signature"], "sha256=" + services.sign("s3cret", ts, sent["body"]))
        self.assertTrue(AuditEvent.objects.filter(request=req, action="request.completed").exists())
        self.assertEqual(self.client.get(f"/requests/{req.pk}/zip/").status_code, 200)

    def test_wrong_upload_gives_plain_message_and_allows_retry(self):
        req = self.make_request()
        c = Client()
        c.post(f"/r/{req.token}/", {"consent": "1"})
        w9 = self.items(req)["Form W-9"]
        r = c.post(f"/r/{req.token}/i/{w9.pk}/", {"file": up(make_pdf("Pizza menu with many tasty things to eat today"))}, follow=True)
        self.assertContains(r, "doesn&#x27;t look like")
        w9.refresh_from_db()
        self.assertEqual(w9.status, "needs_fix")
        c.post(f"/r/{req.token}/i/{w9.pk}/", {"file": up(make_pdf(W9))})
        w9.refresh_from_db()
        self.assertEqual(w9.status, "verified")
        self.assertEqual(w9.submissions.count(), 2)

    def test_consent_required_before_upload(self):
        req = self.make_request()
        w9 = self.items(req)["Form W-9"]
        r = Client().post(f"/r/{req.token}/i/{w9.pk}/", {"file": up(make_pdf(W9))})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Submission.objects.count(), 0)

    def test_bad_tokens_expired_cancelled(self):
        c = Client()
        self.assertEqual(c.get("/r/not-a-real-token/").status_code, 404)
        req = self.make_request()
        Request.objects.filter(pk=req.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(c.get(f"/r/{req.token}/").status_code, 410)
        req.refresh_from_db()
        self.assertEqual(req.status, "expired")
        req2 = self.make_request()
        services.cancel_request(req2, self.user)
        self.assertEqual(c.get(f"/r/{req2.token}/").status_code, 410)

    def test_upload_limits(self):
        req = self.make_request()
        w9 = self.items(req)["Form W-9"]
        with override_settings(MAX_UPLOAD_MB=0):
            with self.assertRaises(services.ServiceError):
                services.submit_file(w9, up(make_pdf(W9)))
        with override_settings(MAX_ATTEMPTS_PER_ITEM=2):
            for _ in range(2):
                services.submit_file(w9, up(b"junk"))
            with self.assertRaises(services.ServiceError):
                services.submit_file(w9, up(b"junk"))

    def test_cannot_upload_to_closed_or_verified(self):
        req = self.make_request()
        w9 = self.items(req)["Form W-9"]
        services.submit_file(w9, up(make_pdf(W9)))
        with self.assertRaises(services.ServiceError):
            services.submit_file(w9, up(make_pdf(W9)))
        services.cancel_request(req, self.user)
        with self.assertRaises(services.ServiceError):
            services.submit_file(self.items(req)["Contractor license"], up(png()))

    def test_text_item_flow(self):
        req = self.make_request(pack=Pack.objects.get(slug="tenant-application"))
        phone = self.items(req)["Best phone number"]
        services.submit_text(phone, "555-123-4567")
        phone.refresh_from_db()
        self.assertEqual((phone.status, phone.text_value), ("verified", "555-123-4567"))

    def test_reject_sends_back_with_note_and_notifies(self):
        req = self.make_request()
        lic = self.items(req)["Contractor license"]
        services.submit_file(lic, up(png()))
        mail.outbox.clear()
        services.review_item(RequestItem.objects.get(pk=lic.pk), False, self.user, "Photo is blurry")
        lic.refresh_from_db()
        self.assertEqual((lic.status, lic.message), ("needs_fix", "Photo is blurry"))
        self.assertIn("Photo is blurry", mail.outbox[0].body)

    def test_audit_is_append_only(self):
        ev = AuditEvent.objects.create(org=self.org, action="x")
        ev.action = "y"
        with self.assertRaises(PermissionError):
            ev.save()

    def test_reminders_command_respects_cadence_and_cap(self):
        req = self.make_request()
        Request.objects.filter(pk=req.pk).update(created_at=timezone.now() - timedelta(days=3))
        mail.outbox.clear()
        call_command("send_reminders", stdout=io.StringIO())
        self.assertEqual(len(mail.outbox), 1)
        call_command("send_reminders", stdout=io.StringIO())
        self.assertEqual(len(mail.outbox), 1)  # too soon for another
        Request.objects.filter(pk=req.pk).update(reminder_count=99, last_reminded_at=timezone.now() - timedelta(days=9))
        call_command("send_reminders", stdout=io.StringIO())
        to_recipient = [m for m in mail.outbox if m.to == ["sub@example.com"]]
        self.assertEqual(len(to_recipient), 1)  # capped: the recipient is not chased again
        nudges = [m for m in mail.outbox if m.to == ["owner@acme.test"]]
        self.assertEqual(len(nudges), 1)  # but the requester is told it's stuck, exactly once
        self.assertIn("Needs a nudge", nudges[0].subject)
        call_command("send_reminders", stdout=io.StringIO())
        self.assertEqual(len([m for m in mail.outbox if m.to == ["owner@acme.test"]]), 1)

    def test_failed_webhook_is_retried_with_backoff(self):
        self.org.webhook_url, self.org.webhook_secret = "https://hooks.example.com/in", "k"
        self.org.save()
        req = self.make_request()
        with mock.patch.object(services, "_post", side_effect=OSError("down")):
            for item in req.items.all():
                item.status = ItemStatus.VERIFIED
                item.save()
            req.refresh_status()
            services.deliver_webhook(req)
        req.refresh_from_db()
        self.assertEqual((req.delivery_status, req.delivery_attempts), ("failed", 1))
        self.assertEqual(services.retry_due_deliveries(), 0)  # backoff not elapsed
        Request.objects.filter(pk=req.pk).update(last_delivery_attempt_at=timezone.now() - timedelta(hours=1))
        with mock.patch.object(services, "_post", return_value=200):
            self.assertEqual(services.retry_due_deliveries(), 1)

    @override_settings(WEBHOOK_ALLOW_PRIVATE=False)
    def test_webhook_ssrf_guard(self):
        for bad in ("http://example.com/x", "https://127.0.0.1/x", "https://169.254.169.254/latest", "ftp://x.com", "https://localhost/x"):
            self.assertFalse(services.safe_webhook_url(bad), bad)

    def test_purge_removes_old_finished_requests_and_files(self):
        req = self.make_request()
        services.submit_file(self.items(req)["Form W-9"], up(make_pdf(W9)))
        sub = Submission.objects.get()
        path = sub.file.path
        Request.objects.filter(pk=req.pk).update(status="complete", created_at=timezone.now() - timedelta(days=999))
        call_command("purge_expired", stdout=io.StringIO())
        import os
        self.assertFalse(Request.objects.exists())
        self.assertFalse(os.path.exists(path))
        self.assertTrue(AuditEvent.objects.filter(action="request.purged").exists())


class SecurityAndStaffTests(Base):
    def setUp(self):
        super().setUp()
        self.other_org = Organization.objects.create(name="Other Co")
        self.other = User.objects.create_user("o@other.test", "o@other.test", "pw-long-enough-1")
        Membership.objects.create(user=self.other, org=self.other_org)

    def test_staff_pages_require_login(self):
        for url in ("/", "/requests/new/", "/review/", "/settings/"):
            r = Client().get(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertIn("/login/", r["Location"])

    def test_org_isolation(self):
        req = self.make_request()
        services.submit_file(self.items(req)["Form W-9"], up(make_pdf(W9)))
        sub = Submission.objects.get()
        c = Client()
        c.force_login(self.other)
        self.assertEqual(c.get(f"/requests/{req.pk}/").status_code, 404)
        self.assertEqual(c.get(f"/requests/{req.pk}/files/{sub.pk}/").status_code, 404)
        self.assertEqual(c.get(f"/requests/{req.pk}/zip/").status_code, 404)
        self.assertEqual(c.post(f"/requests/{req.pk}/action/", {"action": "cancel"}).status_code, 404)
        self.assertNotContains(c.get("/"), "Onboarding")
        c.force_login(self.user)
        r = c.get(f"/requests/{req.pk}/files/{sub.pk}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")
        self.assertIn("no-store", r["Cache-Control"])

    def test_user_without_org_is_blocked(self):
        loner = User.objects.create_user("l@x.test", "l@x.test", "pw-long-enough-1")
        c = Client()
        c.force_login(loner)
        self.assertEqual(c.get("/").status_code, 403)

    def test_signup_creates_org_and_logs_in(self):
        c = Client()
        r = c.post("/signup/", {"org_name": "New Biz", "email": "NEW@biz.test", "password": "a-solid-pass-99"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Membership.objects.filter(user__username="new@biz.test", org__name="New Biz").exists())
        self.assertEqual(c.get("/").status_code, 200)
        self.assertContains(Client().post("/signup/", {"org_name": "X", "email": "new@biz.test", "password": "a-solid-pass-99"}), "already exists")
        self.assertContains(Client().post("/signup/", {"org_name": "X", "email": "z@z.test", "password": "123"}), "too short")

    @override_settings(ALLOW_SIGNUP=False)
    def test_signup_can_be_disabled(self):
        self.assertEqual(Client().get("/signup/").status_code, 404)

    def test_new_request_form_end_to_end(self):
        c = Client()
        c.force_login(self.user)
        r = c.post("/requests/new/", {"pack": "", "custom_items": "Lease\nPhone | text", "title": "Lease docs",
                                      "recipient_name": "Pat", "recipient_email": "pat@x.test", "recipient_phone": ""})
        self.assertEqual(r.status_code, 302)
        req = Request.objects.get(title="Lease docs")
        self.assertEqual([(i.label, i.kind) for i in req.items.all()], [("Lease", "document"), ("Phone", "text")])
        bad = c.post("/requests/new/", {"title": "t", "recipient_name": "n", "custom_items": "x"})
        self.assertContains(bad, "Add an email address or a mobile number")
        bad = c.post("/requests/new/", {"title": "t", "recipient_name": "n", "recipient_email": "a@b.co"})
        self.assertContains(bad, "Pick a ready-made list")
        bad = c.post("/requests/new/", {"title": "t", "recipient_name": "n", "recipient_email": "a@b.co", "custom_items": "x | video"})
        self.assertContains(bad, "document")

    def test_csrf_enforced_on_staff_posts(self):
        req = self.make_request()
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.user)
        self.assertEqual(c.post(f"/requests/{req.pk}/action/", {"action": "cancel"}).status_code, 403)

    def test_recipient_pages_not_cacheable_or_indexable(self):
        req = self.make_request()
        r = Client().get(f"/r/{req.token}/")
        self.assertIn("no-store", r["Cache-Control"])
        self.assertEqual(r["Referrer-Policy"], "no-referrer")
        self.assertIn("noindex", r["X-Robots-Tag"])

    def test_settings_api_keys_and_webhook(self):
        c = Client()
        c.force_login(self.user)
        c.post("/settings/", {"action": "new_key", "name": "CRM"})
        self.assertContains(c.get("/settings/"), "hf_")
        self.assertNotContains(c.get("/settings/"), "It won't be shown again")
        with override_settings(WEBHOOK_ALLOW_PRIVATE=False):
            bad = c.post("/settings/", {"action": "org", "webhook_url": "http://127.0.0.1/x", "reminder_every_days": 2, "max_reminders": 3, "retention_days": 90})
        self.assertEqual(bad.status_code, 200)
        with override_settings(WEBHOOK_ALLOW_PRIVATE=True):
            ok = c.post("/settings/", {"action": "org", "webhook_url": "https://hooks.example.com/x", "reminder_every_days": 2, "max_reminders": 3, "retention_days": 90})
        self.assertEqual(ok.status_code, 302)
        self.org.refresh_from_db()
        self.assertTrue(self.org.webhook_secret)


class APITests(Base):
    def setUp(self):
        super().setUp()
        self.key, self.raw = APIKey.issue(self.org, "test")
        self.h = {"HTTP_AUTHORIZATION": f"Bearer {self.raw}"}

    def post(self, body, **kw):
        return self.client.post("/api/v1/requests/", data=json.dumps(body), content_type="application/json", **(kw or self.h))

    def test_auth_required_and_revocation(self):
        self.assertEqual(self.client.post("/api/v1/requests/", "{}", content_type="application/json").status_code, 401)
        self.assertEqual(self.post({}, HTTP_AUTHORIZATION="Bearer hf_wrongwrongwrongwrongwrong").status_code, 401)
        self.key.revoked_at = timezone.now()
        self.key.save()
        self.assertEqual(self.post({"title": "x"}).status_code, 401)

    def test_create_with_pack_then_fetch(self):
        r = self.post({"title": "API onboarding", "recipient": {"name": "Ana", "email": "ana@x.test"},
                       "pack": "subcontractor-onboarding", "external_ref": "crm-42", "due_date": "2099-01-01"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()
        self.assertIn("/r/", data["link"])
        got = self.client.get(f"/api/v1/requests/{data['id']}/", **self.h).json()
        self.assertEqual((got["external_ref"], got["progress"]), ("crm-42", {"verified": 0, "required": 3}))

    @override_settings(DEFAULT_COUNTRY="US")
    def test_create_with_custom_items_and_validation_errors(self):
        ok = self.post({"title": "T", "recipient": {"name": "A", "phone": "555 123 4567"}, "items": [{"label": "Lease"}]})
        self.assertEqual(ok.status_code, 201)
        for body in ({}, {"title": "T", "recipient": {"name": "A"}, "pack": "nope"},
                     {"title": "T", "recipient": {"name": "A", "email": "a@b.co"}},
                     {"title": "T", "recipient": {"name": "A"}, "pack": "tax-documents"},
                     {"title": "T", "recipient": {"name": "A", "phone": "xyz"}, "pack": "tax-documents"},
                     {"title": "T", "recipient": {"name": "A", "email": "a@b.co"}, "pack": "tax-documents", "due_date": "soon"},
                     {"title": "T", "recipient": {"name": "A", "email": "a@b.co"}, "items": [{"label": ""}]}):
            self.assertEqual(self.post(body).status_code, 400, body)
        self.assertEqual(self.client.post("/api/v1/requests/", "not json", content_type="application/json", **self.h).status_code, 400)

    def test_api_is_org_scoped(self):
        other = Organization.objects.create(name="Other")
        _, raw2 = APIKey.issue(other, "k2")
        req = self.make_request()
        r = self.client.get(f"/api/v1/requests/{req.pk}/", HTTP_AUTHORIZATION=f"Bearer {raw2}")
        self.assertEqual(r.status_code, 404)

    def test_notify_false_sends_nothing(self):
        mail.outbox.clear()
        self.post({"title": "T", "recipient": {"name": "A", "email": "a@b.co"}, "pack": "tax-documents", "notify": False})
        self.assertEqual(len(mail.outbox), 0)


# =====================================================================================================
# Handoff v2: plain-English builder, India formats, new item types, AI paths, flow pages, hardening
# =====================================================================================================
import re
import zipfile

from PIL import ImageDraw

from .models import Pack, PackItem
from .validation import verhoeff_ok

EXAMPLE = "Need his Pan card, adhar and ask him how did he knew about this role."


def signature_png(ink=True):
    im = Image.new("RGB", (600, 200), "white")
    if ink:
        d = ImageDraw.Draw(im)
        d.line([(40, 140), (160, 40), (260, 150), (380, 60), (520, 130)], fill="black", width=6)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def valid_aadhaar(base="23456789012"):
    return next(base + str(d) for d in range(10) if verhoeff_ok(base + str(d)))


class ChecklistParserTests(TestCase):
    def got(self, text):
        return [(i["kind"], i["label"]) for i in checklist.heuristic_checklist(text)["items"]]

    def test_the_headline_example(self):
        """The sentence from the brief: one upload for PAN, one for Aadhaar, one text box with the question."""
        self.assertEqual(self.got(EXAMPLE), [("document", "PAN card"), ("document", "Aadhaar card"),
                                             ("text", "How did you hear about this role?")])

    def test_identity_documents_always_go_to_a_person(self):
        items = checklist.heuristic_checklist(EXAMPLE)["items"]
        self.assertTrue(items[0]["rules"]["always_review"] and items[1]["rules"]["always_review"])
        self.assertEqual(items[0]["rules"]["doc_type"], "PAN card")

    def test_typed_identifiers_info_fields_and_options(self):
        items = {i["label"]: i for i in checklist.heuristic_checklist(
            "I need her aadhaar number, date of birth, notice period and a recent photo")["items"]}
        self.assertEqual(items["Aadhaar number"]["rules"]["format"], "aadhaar")
        self.assertEqual(items["Date of birth"]["kind"], "date")
        self.assertIn("30 days", items["Notice period"]["rules"]["options"])
        self.assertEqual(items["Photo"]["kind"], "document")

    def test_question_rewriting_and_yes_no(self):
        self.assertEqual(self.got("ask why he left his last job"), [("text", "Why did you leave your last job?")])
        self.assertEqual(self.got("ask where she heard about us"), [("text", "Where did you hear about us?")])
        self.assertEqual(self.got("ask him if he has a driving licence"), [("yesno", "Do you have a driving licence?")])

    def test_optional_dedupe_noise_and_empty(self):
        items = checklist.heuristic_checklist("bank statement (optional)")["items"]
        self.assertFalse(items[0]["required"])
        self.assertEqual(len(self.got("pan card, pan card and PAN")), 1)
        self.assertEqual(self.got("hi"), [])
        self.assertEqual(self.got("   "), [])

    def test_us_documents_still_work(self):
        labels = [l for _, l in self.got("w-9 and certificate of insurance")]
        self.assertEqual(labels, ["Form W-9", "Certificate of insurance"])

    def test_clean_items_is_the_single_gate(self):
        with self.assertRaises(ValueError):
            checklist.clean_items([{"label": "Pick", "kind": "choice", "rules": {"options": ["only one"]}}])
        with self.assertRaises(ValueError):
            checklist.clean_items([{"label": "x", "kind": "nonsense"}])
        with self.assertRaises(ValueError):
            checklist.clean_items([])
        repaired = checklist.clean_items([{"label": "Pick", "kind": "choice", "rules": {"options": ["one"]}}], strict=False)
        self.assertEqual(repaired[0]["kind"], "text")  # an unusable choice degrades to a text box instead of failing
        # rules are allow-listed: arbitrary keys (including regex patterns) are dropped unless trusted
        item = checklist.clean_item({"label": "x", "rules": {"pattern": "(a+)+$", "evil": 1, "always_review": 1}})
        self.assertEqual(item["rules"], {"always_review": True})
        # when nothing is marked required, everything becomes required rather than creating a request that can never complete
        out = checklist.clean_items([{"label": "a", "required": False}, {"label": "b", "required": False}])
        self.assertTrue(all(i["required"] for i in out))


class IndiaFormatTests(TestCase):
    def ans(self, fmt, value, kind="text"):
        return validation.validate_answer(RequestItem(label="x", kind=kind, rules={"format": fmt}), value)

    def test_pan(self):
        r = self.ans("pan", " abcde1234f ")
        self.assertEqual((r.status, r.value), ("verified", "ABCDE1234F"))
        for bad in ("ABCDE12345", "ABCD1234E", "12345ABCDE"):
            self.assertEqual(self.ans("pan", bad).status, "needs_fix", bad)

    def test_aadhaar_uses_the_verhoeff_checksum(self):
        good = valid_aadhaar()
        r = self.ans("aadhaar", good)
        self.assertEqual((r.status, r.value), ("verified", f"{good[:4]} {good[4:8]} {good[8:]}"))
        self.assertEqual(self.ans("aadhaar", " ".join([good[:4], good[4:8], good[8:]])).status, "verified")
        typo = good[:-1] + str((int(good[-1]) + 1) % 10)
        self.assertEqual(self.ans("aadhaar", typo).status, "needs_fix")  # a single mistyped digit is caught
        self.assertEqual(self.ans("aadhaar", "123456789012").status, "needs_fix")  # cannot start with 1
        self.assertEqual(self.ans("aadhaar", "1234").status, "needs_fix")

    def test_ifsc_gstin_pincode_number_email_phone(self):
        self.assertEqual(self.ans("ifsc", "hdfc0001234").value, "HDFC0001234")
        self.assertEqual(self.ans("ifsc", "HDFC1001234").status, "needs_fix")
        self.assertEqual(self.ans("gstin", "22AAAAA0000A1Z5").status, "verified")
        self.assertEqual(self.ans("gstin", "22AAAAA0000A1X5").status, "needs_fix")
        self.assertEqual(self.ans("pincode", "560001").status, "verified")
        self.assertEqual(self.ans("pincode", "056001").status, "needs_fix")
        self.assertEqual(self.ans("number", "12,50,000").value, "1250000")
        self.assertEqual(self.ans("email", " A@B.CO ").value, "a@b.co")
        self.assertEqual(self.ans("phone", "98765 43210").value, "+919876543210")

    def test_india_phone_numbers(self):
        for raw in ("98765 43210", "09876543210", "+91 98765 43210", "919876543210", "(98765) 43210"):
            self.assertEqual(normalize_phone(raw), "+919876543210", raw)
        for bad in ("12345 67890", "5551234567", "98765", "abc"):
            self.assertIsNone(normalize_phone(bad), bad)
        self.assertEqual(normalize_phone("+1 555 123 4567"), "+15551234567")  # explicit country codes always win


class AnswerTypeTests(TestCase):
    def test_choice_yesno_date_and_limits(self):
        choice = RequestItem(label="c", kind="choice", rules={"options": ["LinkedIn", "Naukri"]})
        self.assertEqual(validation.validate_answer(choice, "naukri").value, "Naukri")
        self.assertEqual(validation.validate_answer(choice, "Facebook").status, "needs_fix")
        yn = RequestItem(label="y", kind="yesno")
        self.assertEqual(validation.validate_answer(yn, "yes").value, "Yes")
        self.assertEqual(validation.validate_answer(yn, "maybe").status, "needs_fix")
        d = RequestItem(label="d", kind="date", rules={"not_future": True})
        self.assertEqual(validation.validate_answer(d, "1990-05-17").status, "verified")
        self.assertEqual(validation.validate_answer(d, "2999-01-01").status, "needs_fix")
        self.assertEqual(validation.validate_answer(d, "17/05/1990").status, "needs_fix")
        self.assertEqual(validation.validate_answer(d, "1850-01-01").status, "needs_fix")
        long_item = RequestItem(label="l", kind="longtext")
        self.assertEqual(validation.validate_answer(long_item, "x" * 2000).status, "verified")
        self.assertEqual(validation.validate_answer(long_item, "x" * 2001).status, "needs_fix")
        self.assertEqual(validation.validate_answer(RequestItem(label="t", kind="text"), "x" * 501).status, "needs_fix")

    def test_bad_regex_pattern_cannot_lock_someone_out(self):
        item = RequestItem(label="t", kind="text", rules={"pattern": "([unclosed"})
        self.assertEqual(validation.validate_answer(item, "anything").status, "verified")


class SignatureAndPhotoTests(TestCase):
    def test_signature_must_actually_be_drawn(self):
        item = RequestItem(label="Signature", kind="signature")
        self.assertEqual(validation.validate_document(item, signature_png(ink=False)).status, "needs_fix")
        self.assertEqual(validation.validate_document(item, signature_png(ink=True)).status, "verified")
        self.assertEqual(validation.validate_document(item, b"not a png").status, "needs_fix")

    def test_heic_photos_are_converted_for_everyone(self):
        try:
            import pillow_heif
            from PIL import Image as PILImage
            pillow_heif.register_heif_opener()
            buf = io.BytesIO()
            PILImage.new("RGB", (800, 800), "white").save(buf, "HEIF")
            heic = buf.getvalue()
        except Exception as exc:  # encoder not available in this build
            self.skipTest(f"HEIC encoder unavailable: {exc}")
        self.assertEqual(validation.sniff(heic), "heic")
        out = validation.normalize_upload(heic)
        self.assertEqual(validation.sniff(out), "jpg")
        # a HEIC we could not convert gets a clear message rather than a crash
        self.assertEqual(validation.validate_document(fake_item(), heic).status, "needs_fix")


class AITests(Base):
    """The AI is mocked: these tests pin down policy, not the model."""

    def item(self, **rules):
        req = self.make_request(pack=Pack.objects.get(slug="candidate-onboarding-india"))
        it = req.items.get(label="PAN card")
        it.rules = {"doc_type": "PAN card", **rules}
        it.save()
        return it

    GOOD = {"legible": True, "looks_like_requested_type": True, "detected_type": "PAN card", "confidence": 0.97,
            "name_on_document": "Ravi Kumar", "key_fields": [{"name": "PAN", "value": "ABCDE1234F"}]}

    def run_check(self, item, out, data=None):
        with mock.patch.object(ai, "ai_enabled", return_value=True), mock.patch.object(ai, "_call", return_value=out):
            return validation.validate_document(item, data or png())

    def test_confident_match_verifies_only_when_a_person_is_not_required(self):
        it = self.item(always_review=False)
        r = self.run_check(it, self.GOOD)
        self.assertEqual(r.status, "verified")
        self.assertEqual(r.ai["detected_type"], "PAN card")
        it2 = self.item(always_review=True)
        self.assertEqual(self.run_check(it2, self.GOOD).status, "needs_review")  # identity documents are never auto-approved

    def test_confident_mismatch_goes_back_to_sender_with_plain_message(self):
        it = self.item()
        r = self.run_check(it, {**self.GOOD, "looks_like_requested_type": False, "detected_type": "Aadhaar card", "confidence": 0.95})
        self.assertEqual(r.status, "needs_fix")
        self.assertIn("Aadhaar card", r.message)

    def test_unsure_or_unreadable(self):
        it = self.item(always_review=False)
        self.assertEqual(self.run_check(it, {**self.GOOD, "confidence": 0.5}).status, "needs_review")  # low confidence: ask a human
        blurry = self.run_check(it, {**self.GOOD, "legible": False, "confidence": 0.8, "message_to_sender": "Please retake it in better light."})
        self.assertEqual((blurry.status, blurry.message), ("needs_fix", "Please retake it in better light."))
        self.assertEqual(self.run_check(it, {**self.GOOD, "issues": ["Photo looks edited"]}).status, "needs_review")

    def test_expiry_is_enforced_from_what_the_ai_read(self):
        it = self.item(always_review=False, expiry=True)
        self.assertEqual(self.run_check(it, {**self.GOOD, "expiry_date": "2020-01-01"}).status, "needs_fix")
        future = (date.today() + timedelta(days=90)).isoformat()
        self.assertEqual(self.run_check(it, {**self.GOOD, "expiry_date": future}).status, "verified")
        self.assertEqual(self.run_check(it, {**self.GOOD, "expiry_date": ""}).status, "needs_review")  # no date found: a person decides

    def test_nonsense_model_output_can_never_verify(self):
        it = self.item(always_review=False)
        for junk in ({}, {"confidence": "high"}, {"legible": True, "looks_like_requested_type": True, "confidence": None}):
            self.assertNotEqual(self.run_check(it, junk).status, "verified", junk)

    def test_ai_failure_falls_back_to_built_in_checks(self):
        it = self.item()
        with mock.patch.object(ai, "ai_enabled", return_value=True), mock.patch.object(ai, "_call", side_effect=ai.AIError("down")):
            self.assertEqual(validation.validate_document(it, png()).status, "needs_review")

    def test_ai_is_skipped_when_off_or_disabled_by_the_business(self):
        it = self.item()
        with mock.patch.object(ai, "_call") as called:
            validation.validate_document(it, png())  # no API key
            self.org.ai_validation = False
            self.org.save()
            with mock.patch.object(ai, "ai_enabled", return_value=True):
                validation.validate_document(RequestItem.objects.get(pk=it.pk), png())
            called.assert_not_called()

    def test_ai_reading_is_stored_for_the_reviewer_and_privacy_fields_are_bounded(self):
        it = self.item()
        services.submit_file(it, up(png(), "pan.png"))
        with mock.patch.object(ai, "ai_enabled", return_value=True), mock.patch.object(ai, "_call", return_value=self.GOOD):
            it2 = self.item()
            services.submit_file(it2, up(png(), "pan2.png"))
        stored = Submission.objects.filter(item=it2).first().result
        self.assertEqual(stored["ai"]["name"], "Ravi Kumar")

    def test_builder_maps_ai_output_and_survives_failures(self):
        fake = {"title": "Hiring documents", "items": [
            {"label": "PAN card", "kind": "document", "doc_type": "PAN card", "needs_human_review": True},
            {"label": "How did you hear about this role?", "kind": "text"},
            {"label": "Broken", "kind": "choice", "options": ["only one"]}]}
        with mock.patch.object(ai, "ai_enabled", return_value=True), mock.patch.object(ai, "_call", return_value=fake):
            out = ai.build_checklist("anything")
        self.assertEqual((out["source"], out["title"]), ("ai", "Hiring documents"))
        self.assertTrue(out["items"][0]["rules"]["always_review"])
        self.assertEqual(out["items"][2]["kind"], "text")  # repaired, not rejected
        with mock.patch.object(ai, "ai_enabled", return_value=True), mock.patch.object(ai, "_call", side_effect=ai.AIError("x")):
            out = ai.build_checklist(EXAMPLE)
        self.assertEqual((out["source"], len(out["items"])), ("offline", 3))  # builder always works
        self.assertEqual(ai.build_checklist("")["items"], [])


class BuilderEndpointTests(Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.c = Client()
        self.c.force_login(self.user)

    def draft(self, body, **kw):
        return self.c.post("/requests/draft/", data=json.dumps(body), content_type="application/json", **kw)

    def test_the_headline_example_through_the_ui_endpoint(self):
        r = self.draft({"text": EXAMPLE})
        self.assertEqual(r.status_code, 200)
        j = r.json()
        self.assertEqual([(i["kind"], i["label"]) for i in j["items"]],
                         [("document", "PAN card"), ("document", "Aadhaar card"), ("text", "How did you hear about this role?")])

    def test_errors_templates_and_access(self):
        self.assertEqual(self.draft({"text": "  "}).status_code, 400)
        self.assertEqual(self.draft({"text": "thanks"}).status_code, 422)
        self.assertEqual(self.draft({"pack": "nope"}).status_code, 404)
        r = self.draft({"pack": "candidate-onboarding-india"}).json()
        self.assertEqual(len(r["items"]), 6)
        self.assertEqual(r["source"], "template")
        self.assertEqual(Client().post("/requests/draft/", "{}", content_type="application/json").status_code, 302)
        self.assertEqual(self.c.get("/requests/draft/").status_code, 405)
        self.assertEqual(self.c.post("/requests/draft/", "not json", content_type="application/json").status_code, 400)

    def test_templates_are_private_to_the_business(self):
        pack = services.save_template(self.org, "Mine", [{"label": "Lease"}])
        self.assertEqual(self.draft({"pack": pack.slug}).status_code, 200)
        other = Organization.objects.create(name="Other")
        stranger = User.objects.create_user("s@x.test", "s@x.test", "pw-long-enough-1")
        Membership.objects.create(user=stranger, org=other)
        c2 = Client()
        c2.force_login(stranger)
        r = c2.post("/requests/draft/", json.dumps({"pack": pack.slug}), content_type="application/json")
        self.assertEqual(r.status_code, 404)

    def test_draft_is_rate_limited(self):
        with override_settings(THROTTLE={**__import__("django.conf").conf.settings.THROTTLE, "draft": (2, 60)}):
            for _ in range(2):
                self.draft({"text": EXAMPLE})
            self.assertEqual(self.draft({"text": EXAMPLE}).status_code, 429)

    def test_send_from_builder_creates_the_exact_items_with_rules(self):
        items = [{"label": "PAN card", "kind": "document", "required": True, "rules": {"doc_type": "PAN card", "always_review": True}},
                 {"label": "Notice period", "kind": "choice", "rules": {"options": ["Immediately", "30 days"]}},
                 {"label": "Do you have a licence?", "kind": "yesno", "required": False},
                 {"label": "Aadhaar number", "kind": "text", "rules": {"format": "aadhaar", "evil": "x"}}]
        r = self.c.post("/requests/new/", {"items_json": json.dumps(items), "title": "Joining", "recipient_name": "Ravi",
                                           "recipient_phone": "98765 43210"})
        self.assertEqual(r.status_code, 302, r.content[:300])
        req = Request.objects.get(title="Joining")
        self.assertEqual(req.recipient_phone, "+919876543210")
        got = {i.label: i for i in req.items.all()}
        self.assertEqual(got["Notice period"].options, ["Immediately", "30 days"])
        self.assertFalse(got["Do you have a licence?"].required)
        self.assertNotIn("evil", got["Aadhaar number"].rules)
        self.assertTrue(got["PAN card"].rules["always_review"])

    def test_builder_errors_keep_the_checklist(self):
        items = [{"label": "PAN card", "kind": "document"}]
        r = self.c.post("/requests/new/", {"items_json": json.dumps(items), "recipient_name": "Ravi"})
        self.assertContains(r, "Add an email address or a mobile number")
        self.assertContains(r, "PAN card")  # still there for the next attempt
        self.assertContains(self.c.post("/requests/new/", {"items_json": "{oops", "recipient_name": "R", "recipient_email": "a@b.co"}), "went wrong")
        bad = self.c.post("/requests/new/", {"items_json": json.dumps([{"label": "P", "kind": "choice", "rules": {"options": ["one"]}}]),
                                             "recipient_name": "R", "recipient_email": "a@b.co"})
        self.assertContains(bad, "at least two options")
        self.assertEqual(Request.objects.count(), 0)

    def test_save_as_template_and_bulk_send(self):
        items = [{"label": "PAN card", "kind": "document"}]
        r = self.c.post("/requests/new/", {"items_json": json.dumps(items), "title": "Hires", "recipient_name": "Ravi",
                                           "recipient_email": "r@x.test", "save_template": "on",
                                           "more_recipients": "Meera, 98765 11111\nAsha, asha@x.test"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Request.objects.count(), 3)
        self.assertTrue(Pack.objects.filter(org=self.org, name="Hires").exists())
        self.assertEqual(len(mail.outbox), 2)  # Ravi and Asha by email; Meera by text
        bad = self.c.post("/requests/new/", {"items_json": json.dumps(items), "recipient_name": "A", "recipient_email": "a@b.co",
                                             "more_recipients": "just a name"})
        self.assertContains(bad, "Name, email or mobile")


class NewServiceTests(Base):
    def test_candidate_pack_end_to_end_with_typed_answers(self):
        req = self.make_request(pack=Pack.objects.get(slug="candidate-onboarding-india"))
        got = self.items(req)
        self.assertEqual(got["How did you hear about this role?"].kind, "choice")
        services.submit_answer(got["How did you hear about this role?"], "referral")
        self.assertEqual(RequestItem.objects.get(pk=got["How did you hear about this role?"].pk).text_value, "Referral")
        with self.assertRaises(services.ServiceError):  # a file cannot be sent for a question
            services.submit_file(got["Notice period"], up(png()))
        with self.assertRaises(services.ServiceError):  # and an answer cannot be sent for a document
            services.submit_answer(got["PAN card"], "ABCDE1234F")

    def test_parse_recipients(self):
        people, problems = services.parse_recipients("Ravi, 98765 43210\nAsha Rao, asha@x.test\n\nbad line\nSam, 123")
        self.assertEqual([p["name"] for p in people], ["Ravi", "Asha Rao"])
        self.assertEqual(people[0]["phone"], "+919876543210")
        self.assertEqual(len(problems), 2)

    def test_extend_reopens_an_expired_request_and_rearms_escalation(self):
        req = self.make_request()
        Request.objects.filter(pk=req.pk).update(status="expired", escalated_at=timezone.now())
        req.refresh_from_db()
        services.extend_request(req, self.user)
        req.refresh_from_db()
        self.assertEqual(req.status, "open")
        self.assertIsNone(req.escalated_at)
        self.assertGreater(req.expires_at, timezone.now() + timedelta(days=13))
        services.cancel_request(req, self.user)
        with self.assertRaises(services.ServiceError):
            services.extend_request(req, self.user)

    def test_overdue_request_escalates_once(self):
        req = self.make_request()
        Request.objects.filter(pk=req.pk).update(due_at=date.today() - timedelta(days=1))
        req = Request.objects.select_related("org", "created_by").get(pk=req.pk)
        mail.outbox.clear()
        self.assertTrue(services.escalate_if_stuck(req))
        self.assertFalse(services.escalate_if_stuck(req))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("past its due date", mail.outbox[0].body)

    def test_reminder_not_sent_when_waiting_on_staff(self):
        req = self.make_request(pack=Pack.objects.get(slug="tax-documents"))
        for item in req.items.all():
            services.submit_file(item, up(png(), "x.png"))
        req = Request.objects.get(pk=req.pk)
        self.assertTrue(req.recipient_done)
        with self.assertRaises(services.ServiceError):
            services.send_reminder(req, self.user)

    def test_stats_and_progress(self):
        req = self.make_request()
        stats = services.org_stats(self.org)
        self.assertEqual((stats["open"], stats["complete"], stats["completion_rate"], stats["avg_days"]), (1, 0, None, None))
        for item in req.items.all():
            item.status = "verified"
            item.save()
        req.refresh_status()
        Request.objects.filter(pk=req.pk).update(created_at=timezone.now() - timedelta(days=4))
        stats = services.org_stats(self.org)
        self.assertEqual((stats["complete"], stats["completion_rate"], stats["hours_saved"]), (1, 100, 1.0))
        self.assertEqual(stats["avg_days"], 4.0)
        req.refresh_from_db()
        self.assertEqual(req.percent, 100)

    def test_evidence_packet_has_answers_hashes_and_audit(self):
        req = self.make_request(pack=Pack.objects.get(slug="candidate-onboarding-india"))
        got = self.items(req)
        services.submit_answer(got["Notice period"], "30 days")
        services.submit_file(got["PAN card"], up(png(), "pan.png"))
        item = RequestItem.objects.get(pk=got["PAN card"].pk)
        services.review_item(item, True, self.user)
        z = zipfile.ZipFile(io.BytesIO(services.build_packet(Request.objects.get(pk=req.pk))))
        names = z.namelist()
        self.assertIn("manifest.json", names)
        self.assertIn("audit.csv", names)
        manifest = json.loads(z.read("manifest.json"))
        pan = next(i for i in manifest["items"] if i["label"] == "PAN card")
        self.assertTrue(pan["hash_matches_upload"])
        notice = next(i for i in manifest["items"] if i["label"] == "Notice period")
        self.assertEqual(notice["answer"], "30 days")

    def test_webhook_payload_includes_answers_and_kinds(self):
        req = self.make_request(pack=Pack.objects.get(slug="candidate-onboarding-india"))
        got = self.items(req)
        services.submit_answer(got["Notice period"], "30 days")
        payload = services.build_payload(Request.objects.get(pk=req.pk))
        notice = next(i for i in payload["items"] if i["label"] == "Notice period")
        self.assertEqual((notice["kind"], notice["value"]), ("choice", "30 days"))

    def test_whatsapp_link_targets_the_recipient(self):
        from . import notifications
        req = self.make_request(email="", phone="+919876543210")
        link = notifications.whatsapp_link(req)
        self.assertTrue(link.startswith("https://wa.me/919876543210?text="))
        self.assertIn(req.token, __import__("urllib.parse").parse.unquote(link))


class RecipientFlowPageTests(Base):
    def test_first_open_is_recorded_once_and_welcome_has_consent(self):
        req = self.make_request()
        c = Client()
        r = c.get(f"/r/{req.token}/")
        self.assertContains(r, "I agree to share")
        self.assertContains(r, "flow.js")
        req.refresh_from_db()
        opened = req.opened_at
        self.assertIsNotNone(opened)
        c.get(f"/r/{req.token}/")
        req.refresh_from_db()
        self.assertEqual(req.opened_at, opened)
        self.assertEqual(AuditEvent.objects.filter(request=req, action="recipient.opened").count(), 1)

    def test_flow_data_is_embedded_safely(self):
        req = self.make_request(message="</script><script>alert(1)</script>")
        html = Client().get(f"/r/{req.token}/").content.decode()
        self.assertNotIn("</script><script>alert(1)", html)  # json_script escapes it
        data = json.loads(re.search(r'<script id="flow-data" type="application/json">(.*?)</script>', html, re.S).group(1))
        self.assertEqual(len(data["items"]), 3)
        self.assertEqual(data["items"][0]["kind"], "document")

    def test_json_api_used_by_the_flow(self):
        req = self.make_request(pack=Pack.objects.get(slug="candidate-onboarding-india"))
        c = Client()
        hdr = {"HTTP_ACCEPT": "application/json", "HTTP_X_REQUESTED_WITH": "fetch"}
        self.assertEqual(c.post(f"/r/{req.token}/", {}, **hdr).status_code, 400)  # no consent yet
        self.assertEqual(c.post(f"/r/{req.token}/", {"consent": "1"}, **hdr).json(), {"ok": True})
        notice = self.items(req)["Notice period"]
        r = c.post(f"/r/{req.token}/i/{notice.pk}/", {"value": "45 days"}, **hdr)
        self.assertEqual(r.json()["status"], "needs_fix")
        self.assertIn("pick one", r.json()["message"].lower())
        r = c.post(f"/r/{req.token}/i/{notice.pk}/", {"value": "30 days"}, **hdr).json()
        self.assertEqual((r["status"], r["request"]["status"]), ("verified", "open"))
        row = next(i for i in r["items"] if i["id"] == notice.pk)
        self.assertEqual(row["value"], "30 days")
        self.assertEqual(c.post(f"/r/{req.token}/i/{notice.pk}/", {"value": "60 days"}, **hdr).status_code, 400)  # already done
        pan = self.items(req)["PAN card"]
        self.assertEqual(c.post(f"/r/{req.token}/i/{pan.pk}/", {}, **hdr).status_code, 400)  # no file chosen

    def test_no_javascript_fallback_still_works(self):
        req = self.make_request(pack=Pack.objects.get(slug="candidate-onboarding-india"))
        c = Client()
        c.post(f"/r/{req.token}/", {"consent": "1"})
        notice = self.items(req)["Notice period"]
        self.assertContains(c.get(f"/r/{req.token}/i/{notice.pk}/"), 'type="radio"')
        c.post(f"/r/{req.token}/i/{notice.pk}/", {"value": "30 days"})
        self.assertEqual(RequestItem.objects.get(pk=notice.pk).status, "verified")
        self.assertContains(c.get(f"/r/{req.token}/"), "Done")

    def test_all_set_page_and_brand_colour(self):
        self.org.brand_color = "#123456"
        self.org.save()
        req = self.make_request(pack=Pack.objects.get(slug="tax-documents"))
        for item in req.items.all():
            item.status = "verified"
            item.save()
        req.refresh_status()
        html = Client().get(f"/r/{req.token}/").content.decode()
        self.assertIn("You're all set", html)
        self.assertIn("--accent:#123456", html)

    def test_unsafe_brand_colour_never_reaches_the_stylesheet(self):
        Organization.objects.filter(pk=self.org.pk).update(brand_color="red;}body{display:none")
        req = self.make_request()
        html = Client().get(f"/r/{req.token}/").content.decode()
        self.assertNotIn("display:none", html)
        self.assertIn("--accent:#0B6B5F", html)


class StaffPageTests(Base):
    def setUp(self):
        super().setUp()
        self.c = Client()
        self.c.force_login(self.user)

    def test_every_staff_page_renders_and_has_no_inline_script(self):
        req = self.make_request(pack=Pack.objects.get(slug="candidate-onboarding-india"))
        pan = self.items(req)["PAN card"]
        services.submit_file(pan, up(png(), "pan.png"))
        services.submit_file(self.items(req)["Cancelled cheque or passbook page"], up(make_pdf("Cancelled cheque account number IFSC branch"), "c.pdf"))
        for url in ("/", "/requests/new/", f"/requests/{req.pk}/", "/review/", "/settings/", "/?status=review", "/?q=Sam", "/?status=open&page=1"):
            r = self.c.get(url)
            self.assertEqual(r.status_code, 200, url)
            html = r.content.decode()
            bad = re.findall(r'<script(?![^>]*(?:src=|type="application/json"))[^>]*>', html)
            self.assertEqual(bad, [], f"inline script on {url}")
            self.assertIn("script-src 'self'", r["Content-Security-Policy"])
        detail = self.c.get(f"/requests/{req.pk}/").content.decode()
        self.assertIn("Copy link", detail)
        self.assertIn("wa.me", detail)
        self.assertIn("?view=1", detail)  # file preview

    def test_dashboard_empty_state_search_and_filters(self):
        self.assertContains(self.c.get("/"), "Ask for your first documents")
        self.make_request()
        self.assertContains(self.c.get("/"), "Waiting on people")
        self.assertContains(self.c.get("/?q=Sam"), "Sam Sub")
        self.assertContains(self.c.get("/?q=zzzz"), "Nothing matches")
        self.assertContains(self.c.get("/?status=complete"), "Nothing matches")

    def test_review_queue_and_next_redirect(self):
        req = self.make_request()
        lic = self.items(req)["Contractor license"]
        services.submit_file(lic, up(png(), "l.png"))
        self.assertContains(self.c.get("/review/"), "Contractor license")
        r = self.c.post(f"/requests/{req.pk}/items/{lic.pk}/review/", {"decision": "approve", "next": "/review/"})
        self.assertEqual(r["Location"], "/review/")
        r = self.c.post(f"/requests/{req.pk}/items/{lic.pk}/review/", {"decision": "approve", "next": "https://evil.test/"})
        self.assertTrue(r["Location"].startswith("/requests/"))  # no open redirect

    def test_actions_extend_template_and_ai_toggle(self):
        req = self.make_request()
        self.c.post(f"/requests/{req.pk}/action/", {"action": "template"})
        self.assertTrue(Pack.objects.filter(org=self.org, name="Onboarding").exists())
        Request.objects.filter(pk=req.pk).update(status="expired")
        self.c.post(f"/requests/{req.pk}/action/", {"action": "extend"})
        req.refresh_from_db()
        self.assertEqual(req.status, "open")
        pack = Pack.objects.get(org=self.org)
        self.c.post("/settings/", {"action": "delete_template", "pack_id": pack.pk})
        self.assertFalse(Pack.objects.filter(org=self.org).exists())

    def test_brand_colour_validation(self):
        base = {"action": "org", "webhook_url": "", "reminder_every_days": 2, "max_reminders": 3, "retention_days": 90}
        self.assertEqual(self.c.post("/settings/", {**base, "brand_color": "#FFFF00"}).status_code, 200)  # too light for white text
        self.assertEqual(self.c.post("/settings/", {**base, "brand_color": "javascript:x"}).status_code, 200)
        self.assertEqual(self.c.post("/settings/", {**base, "brand_color": "#123abc"}).status_code, 302)
        self.org.refresh_from_db()
        self.assertEqual(self.org.brand_color, "#123ABC")
        self.assertContains(self.c.get("/"), "--accent:#123ABC")

    def test_other_orgs_templates_and_keys_are_untouchable(self):
        other = Organization.objects.create(name="Other")
        theirs = services.save_template(other, "Secret", [{"label": "x"}])
        self.assertEqual(self.c.post("/settings/", {"action": "delete_template", "pack_id": theirs.pk}).status_code, 404)
        self.assertTrue(Pack.objects.filter(pk=theirs.pk).exists())
        self.assertNotContains(self.c.get("/requests/new/"), "Secret")


class HardeningTests(Base):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_login_is_rate_limited(self):
        c = Client()
        with override_settings(THROTTLE={**__import__("django.conf").conf.settings.THROTTLE, "login": (3, 60)}):
            for _ in range(3):
                self.assertEqual(c.post("/login/", {"username": "owner@acme.test", "password": "wrong"}).status_code, 200)
            self.assertEqual(c.post("/login/", {"username": "owner@acme.test", "password": "wrong"}).status_code, 429)

    def test_recipient_pages_are_rate_limited_per_ip(self):
        c = Client()
        with override_settings(THROTTLE={**__import__("django.conf").conf.settings.THROTTLE, "recipient": (3, 60)}):
            codes = [c.get("/r/some-guess/").status_code for _ in range(5)]
        self.assertEqual(codes, [404, 404, 404, 429, 429])

    def test_api_key_rate_limit(self):
        _, raw = APIKey.issue(self.org, "k")
        h = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
        with override_settings(THROTTLE={**__import__("django.conf").conf.settings.THROTTLE, "api": (2, 60)}):
            codes = [self.client.get("/api/v1/requests/", **h).status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])

    def test_security_headers(self):
        r = Client().get("/login/")
        csp = r["Content-Security-Policy"]
        for part in ("default-src 'self'", "script-src 'self'", "frame-ancestors 'none'", "object-src 'self'"):
            self.assertIn(part, csp)
        self.assertIn("camera=(self)", r["Permissions-Policy"])
        self.assertEqual(r["X-Frame-Options"], "DENY")

    def test_uploaded_file_responses_keep_their_own_strict_csp(self):
        req = self.make_request()
        services.submit_file(self.items(req)["Contractor license"], up(png(), "l.png"))
        sub = Submission.objects.get()
        c = Client()
        c.force_login(self.user)
        r = c.get(f"/requests/{req.pk}/files/{sub.pk}/?view=1")
        self.assertIn("sandbox", r["Content-Security-Policy"])
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")

    def test_healthz(self):
        r = Client().get("/healthz/")
        self.assertEqual((r.status_code, r.json()), (200, {"ok": True}))

    def test_secret_key_is_required_in_production(self):
        import subprocess, sys
        env = {k: v for k, v in __import__("os").environ.items() if k not in ("SECRET_KEY", "DEBUG")}
        out = subprocess.run([sys.executable, "-c", "import os;os.environ['DJANGO_SETTINGS_MODULE']='config.settings';import config.settings"],
                             env=env, capture_output=True, text=True, cwd=str(__import__("django.conf").conf.settings.BASE_DIR))
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("SECRET_KEY", out.stderr)

    def test_audit_log_still_cannot_be_edited_through_admin_or_orm(self):
        ev = AuditEvent.objects.create(org=self.org, action="x")
        ev.action = "y"
        with self.assertRaises(PermissionError):
            ev.save()


class APIv2Tests(Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.key, self.raw = APIKey.issue(self.org, "test")
        self.h = {"HTTP_AUTHORIZATION": f"Bearer {self.raw}"}

    def post(self, path, body):
        return self.client.post(path, data=json.dumps(body), content_type="application/json", **self.h)

    def test_create_a_request_from_plain_english(self):
        r = self.post("/api/v1/requests/", {"recipient": {"name": "Ravi", "phone": "98765 43210"}, "text": EXAMPLE, "external_ref": "ats-9"})
        self.assertEqual(r.status_code, 201, r.content)
        j = r.json()
        self.assertEqual([(i["kind"], i["label"]) for i in j["items"]],
                         [("document", "PAN card"), ("document", "Aadhaar card"), ("text", "How did you hear about this role?")])
        self.assertEqual(j["recipient"]["phone"], "+919876543210")
        self.assertIn("/r/", j["link"])

    def test_draft_endpoint_creates_nothing(self):
        r = self.post("/api/v1/drafts/", {"text": EXAMPLE})
        self.assertEqual(len(r.json()["items"]), 3)
        self.assertEqual(Request.objects.count(), 0)
        self.assertEqual(self.post("/api/v1/drafts/", {"text": "thanks"}).status_code, 422)
        self.assertEqual(self.post("/api/v1/drafts/", {}).status_code, 400)

    def test_list_filter_and_pagination(self):
        for n in range(3):
            self.make_request(external_ref=f"ref-{n}")
        r = self.client.get("/api/v1/requests/?limit=2", **self.h).json()
        self.assertEqual((r["total"], len(r["results"])), (3, 2))
        r = self.client.get("/api/v1/requests/?external_ref=ref-1", **self.h).json()
        self.assertEqual(r["total"], 1)
        self.assertEqual(self.client.get("/api/v1/requests/?limit=abc", **self.h).status_code, 400)
        self.assertEqual(self.client.get("/api/v1/requests/?status=complete", **self.h).json()["total"], 0)

    def test_new_item_kinds_over_the_api(self):
        items = [{"label": "Notice", "kind": "choice", "rules": {"options": ["Now", "30 days"]}}, {"label": "Sign", "kind": "signature"}]
        r = self.post("/api/v1/requests/", {"title": "T", "recipient": {"name": "A", "email": "a@b.co"}, "items": items})
        self.assertEqual(r.status_code, 201)
        self.assertEqual([i["kind"] for i in r.json()["items"]], ["choice", "signature"])
        bad = self.post("/api/v1/requests/", {"title": "T", "recipient": {"name": "A", "email": "a@b.co"}, "items": [{"label": "X", "kind": "choice"}]})
        self.assertEqual(bad.status_code, 400)

    def test_body_size_limit(self):
        r = self.client.post("/api/v1/requests/", data="x" * 200_000, content_type="application/json", **self.h)
        self.assertEqual(r.status_code, 413)
