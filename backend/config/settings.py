from pathlib import Path
from datetime import timedelta
import os
from dotenv import load_dotenv
from decouple import config
from corsheaders.defaults import default_headers
from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")


SECRET_KEY = config("SECRET_KEY")
DEBUG = config("DEBUG", default=True, cast=bool)
ALLOWED_HOSTS = ['*']
CORS_ALLOW_ALL_ORIGINS = True
CORS_ALLOW_CREDENTIALS = True

# HTTPS behind Nginx
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

# Trusted origins
CSRF_TRUSTED_ORIGINS = [
    "https://myofficehrms.com",
    "https://www.myofficehrms.com",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]


# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'django_celery_beat',
    'corsheaders',
    'rest_framework',
    'rest_framework_simplejwt.token_blacklist',
    'storages',
    'drf_spectacular',

    'app.accounts',
    'app.audit',
    'app.clients',
    'app.projects',
    'app.employees',
    'app.location_master',
    'app.payments',
    'app.vendors',
    'app.disbursements',
    'app.expenses',
    'app.social_media',
    'app.attendance',
    'app.calendar_app',
    'app.leave',
    'app.payroll',
    'app.communications',
    'app.recruitment',
    'app.helpdesk',
    'app.assets',
    'app.visitors',
    'app.reports',
    'app.worklog',
    'app.gatepass',
    'app.approvals',
    "app.tax",
    "app.exits",
    "app.platform_support",
    "app.loans",
    "app.bonus",
    "app.performance",
    "app.storage_manager",
    "app.engagement",
    "app.data_import",
    "app.subscriptions",
]

# Middleware
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    "corsheaders.middleware.CorsMiddleware",
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

# Cors
CORS_ALLOW_ALL_ORIGINS = True
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_HEADERS = list(default_headers) + ["Authorization", "idempotency-key"]
CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]

# Database
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.mysql",
        "NAME": config("DB_NAME"),
        "USER": config("DB_USER"),
        "PASSWORD": config("DB_PASSWORD"),
        "HOST": config("DB_HOST"),
        "PORT": config("DB_PORT", default="3306"),
        "OPTIONS": {
            "charset": "utf8mb4",
        },
    }
}


# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {   'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator', },
    {   'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',   },
    {   'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',  },
    {   'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator', },
]


# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'
USE_I18N = True
USE_TZ = True


# Static files (CSS, JavaScript, Images)
STATIC_URL = 'static/'

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Abstract user
AUTH_USER_MODEL = 'accounts.User'


# Your existing REST_FRAMEWORK settings
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    "DEFAULT_RENDERER_CLASSES": (
        "config.renderers.S3JSONRenderer",
        "rest_framework.renderers.BrowsableAPIRenderer",
    ),
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '1000/hour',
        'user': '1000/hour',
        'login': '5/minute',
        'otp_send': '5/10minutes',
        'otp_verify': '5/10minutes',
        'password_reset': '3/hour',
        'register': '5/hour',
    },
}

# Configure token lifetimes here
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(days=1),      # Adjust as needed (e.g., hours=12, minutes=30)
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),     # Time limit to get a new access token
    'ROTATE_REFRESH_TOKENS': True,                   # Optional: issue a new refresh token on refresh
    'BLACKLIST_AFTER_ROTATION': True,                # Optional: invalidate old refresh tokens
}

# Configure spectacular setting here
SPECTACULAR_SETTINGS = {
    'TITLE': 'ERP API Documentation',
    'DESCRIPTION': 'Complete ERP Backend API Documentation',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
}


# AWS S3 CONFIGURATION
AWS_ACCESS_KEY_ID = config("AWS_ACCESS_KEY_ID", default=None)
AWS_SECRET_ACCESS_KEY = config("AWS_SECRET_ACCESS_KEY", default=None)
AWS_STORAGE_BUCKET_NAME = config("AWS_STORAGE_BUCKET_NAME")
AWS_S3_REGION_NAME = config("AWS_S3_REGION_NAME", default="ap-south-1")
AWS_DEFAULT_ACL = None
AWS_S3_FILE_OVERWRITE = False
AWS_QUERYSTRING_AUTH = config("AWS_QUERYSTRING_AUTH", default=False, cast=bool)
S3_RETURN_FULL_URL = config("S3_RETURN_FULL_URL", default=True, cast=bool)

