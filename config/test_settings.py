"""
Test settings — ALWAYS forces a disposable in-memory SQLite database.

Run the suite with:

    python manage.py test api --settings=config.test_settings

This module deliberately overrides DATABASES *after* importing the base
settings so the suite can NEVER connect to the production/Supabase database
referenced by DATABASE_URL. Nothing here touches real data.
"""

import os

# Ensure the base settings' fail-loud SECRET_KEY check is satisfied without a
# real secret (we run tests in DEBUG mode).
os.environ.setdefault('DEBUG', 'True')

from .settings import *  # noqa: F401,F403

# Hard override: a throwaway in-memory SQLite DB, regardless of DATABASE_URL.
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': ':memory:',
    }
}

# Fast, deterministic tests.
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
CELERY_TASK_ALWAYS_EAGER = True

# Disable rate limiting during tests. Keep the scope keys defined (with rate
# None) so scoped throttles like `games` don't raise "no rate configured".
REST_FRAMEWORK = {
    **REST_FRAMEWORK,  # noqa: F405
    'DEFAULT_THROTTLE_CLASSES': [],
    'DEFAULT_THROTTLE_RATES': {
        'anon': None,
        'user': None,
        'purchases': None,
        'games': None,
    },
}
