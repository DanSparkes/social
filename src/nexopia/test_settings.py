"""Test-only settings: inherit everything from settings.py, then make the suite fast and deterministic. Keep ENV=local (set via the environment) so logging stays on the local 'logs/' path instead of /var/log/django."""

from nexopia.settings import *  # noqa: F401, F403
from nexopia.settings import DATABASES

# MD5 is ~100x faster than the default PBKDF2 hasher. Test users don't need real password strength, and the factories create many users per test.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# Avoid accumulating every SQL query in connection.queries across 553 tests.
DEBUG = False

# Computed from DEBUG in settings.py; pin it so DEBUG=False above can't empty it. The test client also relies on 'testserver' being permitted.
ALLOWED_HOSTS = ["*"]

# Lockout must stay active so tests can't pass with axes silently disabled.
AXES_ENABLED = True

# Norms tests use tiny fixtures; threshold tests override this explicitly.
MIN_WORLD_COMPARISON_SAMPLE_SIZE = 0

EMAIL_BACKEND = (
    "django.core.mail.backends.locmem.EmailBackend"  # Use in-memory email backend
)
DEFAULT_FROM_EMAIL = "test@nexopia.test"
SERVER_EMAIL = DEFAULT_FROM_EMAIL
SITE_URL = "http://testserver"

# CI has no Redis — use local-memory cache so DRF throttling doesn't fail
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "test-cache",
    }
}

# CI has no Redis — use eager Celery execution so tasks run synchronously without a broker
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_STORE_EAGER_RESULT = True

# CI has no Redis — use the in-memory notification event bus
REALTIME_BACKEND = "memory"

# Use in-memory channel layer instead of Redis for tests
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer",
    },
}

if "default" in DATABASES:
    DATABASES["default"]["CONN_MAX_AGE"] = 0
    if "OPTIONS" in DATABASES["default"]:
        # Pop the 'pool' key if it exists, safely doing nothing if it doesn't
        DATABASES["default"]["OPTIONS"].pop("pool", None)


ALLOWED_HOSTS = list(ALLOWED_HOSTS) + [
    "localhost",
    "127.0.0.1",
]