STORAGES = {
    "default": {
        "BACKEND": "storages.backends.s3.S3Storage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}


# EMAIL / SMTP CONFIGURATION
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = config("EMAIL_HOST", default="smtp.gmail.com")
EMAIL_PORT = config("EMAIL_PORT", default=465, cast=int)
EMAIL_HOST_USER = config("EMAIL_HOST_USER")
DEFAULT_FROM_EMAIL = EMAIL_HOST_USER
EMAIL_HOST_PASSWORD = config("EMAIL_HOST_PASSWORD")
EMAIL_USE_SSL = config("EMAIL_USE_SSL", default=True, cast=bool)
EMAIL_USE_TLS = config("EMAIL_USE_TLS", default=False, cast=bool)
EMAIL_TIMEOUT = 30


# Batch 51
FACE_ENGINE = config("FACE_ENGINE", default="dlib")                          # dlib | opencv
FACE_DLIB_THRESHOLD_OFFSET = config("FACE_DLIB_THRESHOLD_OFFSET", default=5, cast=int)
EMPLOYEE_TEST_PASSWORD = config("EMPLOYEE_TEST_PASSWORD", default=None)      # used only while DEBUG = True
PUBLIC_BACKEND_URL = config("PUBLIC_BACKEND_URL", default="")                # e.g. https://api.yourdomain.com
FRONTEND_URL = config("FRONTEND_URL")


MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"


# COMPANY INFORMATION
COMPANY_NAME = "Quivonex Solutions"
COMPANY_ADDRESS = "Your Company Address"
COMPANY_EMAIL = "your-email@example.com"
COMPANY_PHONE = "+91 9876543210"
COMPANY_GST = "YOUR-GST-NUMBER"

# EMAILS / AUDIT
EMAIL_BRAND_NAME = "My Office HRMS"
AUDIT_RETENTION_DAYS = 365   


# SOCIAL MEDIA ACCOUNT CONNECT
META_APP_ID = os.getenv("META_APP_ID")
META_APP_SECRET = os.getenv("META_APP_SECRET")
META_CONFIG_ID = os.getenv("META_CONFIG_ID")
META_REDIRECT_URI = os.getenv("META_REDIRECT_URI")
META_API_VERSION = os.getenv("META_API_VERSION")


# CELERY / REDIS
CELERY_BROKER_URL = config("CELERY_BROKER_URL", default="redis://127.0.0.1:6379/0")
CELERY_RESULT_BACKEND = config("CELERY_RESULT_BACKEND", default="redis://127.0.0.1:6379/1")
CACHE_URL = config("CACHE_URL", default="redis://127.0.0.1:6379/2")
if CACHE_URL:
    CACHES = {
        "default": {
            "BACKEND": "common.cache.SafeRedisCache",
            "LOCATION": CACHE_URL,
            "KEY_PREFIX": "oms",
            "TIMEOUT": 300,
        }
    }
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = True
CELERY_BEAT_SCHEDULE = {
    "attendance-auto-mark-absent-every-5-minutes": {
        "task": "app.attendance.tasks.auto_mark_absent_task",
        "schedule": 300.0,
    },
    "attendance-flag-stale-sessions-every-5-minutes": {
        "task": "app.attendance.tasks.flag_stale_attendance_task",
        "schedule": 300.0,
    },
    "platform-support-auto-close": {
        "task": "app.platform_support.tasks.auto_close_task",
        "schedule": crontab(hour=2, minute=15),
    },
    "audit-purge-old-entries": {
        "task": "app.audit.tasks.purge_audit_logs_task",
        "schedule": crontab(hour=3, minute=10),
    },
    "employee-document-expiry-reminders": {
        "task": "app.employees.tasks.document_expiry_reminder_task",
        "schedule": crontab(hour=9, minute=5),
    },
    "employment-end-reminders": {
        "task": "app.employees.tasks.employment_end_reminder_task",
        "schedule": crontab(hour=9, minute=15),
    },
    "referral-rewards-check": {
        "task": "app.recruitment.tasks.referral_rewards_check_task",
        "schedule": crontab(hour=9, minute=25),
    },
    "attendance-punch-reminders": {
        "task": "app.attendance.tasks.punch_reminder_task",
        "schedule": 300.0,
    },
    "storage-usage-scan": {
        "task": "app.storage_manager.tasks.storage_usage_task",
        "schedule": crontab(hour=1, minute=40),
    },
    "storage-auto-cleanup": {
        "task": "app.storage_manager.tasks.storage_auto_cleanup_task",
        "schedule": crontab(hour=2, minute=40),
    },
    "temp-password-reminder":    {
        "task": "app.accounts.tasks.temp_password_reminder_task",
        "schedule": crontab(hour=9, minute=10)
    },
    "apply-organization-status": {
        "task": "app.accounts.tasks.apply_organization_status_task",
        "schedule": crontab(hour=0, minute=15),
    },
    "subscription-daily": {
        "task": "app.subscriptions.tasks.subscription_daily_task",
        "schedule": crontab(hour=6, minute=17),
    },
    "reconcile-disbursements": {
        "task": "app.disbursements.tasks.reconcile_disbursements",
        "schedule": 120.0,
    },
    "platform-ticket-overdue": {
        "task": "app.platform_support.tasks.ticket_overdue_task",
        "schedule": 900.0,
    },
    "database-auto-backup": {
        "task": "app.accounts.tasks.database_auto_backup_task",
        "schedule": crontab(hour=1, minute=15),
    },
    "security-codes-cleanup": {
        "task": "app.accounts.tasks.security_codes_cleanup_task",
        "schedule": crontab(hour=3, minute=25),
    },
    "recruitment-interview-reminders": {
        "task": "app.recruitment.tasks.interview_reminders_task",
        "schedule": crontab(minute="*/15")
    },
    "recurring-expenses-daily": {
        "task": "app.expenses.tasks.recurring_expenses_daily_task",
        "schedule": crontab(hour=6, minute=40)
    },
    "payments-daily": {
        "task": "app.payments.tasks.payment_daily_task",
        "schedule": crontab(hour=8, minute=35)
    },
    "asset-document-expiry": {
        "task": "app.assets.tasks.asset_document_expiry_task",
        "schedule": crontab(hour=9, minute=35)
    },
}


# FIREBASE CREDENTIALS
FIREBASE_CREDENTIALS_PATH = config(
    "FIREBASE_CREDENTIALS_PATH",
    default=None
)


DISBURSEMENTS_ENCRYPTION_KEY = config("DISBURSEMENTS_ENCRYPTION_KEY", default="")
DISBURSEMENTS_LIVE_ENABLED = config("DISBURSEMENTS_LIVE_ENABLED", default=False, cast=bool)


# Sentry error tracking
from common.sentry import init_sentry  # noqa: E402
init_sentry()
