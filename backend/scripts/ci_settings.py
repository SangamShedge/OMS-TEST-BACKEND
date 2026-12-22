"""
Batch 58: settings for the GitHub Actions test run only (.github/workflows/backend-tests.yml).
Real config/settings.py + a throw-away MySQL database, files on local disk, emails kept in memory.
Never use this on a server.
"""
import os
import tempfile

for _k, _v in {"SECRET_KEY": "ci-only-secret-key", "FRONTEND_URL": "http://localhost:4200",
               "AWS_STORAGE_BUCKET_NAME": "ci", "EMAIL_HOST_USER": "ci@example.com",
               "EMAIL_HOST_PASSWORD": "ci", "DEBUG": "False",
               "FIREBASE_CREDENTIALS_PATH": "/nonexistent.json"}.items():
    os.environ.setdefault(_k, _v)

from config.settings import *  # noqa: E402,F401,F403

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
MEDIA_ROOT = os.path.join(tempfile.gettempdir(), "oms_ci_media")
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
CELERY_TASK_ALWAYS_EAGER = False
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
