# Handoff

Get documents and information from anyone outside your business: complete, correct and verified, without chasing.
You describe what you need in plain English, the recipient gets a private link (no account), each upload is checked
instantly, reminders go out automatically, and finished packets are delivered to your tools.

> "Need his PAN card, Aadhaar and ask him how he heard about this role."
> becomes a link with one upload for the PAN card, one for the Aadhaar card, and a text box with the question.

## What's new in this version

| Area | What changed |
|---|---|
| Request builder | Three-step flow: **describe** (plain English, templates or examples) → **check the list** (rename, reorder, change type, mark required, add hints) → **send**. Works with an AI key and without one (built-in parser). |
| Recipient experience | One item per screen on a phone: camera-first upload with live progress, instant plain-language feedback, auto-advance, resume where you left off, animated finish. Falls back to simple server-rendered pages without JavaScript. |
| Item types | Document, short answer, long answer, pick one, date, yes/no, **drawn signature**. |
| India support | PAN, Aadhaar (Verhoeff checksum), IFSC, GSTIN, PIN code, +91 mobile numbers; packs for candidate onboarding, KYC and GST vendor onboarding; HEIC photos from iPhones are converted automatically; WhatsApp share button. |
| AI document check | Optional. Reads photos and PDFs, says what the document is, whether it is legible and unexpired. Confident mismatches go back to the sender; anything uncertain goes to a person. |
| Staff side | Metrics dashboard (open, to review, finish rate, average time, hours saved), search and filters, review queue with file previews, saved templates, bulk send to many people, "give 14 more days", brand colour on everything recipients see. |
| Chasing | Reminders on your cadence, plus a one-time **escalation email to you** when a request is overdue or out of reminders. |
| Hardening | Strict CSP (no inline scripts), rate limits on login, signup, uploads, AI drafts and the API, Redis-backed limits, `/healthz/`, HTTPS/HSTS in production, secrets required when `DEBUG=0`. |
| Tests | 108 (the original 43 plus 65 new). |

## Run it
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export DEBUG=1                      # dev mode (production requires SECRET_KEY)
python manage.py migrate            # also seeds the industry packs
python manage.py seed_demo          # demo@example.com / demo-password-123 + two sample requests
python manage.py runserver
```
Emails and texts print to the console in dev. Run tests with `DEBUG=1 python manage.py test`.

## Upgrading from the previous version
`python manage.py migrate` applies `0002_handoff_v2` (additive: new columns and the new item types; no data is changed).
One **default changed**: `DEFAULT_COUNTRY` is now `IN`, so a bare 10-digit number is read as an Indian mobile
(must start 6-9). Set `DEFAULT_COUNTRY=US` to keep the old behaviour. Numbers with a `+` country code work either way.

## The AI features
Set `ANTHROPIC_API_KEY` to turn them on. Everything keeps working without it.

* **Builder:** plain English → items. If the AI is down or returns something unusable, the built-in parser takes over,
  so the builder never fails. Every item passes through one validation gate (`core/checklist.py`) whatever its source.
* **Document check:** the model can only choose between three outcomes (send back, verify, ask a person). The file is
  treated as untrusted data and the model is told to ignore instructions inside it. Identity documents (PAN, Aadhaar,
  passport, photo ID) are marked **always review** by default, so a person approves them even when the AI is confident.
  Tune with `AI_AUTO_VERIFY_CONFIDENCE` and `AI_REJECT_CONFIDENCE`.
* **Privacy:** when on, uploaded files are sent to the AI provider for checking. Each business can switch it off in
  Settings. The reading is shown to your reviewer only, never to the recipient. The model is *instructed* to return at most the last 4 digits of Aadhaar, account and card numbers; that is a prompt instruction, not something the code enforces.

## Integrate
Create a key in **Settings**, then either send plain English:
```bash
curl -X POST $SITE_URL/api/v1/requests/ -H "Authorization: Bearer hf_..." -H "Content-Type: application/json" \
  -d '{"recipient":{"name":"Ravi","phone":"98765 43210"},"text":"Need his PAN card, Aadhaar and ask how he heard about this role","external_ref":"ats-42"}'
