# Handoff

Get documents and information from anyone outside your business: complete, correct, and verified,
without chasing. You describe what you need, the recipient gets a private link (no account), each upload is
checked instantly, reminders go out automatically, and finished packets are delivered to your tools.

## Run it in 2 minutes
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export DEBUG=1                      # dev mode (production requires SECRET_KEY)
python manage.py migrate            # also seeds the industry packs
python manage.py seed_demo          # demo@example.com / demo-password-123 + a sample request
python manage.py runserver
```
Emails and texts print to the console in dev. Run tests with `DEBUG=1 python manage.py test` (43 tests).

## What's included
| Principle | Implementation |
|---|---|
| Need | Request builder (ready-made industry packs or your own list), secure 256-bit recipient links, email + SMS invites |
| Quality | `core/validation.py`: file-type sniffing (not extension), integrity, document-type, expiry and page checks, plain-language errors |
| Destination | Signed webhook with retry/backoff, JSON API, zip download, email notification |
| Proof | Append-only audit log, consent capture, file hashes (SHA-256), version history of every upload |

**Validation policy:** a document is auto-verified only when its content was actually machine-checked and passed.
Photos, scans and anything flagged `always_review` go to the human review queue; they are never silently approved.
Plug in your own AI/OCR checker with `VALIDATION_HOOKS` (callables `hook(item, data, kind, text) -> Result | None`).

## Integrate
Create a key in **Settings**, then:
```bash
curl -X POST $SITE_URL/api/v1/requests/ -H "Authorization: Bearer hf_..." -H "Content-Type: application/json" \
  -d '{"title":"Onboarding","recipient":{"name":"Ana","email":"ana@example.com"},"pack":"subcontractor-onboarding","external_ref":"crm-42"}'
```
`GET /api/v1/requests/<id>/` returns status and progress. Packs: `subcontractor-onboarding`, `tax-documents`,
`tenant-application`, `employee-onboarding`, or send your own `items: [{"label": "...", "kind": "document|text"}]`.

**Webhook** (set the URL in Settings): `POST` with header `X-Handoff-Signature: sha256=<hmac>` where
`hmac = HMAC_SHA256(secret, timestamp + "." + raw_body)` and `X-Handoff-Timestamp`. Reject timestamps older than 5 minutes.
Files are fetched with your API key from each item's `download_path`.

## Deploy checklist
1. `cp .env.example .env`, set `SECRET_KEY`, `ALLOWED_HOSTS`, `SITE_URL`, `CSRF_TRUSTED_ORIGINS`; `docker compose up -d --build`.
2. Put it behind HTTPS (the app redirects to HTTPS and sets secure cookies when `DEBUG=0`).
3. Persist the `media` volume and back up Postgres and media together. Configure SMTP and (optionally) Twilio.
4. Cron/scheduler (included in compose): `send_reminders` hourly, `retry_deliveries` every 5 min, `purge_expired` daily.
5. Set `ALLOW_SIGNUP=0` once your first accounts exist.

## Security notes
Org-scoped queries everywhere (tested), CSRF on all staff forms, files stored outside static/media and served only through
authenticated views with `nosniff` and a sandbox CSP, webhook SSRF guard (no private IPs, no redirects, https only),
hashed API keys, rate limits via per-item attempt caps and upload size cap, recipient pages are `no-store`/`noindex`.

## Honest limitations (read before real customers)
- No OCR: scanned or photographed documents are routed to humans, not read automatically.
- Signatures are not verified by machine; use `always_review` where a signature matters.
- Files live on local disk by default; use S3-compatible storage (e.g. `django-storages`) for multi-server deployments.
- One business per user account; no team roles or SSO yet.
- Validation runs inside the request (fast for these checks). Move to a task queue when you add OCR or AI calls.
- Not HIPAA-ready (needs a BAA with hosting, encryption at rest, access controls review). SOC 2 is not started. Get legal review of consent text.
- The verified-profile network from the project doc is not built; the data model (hashes, per-item results) is ready for it.
