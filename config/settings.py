"""Gym platform backend settings.

One shared Django backend for gym-user, gym-admin, gym-owner and gym-client.
All secrets and the database come from `.env` (never committed).
"""
import os
import ssl
import sys
from datetime import timedelta
from pathlib import Path

import pymysql
from dotenv import load_dotenv

# PyMySQL stands in for mysqlclient (no compiler needed on Windows).
pymysql.version_info = (2, 2, 1, "final", 0)
pymysql.install_as_MySQLdb()

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def env_list(name: str) -> list[str]:
    return [x.strip() for x in os.environ.get(name, "").split(",") if x.strip()]


SECRET_KEY = os.environ.get("SECRET_KEY", "dev-only-insecure-key-change-me")
DEBUG = env_bool("DEBUG", False)
ALLOWED_HOSTS = env_list("ALLOWED_HOSTS")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "corsheaders",
    "rest_framework",
    "apps.core",
    "apps.tenants",
    "apps.accounts",
    "apps.members",
    "apps.payments",
    "apps.billing",
    "apps.door",
    "apps.freelancers",
    "apps.link",
    "apps.reports",
    "apps.notifications",
    "apps.classes",
    "apps.workouts",
    "apps.chat",
    "apps.cashbook",
    "apps.apex",
    "apps.remarks",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# --- database: MySQL from .env; the test runner uses in-memory SQLite so tests
# never touch the hosted database.
if "test" in sys.argv:
    DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]  # fast tests only
else:
    _db_options = {"charset": "utf8mb4"}
    if env_bool("DB_SSL", False):
        _ctx = ssl.create_default_context()
        _ctx.check_hostname = False
        _ctx.verify_mode = ssl.CERT_NONE
        _db_options["ssl"] = _ctx
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.mysql",
            "NAME": os.environ.get("DB_NAME", ""),
            "USER": os.environ.get("DB_USER", ""),
            "PASSWORD": os.environ.get("DB_PASSWORD", ""),
            "HOST": os.environ.get("DB_HOST", "127.0.0.1"),
            "PORT": os.environ.get("DB_PORT", "3306"),
            "OPTIONS": _db_options,
            # 0 closes the connection after each request. Serverless instances that
            # keep connections open use up the hosted MySQL connection limit.
            "CONN_MAX_AGE": int(os.environ.get("DB_CONN_MAX_AGE", "0")),
        }
    }

AUTH_USER_MODEL = "accounts.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Addis_Ababa"
USE_I18N = False
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

_LOCAL_PORTS = (3000, 3001, 3002, 8081, 8082, 19006)
_DEFAULT_CORS = [f"http://{host}:{port}" for port in _LOCAL_PORTS for host in ("localhost", "127.0.0.1")]
# Comma separated in the env; when unset, the local dev ports of every front end web build.
CORS_ALLOWED_ORIGINS = env_list("CORS_ALLOWED_ORIGINS") or _DEFAULT_CORS

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["apps.accounts.access.BranchAwareJWTAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 50,
    "EXCEPTION_HANDLER": "apps.core.errors.api_exception_handler",
    "DEFAULT_THROTTLE_CLASSES": [],
    "DEFAULT_THROTTLE_RATES": {
        "public_signup": os.environ.get("PUBLIC_SIGNUP_RATE", "5/hour"),
        "public_gym_signup": os.environ.get("PUBLIC_GYM_SIGNUP_RATE", "10/hour"),
        # The waiting page asks every 30 seconds; the price preview asks as the form changes.
        "public_gym_status": os.environ.get("PUBLIC_GYM_STATUS_RATE", "600/hour"),
        "public_quote": os.environ.get("PUBLIC_QUOTE_RATE", "600/hour"),
        "public_renewal": os.environ.get("PUBLIC_RENEWAL_RATE", "120/hour"),
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=30),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=14),
    "AUTH_HEADER_TYPES": ("Bearer",),
}

# Machine IDs 1..MACHINE_ID_MAX are for people; the range above is reserved for
# later temporary (walk-in) enrollment on door devices.
MACHINE_ID_MAX = 8999
WALKIN_ID_START = 9000

# Link API to the trainer system (server to server, HMAC signed).
LINK_SHARED_SECRET = os.environ.get("LINK_SHARED_SECRET", "")
TRAINER_LINK_URL = os.environ.get("TRAINER_LINK_URL", "")  # optional: push events here
LINK_MAX_SKEW_SECONDS = 300

# Expo push notifications. Off unless explicitly enabled; never on in tests. No secrets needed
# for the public Expo push endpoint (an optional access token raises the rate limits).
EXPO_PUSH_ENABLED = env_bool("EXPO_PUSH_ENABLED", False) and "test" not in sys.argv
EXPO_PUSH_URL = os.environ.get("EXPO_PUSH_URL", "https://exp.host/--/api/v2/push/send")
EXPO_ACCESS_TOKEN = os.environ.get("EXPO_ACCESS_TOKEN", "")

# Link reconcile: undelivered events are retried with backoff, then dead-lettered.
LINK_MAX_ATTEMPTS = int(os.environ.get("LINK_MAX_ATTEMPTS", "8"))