```
…or a pack / explicit items: `"pack":"candidate-onboarding-india"` or `"items":[{"label":"Notice period","kind":"choice","rules":{"options":["15 days","30 days"]}}]`.

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/requests/` | Create (plain `text`, `pack`, or `items`) |
| `GET /api/v1/requests/?status=&external_ref=&limit=&offset=` | List |
| `GET /api/v1/requests/<id>/` | Status, progress, answers |
| `POST /api/v1/drafts/` | Plain English → items, nothing created or sent |
| `POST /api/v1/requests/<id>/remind/` and `/cancel/` | Chase or close |
| `GET /api/v1/requests/<id>/files/<file_id>/` | Download a verified file |

Packs: `candidate-onboarding-india`, `kyc-india`, `vendor-onboarding-gst`, `subcontractor-onboarding`, `tax-documents`,
`tenant-application`, `employee-onboarding`, plus any template you save.

**Webhook** (URL in Settings): `POST` with `X-Handoff-Signature: sha256=<hmac>` where
`hmac = HMAC_SHA256(secret, timestamp + "." + raw_body)` and `X-Handoff-Timestamp`. Reject timestamps older than 5 minutes.
The payload includes typed answers (`value`) and, for files, a `download_path` to fetch with your API key.
Failed deliveries retry with exponential backoff.

## Deploy
1. `cp .env.example .env`, set `SECRET_KEY`, `ALLOWED_HOSTS`, `SITE_URL`, `CSRF_TRUSTED_ORIGINS`; then `docker compose up -d --build`
   (web, Postgres, Redis and the scheduler).
2. Put it behind HTTPS. With `DEBUG=0` the app redirects to HTTPS, sets secure cookies and HSTS. Set `TRUST_X_FORWARDED_FOR=1` only behind a proxy that sets that header.
3. Persist the `media` volume and back up Postgres and media together. Configure SMTP and (optionally) Twilio.
4. The scheduler runs `send_reminders` (reminders **and** escalation) and `retry_deliveries` every 5 minutes, `purge_expired` daily at 03:00.
5. Set `ALLOW_SIGNUP=0` once your first accounts exist.
6. Point your uptime monitor at `/healthz/`.

## Security notes
Org-scoped queries everywhere (tested), CSRF on all staff forms, strict CSP with no inline script, files stored outside
static/media and served only through authenticated views (`nosniff`, sandboxed CSP), webhook SSRF guard (no private IPs,
no redirects), hashed API keys, per-endpoint rate limits, per-item attempt caps, 256-bit recipient links, recipient pages
are `no-store`/`noindex`, append-only audit log, SHA-256 hash of every upload, user-supplied rules are allow-listed
(no arbitrary regexes from the UI or AI).

## Honest limitations (read before real customers)
- **The AI paths have been tested with mocked model responses only.** No live model call was made while building this.
  Before relying on auto-verify, run real sample documents through your key and measure how often it is right.
- Photos and scans are never auto-approved without the AI; with the AI off they go to a person. Signatures are checked
  for ink, not matched against anything.
- **Aadhaar numbers and copies have specific legal handling rules in India.** The pack asks for a masked copy; get legal
  advice on storage, retention and the AI step before collecting them at scale. This is not legal advice.
- Validation (including the AI call, up to `AI_TIMEOUT` seconds) runs inside the upload request. Move it to a task queue before high volume.
- The camera and touch flows were tested in an emulated phone browser, not on physical devices.
- Files live on local disk by default; use S3-compatible storage for multi-server deployments.
- One business per user account; no team roles or SSO yet.
- From the project document, **not built**: Google Drive/Dropbox/spreadsheet delivery, Slack/Zapier/CRM connectors,
  forwarded-email intake, reusable verified profiles. Today delivery is email, zip, webhook and API.
- Not HIPAA-ready; SOC 2 not started. Get legal review of the consent text.
