from .base import *  # noqa: F403

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': ':memory:',
    }
}

PASSWORD_HASHERS = [
    'django.contrib.auth.hashers.MD5PasswordHasher',
]

# Seguridad HTTP relajada en entorno local de tests (sin TLS)
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False

# Caché en memoria para tests (compatible con wsjti single-use y lockout por IP)
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'sgtp-test-cache',
    }
}

# Deshabilitar throttling global por defecto en tests (se activa explícitamente vía @override_settings)
REST_FRAMEWORK = {
    **REST_FRAMEWORK,  # noqa: F405
    'DEFAULT_THROTTLE_CLASSES': [],
}

# Orígenes locales explícitos para CORS, CSRF y WebSockets
ALLOWED_WS_ORIGINS = [
    'http://localhost:5173',
    'http://127.0.0.1:5173',
    'http://localhost:3000',
    'http://127.0.0.1:3000',
]
CORS_ALLOWED_ORIGINS = list(dict.fromkeys(list(CORS_ALLOWED_ORIGINS) + ALLOWED_WS_ORIGINS))  # noqa: F405
CSRF_TRUSTED_ORIGINS = list(dict.fromkeys(list(CSRF_TRUSTED_ORIGINS) + ALLOWED_WS_ORIGINS))  # noqa: F405

# Disable celery during tests
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True

# OCR IA y modo legado deshabilitados por defecto en tests (habilitar vía @override_settings)
OCR_VISION_ENABLED = False
OCR_LEGACY_UPLOAD_ENABLED = False

# Dominios permitidos para envío de reportes en entorno de pruebas
REPORT_EMAIL_ALLOWED_DOMAINS = ['hospital.local', 'sgtp.local']

