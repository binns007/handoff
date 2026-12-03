"""Handoff settings. Everything environment-specific comes from env vars (see .env.example)."""
import os
import sys
from pathlib import Path

import dj_database_url
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent
TESTING = "test" in sys.argv


def env(key, default=None):
    return os.environ.get(key, default)


def flag(key, default=False):
    return env(key, "1" if default else "0").lower() in ("1", "true", "yes", "on")


DEBUG = flag("DEBUG")
SECRET_KEY = env("SECRET_KEY")
if not SECRET_KEY:
    if DEBUG or TESTING:
        SECRET_KEY = "dev-only-insecure-key"
    else:
        raise ImproperlyConfigured("SECRET_KEY is required when DEBUG is off. Generate one: python -c \"import secrets;print(secrets.token_urlsafe(50))\"")

ALLOWED_HOSTS = [h.strip() for h in env("ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",") if h.strip()]
CSRF_TRUSTED_ORIGINS = [o.strip() for o in env("CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()]
SITE_URL = env("SITE_URL", "http://localhost:8000").rstrip("/")

INSTALLED_APPS = [
    "django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    "core",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "core.middleware.SecurityHeadersMiddleware",
]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [], "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
        "core.context.staff",
    ]},
}]

DATABASES = {"default": dj_database_url.config(default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}", conn_max_age=60)}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Cache backs rate limiting. Use Redis (REDIS_URL) when running more than one process.
if env("REDIS_URL"):
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": env("REDIS_URL")}}
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "handoff"}}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/login/"
LANGUAGE_CODE = "en-us"
TIME_ZONE = env("TIME_ZONE", "Asia/Kolkata")
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}
# Uploaded documents are PRIVATE: never served as static/media, only through authenticated views.
MEDIA_ROOT = Path(env("MEDIA_ROOT", str(BASE_DIR / "private_media")))
FILE_UPLOAD_PERMISSIONS = 0o640
DATA_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024  # non-file request bodies (JSON, forms)

# ---- Handoff behaviour ----
ALLOW_SIGNUP = flag("ALLOW_SIGNUP", True)
DEFAULT_COUNTRY = env("DEFAULT_COUNTRY", "IN").upper()  # how bare 10-digit phone numbers are read: IN or US
REQUEST_TTL_DAYS = int(env("REQUEST_TTL_DAYS", "30"))
MAX_UPLOAD_MB = int(env("MAX_UPLOAD_MB", "15"))
MAX_ATTEMPTS_PER_ITEM = int(env("MAX_ATTEMPTS_PER_ITEM", "8"))
MAX_DELIVERY_ATTEMPTS = int(env("MAX_DELIVERY_ATTEMPTS", "6"))
HOURS_SAVED_PER_PACKET = float(env("HOURS_SAVED_PER_PACKET", "1"))  # used by the dashboard's value tile
WEBHOOK_ALLOW_PRIVATE = flag("WEBHOOK_ALLOW_PRIVATE", DEBUG or TESTING)  # SSRF guard; keep off in production
TRUST_X_FORWARDED_FOR = flag("TRUST_X_FORWARDED_FOR")  # only behind a proxy that sets it
VALIDATION_HOOKS = [h for h in env("VALIDATION_HOOKS", "").split(",") if h]  # dotted paths, e.g. a custom validator

# ---- AI (optional: everything still works without a key) ----
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = env("ANTHROPIC_MODEL", "claude-sonnet-5-5")
AI_TIMEOUT = int(env("AI_TIMEOUT", "25"))
AI_AUTO_VERIFY_CONFIDENCE = float(env("AI_AUTO_VERIFY_CONFIDENCE", "0.9"))  # below this a person reviews
AI_REJECT_CONFIDENCE = float(env("AI_REJECT_CONFIDENCE", "0.85"))  # a confident mismatch goes back to the sender

# ---- Rate limits (per window in seconds) ----
THROTTLE = {
    "login": (10, 300), "signup": (10, 3600), "draft": (30, 300),
    "upload": (40, 600), "api": (120, 60), "recipient": (240, 60),
}

# ---- Notifications ----
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "Handoff <no-reply@localhost>")
if env("EMAIL_HOST"):
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_HOST = env("EMAIL_HOST")
    EMAIL_PORT = int(env("EMAIL_PORT", "587"))
    EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
    EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
    EMAIL_USE_TLS = flag("EMAIL_USE_TLS", True)
else:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
SMS_BACKEND = env("SMS_BACKEND", "console")  # "console" or "twilio"
TWILIO_ACCOUNT_SID = env("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = env("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM_NUMBER = env("TWILIO_FROM_NUMBER", "")

# ---- Security ----
FORCE_HTTPS = flag("FORCE_HTTPS", not (DEBUG or TESTING))
if FORCE_HTTPS:
    SECURE_SSL_REDIRECT = True
    SECURE_REDIRECT_EXEMPT = [r"^healthz/$"]  # load balancers probe over plain http
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"
LOGGING = {"version": 1, "disable_existing_loggers": False,
           "handlers": {"console": {"class": "logging.StreamHandler"}},
           "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")}}
