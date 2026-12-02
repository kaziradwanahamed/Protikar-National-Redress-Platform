from config.settings.base import *  # noqa: F401, F403
from config.settings.base import ALLOWED_HOSTS, env

DEBUG = False
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

# Render.com host and CSRF trust (RENDER_EXTERNAL_HOSTNAME is injected by Render)
RENDER_EXTERNAL_HOSTNAME = env("RENDER_EXTERNAL_HOSTNAME", default="")
RENDER_ALLOWED_HOSTS = [".onrender.com"]
if RENDER_EXTERNAL_HOSTNAME:
    RENDER_ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)
ALLOWED_HOSTS = list(dict.fromkeys([*ALLOWED_HOSTS, *RENDER_ALLOWED_HOSTS]))

RENDER_TRUSTED_ORIGINS = ["https://*.onrender.com"]
if RENDER_EXTERNAL_HOSTNAME:
    RENDER_TRUSTED_ORIGINS.append(f"https://{RENDER_EXTERNAL_HOSTNAME}")
CSRF_TRUSTED_ORIGINS = list(
    dict.fromkeys([*env.list("CSRF_TRUSTED_ORIGINS", default=[]), *RENDER_TRUSTED_ORIGINS])
)

# ---------------------------------------------------------------------------
# Static files via WhiteNoise (no external CDN/bucket needed on Render).
# The WhiteNoiseMiddleware + CompressedManifestStaticFilesStorage are wired in
# base.py; here we set the production caching headers for the hashed assets.
# ---------------------------------------------------------------------------
STORAGES["staticfiles"] = {  # noqa: F405  (STORAGES provided by base via * import)
    "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
}
# Hashed filenames are content-addressed, so they can be cached immutably.
WHITENOISE_MAX_AGE = 31536000  # 1 year

# A static asset missing from the hashed manifest must NEVER raise an HTTP 500 in
# production. Non-strict mode degrades gracefully (serves the unhashed name)
# instead of raising, and also keeps `collectstatic` from failing on an
# unresolved url() reference inside a CSS/JS file.
WHITENOISE_MANIFEST_STRICT = False

# ---------------------------------------------------------------------------
# Zero-external-service defaults for Render Free Tier (no side containers).
# base.py already gates these on their env vars, so when REDIS_URL, KAFKA_* and
# MINIO_ENDPOINT_URL are unset the app boots cleanly using:
#   * CACHES         -> LocMemCache
#   * CHANNEL_LAYERS -> InMemoryChannelLayer
#   * media STORAGES -> FileSystemStorage  (static served by WhiteNoise, above)
#   * Celery         -> CELERY_TASK_ALWAYS_EAGER = True  (no broker required)
# Nothing below needs Redis, Kafka or MinIO to be running.
# ---------------------------------------------------------------------------

# Email: console backend by default (no SMTP side-service on the free tier).
# Set EMAIL_BACKEND + SMTP vars in the Render dashboard to send real mail.
EMAIL_BACKEND = env("EMAIL_BACKEND", default="django.core.mail.backends.console.EmailBackend")
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="Protikar <noreply@protikar.gov.bd>")

# AI Cognitive Triage on Modal (serverless): allow generous headroom for cold
# starts. FastAPIAITriageClient falls back to local in-process triage on timeout,
# so a slow/absent Modal endpoint can never 500 or block intake indefinitely.
AI_SERVICE_TIMEOUT_SECONDS = float(env("AI_SERVICE_TIMEOUT_SECONDS", default="25.0"))
