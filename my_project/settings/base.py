"""
Django settings para el Sistema de Gestión de Triage y Flujo de Pacientes (SGTP).
Carga estricta y centralizada desde .env (Fail-Fast).
"""
import os
from pathlib import Path
import environ
from django.core.exceptions import ImproperlyConfigured
from corsheaders.defaults import default_headers

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()
env_file = BASE_DIR / '.env'

if env_file.exists():
    environ.Env.read_env(str(env_file))

# ==============================================================================
# 1. CLAVES Y VARIABLES SENSIBLES (ESTRICTAMENTE DESDE .env - ZERO HARDCODED)
# ==============================================================================
SECRET_KEY = env('DJANGO_SECRET_KEY')
DEBUG = env.bool('DJANGO_DEBUG', default=False)
ALLOWED_HOSTS = [
    h.strip()
    for h in env.list('DJANGO_ALLOWED_HOSTS')
    if h.strip() and h.strip() not in ('.vercel.app', '*.vercel.app')
]

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
# Deshabilitado por defecto para evitar Host header spoofing fuera del proxy confiable
USE_X_FORWARDED_HOST = env.bool('DJANGO_USE_X_FORWARDED_HOST', default=False)

SECURE_SSL_REDIRECT = env.bool('DJANGO_SECURE_SSL_REDIRECT', default=not DEBUG)
SECURE_HSTS_SECONDS = env.int('DJANGO_SECURE_HSTS_SECONDS', default=31536000 if not DEBUG else 0)
SECURE_HSTS_INCLUDE_SUBDOMAINS = not DEBUG
SECURE_CONTENT_TYPE_NOSNIFF = True

SGTP_PROXY_SECRET = env('SGTP_PROXY_SECRET', default='').strip()

CORS_ALLOWED_ORIGINS = [
    o.strip()
    for o in env.list('DJANGO_CORS_ALLOWED_ORIGINS')
    if o.strip() and o.strip() not in ('.vercel.app', 'https://.vercel.app', '*.vercel.app')
]

CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_ALL_ORIGINS = False

CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in env.list('DJANGO_CSRF_TRUSTED_ORIGINS', default=CORS_ALLOWED_ORIGINS)
    if o.strip() and o.strip() not in ('.vercel.app', 'https://.vercel.app', '*.vercel.app')
]

ALLOWED_WS_ORIGINS = [
    o.strip()
    for o in env.list('ALLOWED_WS_ORIGINS', default=CORS_ALLOWED_ORIGINS)
    if o.strip() and o.strip() not in ('.vercel.app', 'https://.vercel.app', '*.vercel.app')
]

# ==============================================================================
# COOKIES & SESIONES (Proxy same-site en Vercel /api -> SameSite=Lax + CSRF)
# ==============================================================================
SESSION_COOKIE_SAMESITE = env('DJANGO_SESSION_COOKIE_SAMESITE', default='Lax')
SESSION_COOKIE_SECURE = env.bool('DJANGO_SESSION_COOKIE_SECURE', default=not DEBUG)
SESSION_COOKIE_HTTPONLY = True

CSRF_COOKIE_SAMESITE = env('DJANGO_CSRF_COOKIE_SAMESITE', default='Lax')
CSRF_COOKIE_SECURE = env.bool('DJANGO_CSRF_COOKIE_SECURE', default=not DEBUG)
CSRF_COOKIE_HTTPONLY = False
CSRF_FAILURE_VIEW = 'app.core.authentication.csrf_failure_json'

# Criptografía: Field-Level Encryption (Fernet) para Pacientes
FERNET_ENCRYPTION_KEY = env('FERNET_ENCRYPTION_KEY')

# Criptografía: Payload Encryption JWE (RFC 7516 A256GCM)
JWE_SECRET_KEY = env('JWE_SECRET_KEY')
JWE_PAYLOAD_ENCRYPTION_ENABLED = env.bool('JWE_PAYLOAD_ENCRYPTION_ENABLED', default=False)

# Autodesbloqueo de emergencia con token criptográfico
EMERGENCY_UNLOCK_SECRET_TOKEN = env('EMERGENCY_UNLOCK_SECRET_TOKEN')

