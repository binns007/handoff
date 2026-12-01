import io
import json
import shutil
import tempfile
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from PIL import Image

from . import services, validation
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
        self.assertEqual(len(mail.outbox), 1)  # capped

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
