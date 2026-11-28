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
ALLOWED_HOSTS = env.list('DJANGO_ALLOWED_HOSTS')

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True

CORS_ALLOWED_ORIGINS = env.list('DJANGO_CORS_ALLOWED_ORIGINS')

CORS_ALLOWED_ORIGIN_REGEXES = [
    r"^https:\/\/.*\.vercel\.app$",
    r"^http:\/\/localhost:\d+$",
    r"^http:\/\/127\.0.0\.1:\d+$",
]

CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_ALL_ORIGINS = DEBUG

CSRF_TRUSTED_ORIGINS = env.list('DJANGO_CSRF_TRUSTED_ORIGINS', default=CORS_ALLOWED_ORIGINS)

# ==============================================================================
# COOKIES & SESIONES (Soporte SPA Desacoplada Cross-Site / Vercel / Render)
# ==============================================================================
SESSION_COOKIE_SAMESITE = env('DJANGO_SESSION_COOKIE_SAMESITE', default='Lax' if DEBUG else 'None')
SESSION_COOKIE_SECURE = env.bool('DJANGO_SESSION_COOKIE_SECURE', default=not DEBUG)
SESSION_COOKIE_HTTPONLY = True

CSRF_COOKIE_SAMESITE = env('DJANGO_CSRF_COOKIE_SAMESITE', default='Lax' if DEBUG else 'None')
CSRF_COOKIE_SECURE = env.bool('DJANGO_CSRF_COOKIE_SECURE', default=not DEBUG)
CSRF_COOKIE_HTTPONLY = False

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
OCR_VISION_API_KEY = env('OCR_VISION_API_KEY', default=env('GEMINI_API_KEY', default=''))
OCR_VISION_PROVIDER = env('OCR_VISION_PROVIDER', default='gemini')
OCR_VISION_MODEL = env('OCR_VISION_MODEL', default='gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-3.8-flash')
OCR_VISION_RETRY_DELAY_SECONDS = env.float('OCR_VISION_RETRY_DELAY_SECONDS', default=0.8)
OCR_VISION_OLLAMA_URL = env('OCR_VISION_OLLAMA_URL', default='http://localhost:11434')
OCR_VISION_TIMEOUT_SECONDS = env.float('OCR_VISION_TIMEOUT_SECONDS', default=20.0)

CORS_ALLOW_HEADERS = list(default_headers) + [
    'authorization',
    'x-monitor-token',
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
    'app.middlewares.security.JWEDecryptionMiddleware',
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
        'app.core.authentication.CsrfExemptSessionAuthentication',
        'rest_framework.authentication.SessionAuthentication',
        'rest_framework.authentication.BasicAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 50,
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'SGTP API - Sistema de Gestión de Triage y Flujo de Pacientes',
    'DESCRIPTION': 'API REST asistencial hospitalaria de alta concurrencia con triage multibox y seguridad FLE/JWE.',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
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
CELERY_TIMEZONE = 'UTC'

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

# ==============================================================================
# 11. AUDITORÍA INALTERABLE (django-auditlog)
# ==============================================================================
AUDITLOG_ENABLED = env.bool('AUDITLOG_ENABLED', default=True)

# ==============================================================================
# 12. AUDITORÍA OPERACIONAL DE ACTIVIDAD (SGTP) & GEOLOCALIZACIÓN DB-IP
# ==============================================================================
AUDITORIA_PROXY_HOPS = env.int('AUDITORIA_PROXY_HOPS', default=2)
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