# Integración OCR On-Premise LAN y Asistente Opcional de Visión IA Gratuito (Gemini / Groq / Ollama)
OCR_SERVICE_URL = env('OCR_SERVICE_URL')
OCR_SERVICE_TIMEOUT_SECONDS = env.int('OCR_SERVICE_TIMEOUT_SECONDS', default=15)
OCR_SIMILARITY_THRESHOLD = env.int('OCR_SIMILARITY_THRESHOLD', default=80)
OCR_VISUAL_SHORTLIST_CAP = env.int('OCR_VISUAL_SHORTLIST_CAP', default=20)
OCR_VISION_ENABLED = env.bool('OCR_VISION_ENABLED', default=False)
OCR_LEGACY_UPLOAD_ENABLED = env.bool('OCR_LEGACY_UPLOAD_ENABLED', default=False)
OCR_IA_DAILY_LIMIT_POR_USUARIO = env.int('OCR_IA_DAILY_LIMIT_POR_USUARIO', default=100)
OCR_SERVICE_ALLOWED_HOSTS = env.list('OCR_SERVICE_ALLOWED_HOSTS', default=[])
OCR_VISION_API_KEY = env('OCR_VISION_API_KEY', default=env('GEMINI_API_KEY', default=''))
OCR_VISION_PROVIDER = env('OCR_VISION_PROVIDER', default='gemini')
OCR_VISION_MODEL = env('OCR_VISION_MODEL', default='gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-3.8-flash')
OCR_VISION_RETRY_DELAY_SECONDS = env.float('OCR_VISION_RETRY_DELAY_SECONDS', default=0.8)
OCR_VISION_OLLAMA_URL = env('OCR_VISION_OLLAMA_URL', default='http://localhost:11434')
OCR_VISION_TIMEOUT_SECONDS = env.float('OCR_VISION_TIMEOUT_SECONDS', default=20.0)

# Límites globales de subida / payload en memoria (anti-DoS)
DATA_UPLOAD_MAX_MEMORY_SIZE = env.int('DATA_UPLOAD_MAX_MEMORY_SIZE', default=10 * 1024 * 1024)
FILE_UPLOAD_MAX_MEMORY_SIZE = env.int('FILE_UPLOAD_MAX_MEMORY_SIZE', default=8 * 1024 * 1024)

CORS_ALLOW_HEADERS = list(default_headers) + [
    'authorization',
    'x-monitor-token',
    'x-totem-token',
]

# ==============================================================================
# 2. APLICACIONES REGISTRADAS
# ==============================================================================
DJANGO_APPS = [
    'daphne',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
]

THIRD_PARTY_APPS = [
    'rest_framework',
    'corsheaders',
    'auditlog',
    'drf_spectacular',
    'channels',
]

LOCAL_APPS = [
    'app.apps.AppConfig',
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

AUTH_USER_MODEL = 'app.Personal'

# ==============================================================================
# 3. MIDDLEWARE PIPELINE
# ==============================================================================
MIDDLEWARE = [
    'app.middlewares.trusted_hosts.TrustedHostsMiddleware',
    'app.middlewares.logging.RequestLoggingMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'auditlog.middleware.AuditlogMiddleware',
    'app.middlewares.audit_context.AuditContextMiddleware',
    'app.middlewares.security.ShiftScheduleRestrictionMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'app.middlewares.error_handler.GlobalErrorHandlerMiddleware',
]

ROOT_URLCONF = 'my_project.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'my_project.wsgi.application'
ASGI_APPLICATION = 'my_project.asgi.application'

# ==============================================================================
# 4. BASE DE DATOS (POSTGRESQL / SUPABASE CON SSL)
# ==============================================================================
DATABASES = {
    'default': env.db('DATABASE_URL')
}
db_ssl_mode = env('DB_SSL_MODE', default='require')
if DATABASES['default']['ENGINE'] == 'django.db.backends.postgresql':
    DATABASES['default'].setdefault('OPTIONS', {})['sslmode'] = db_ssl_mode
    DATABASES['default']['CONN_MAX_AGE'] = env.int('DB_CONN_MAX_AGE', default=0)
    DATABASES['default']['CONN_HEALTH_CHECKS'] = True
    DATABASES['default']['DISABLE_SERVER_SIDE_CURSORS'] = True
    # Si se conecta al pooler de Supabase en puerto 5432 (Session Mode, límite 15 conexiones),
    # migrar automáticamente al puerto 6543 (Transaction Mode) para evitar EMAXCONNSESSION en ASGI/Daphne.
    if (
        env.bool('DB_USE_TRANSACTION_POOLER', default=True)
        and str(DATABASES['default'].get('HOST', '')).endswith('.pooler.supabase.com')
        and str(DATABASES['default'].get('PORT', '')) == '5432'
    ):
        DATABASES['default']['PORT'] = 6543

# ==============================================================================
# 5. POLÍTICA DE HASHING DE CONTRASEÑAS (ARGON2 + PBKDF2)
# ==============================================================================
PASSWORD_HASHERS = [
    'django.contrib.auth.hashers.Argon2PasswordHasher',
    'django.contrib.auth.hashers.PBKDF2PasswordHasher',
    'django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher',
]

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 8}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# ==============================================================================
# 6. INTERNACIONALIZACIÓN Y ZONA HORARIA
# ==============================================================================
LANGUAGE_CODE = 'es-ar'
TIME_ZONE = 'America/Argentina/Buenos_Aires'
USE_I18N = True
USE_TZ = True

