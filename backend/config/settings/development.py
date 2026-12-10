from .base import *
import dj_database_url
import os

DEBUG = True

ALLOWED_HOSTS = ['*']

# Database
# In development, use DATABASE_URL if available, else fallback to sqlite
DATABASES = {
    'default': dj_database_url.config(
        default=os.getenv('DATABASE_URL', f"sqlite:///{BASE_DIR / 'db.sqlite3'}"),
        conn_max_age=600
    )
}

# CORS & CSRF settings for development
CORS_ALLOW_ALL_ORIGINS = True

csrf_origins_env = os.getenv('CSRF_TRUSTED_ORIGINS', '')
CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in csrf_origins_env.split(',') if o.strip()
] if csrf_origins_env else [
    'http://localhost',
    'http://localhost:8000',
    'http://localhost:8080',
    'http://localhost:3000',
    'http://127.0.0.1',
    'http://127.0.0.1:8000',
    'http://127.0.0.1:8080',
    'http://127.0.0.1:3000',
]