# ==============================================================================
# 7. ARCHIVOS ESTÁTICOS
# ==============================================================================
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# ==============================================================================
# 8. DJANGO REST FRAMEWORK & SPECTACULAR
# ==============================================================================
REST_FRAMEWORK = {
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
        'rest_framework.throttling.ScopedRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '60/min',
        'user': '300/min',
        'login': '10/min',
        'emergency': '3/min',
        'unlock_pantalla': '5/min',
        'totem': '20/min',
        'push': '10/min',
        'tts': '30/min',
        'busqueda': '30/min',
        'ocr': '30/min',
        'ocr_ia': '10/min',
        'ping': '120/min',
    },
    'DEFAULT_PAGINATION_CLASS': 'app.core.pagination.RelativePageNumberPagination',
    'PAGE_SIZE': 50,
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'SGTP API - Sistema de Gestión de Triage y Flujo de Pacientes',
    'DESCRIPTION': 'API REST asistencial hospitalaria de alta concurrencia con triage multibox y seguridad FLE/JWE.',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'SERVE_PERMISSIONS': ['app.core.permissions.IsAdminRole'],
    'ENUM_NAME_OVERRIDES': {
        'EstadoTicketEnum': 'app.models.ticket.EstadoTicket',
        'EstadoBoxEnum': 'app.models.box.EstadoBox',
    },
}

# ==============================================================================
# 9. CELERY & REDIS
# ==============================================================================
CELERY_BROKER_URL = env('CELERY_BROKER_URL')
CELERY_RESULT_BACKEND = env('CELERY_RESULT_BACKEND')
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = 'America/Argentina/Buenos_Aires'
CELERY_ENABLE_UTC = False

# Caché (LocMemCache por defecto en Render Free; RedisCache si existe REDIS_URL)
REDIS_URL = env('REDIS_URL', default='').strip()
if REDIS_URL:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': REDIS_URL,
        }
    }
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'sgtp-default-cache',
        }
    }

# Channels Layer en Memoria RAM (Sin necesidad de usar Redis)
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer"
    }
}

# ==============================================================================
# 10. NOTIFICACIONES Y SERVIDOR SMTP
# ==============================================================================
EMAIL_BACKEND = env('EMAIL_BACKEND', default='django.core.mail.backends.smtp.EmailBackend')
EMAIL_HOST = env('EMAIL_HOST')
EMAIL_PORT = env.int('EMAIL_PORT', default=587)
EMAIL_HOST_USER = env('EMAIL_HOST_USER')
EMAIL_HOST_PASSWORD = env('EMAIL_HOST_PASSWORD')
EMAIL_USE_TLS = env.bool('EMAIL_USE_TLS', default=True)
EMAIL_USE_SSL = env.bool('EMAIL_USE_SSL', default=False)
DEFAULT_FROM_EMAIL = env('DEFAULT_FROM_EMAIL')
REPORT_EMAIL_ALLOWED_DOMAINS = [
    d.strip().lower()
    for d in env.list('REPORT_EMAIL_ALLOWED_DOMAINS', default=[])
    if d.strip()
]

# ==============================================================================
# 11. AUDITORÍA INALTERABLE (django-auditlog)
# ==============================================================================
AUDITLOG_ENABLED = env.bool('AUDITLOG_ENABLED', default=True)

# ==============================================================================
# 12. AUDITORÍA OPERACIONAL DE ACTIVIDAD (SGTP) & GEOLOCALIZACIÓN DB-IP
# ==============================================================================
AUDITORIA_PROXY_HOPS = env.int('AUDITORIA_PROXY_HOPS', default=3)
AUDITORIA_RETENCION_DIAS = env.int('AUDITORIA_RETENCION_DIAS', default=365)
AUDITORIA_REDES_CONFIABLES = env.list('AUDITORIA_REDES_CONFIABLES', default=[])
GEOIP_DB_PATH = env('GEOIP_DB_PATH', default=str(BASE_DIR / 'geoip' / 'dbip-city-lite.mmdb'))
DB_LIMITE_MB = env.int('DB_LIMITE_MB', default=500)

# ==============================================================================
# 13. MONITORES DE SALA, TTS Y WEB PUSH (VAPID)
# ==============================================================================
VAPID_PUBLIC_KEY = env('VAPID_PUBLIC_KEY', default='')
VAPID_PRIVATE_KEY = env('VAPID_PRIVATE_KEY', default='')
VAPID_SUBJECT = env('VAPID_SUBJECT', default='mailto:sgtp@hospital.local')
MONITOR_BOX_DEFAULT_PASSCODE = env('MONITOR_BOX_DEFAULT_PASSCODE', default='')

# ==============================================================================
# 14. LOGGING GLOBAL CON REDACCIÓN DE SECRETOS
# ==============================================================================
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'redact_secrets': {
            '()': 'app.core.logging_filters.SecretRedactionFilter',
        },
    },
    'formatters': {
        'standard': {
            'format': '%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'filters': ['redact_secrets'],
            'formatter': 'standard',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
}

