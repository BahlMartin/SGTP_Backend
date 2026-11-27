"""
Configuración Global y Carga Estricta de Variables de Entorno (Fail-Fast).
Centraliza los parámetros del sistema basados en .env.
"""
from pathlib import Path
from typing import List
import environ
from django.core.exceptions import ImproperlyConfigured

# Directorio raíz del proyecto
BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()
env_file = BASE_DIR / '.env'

if env_file.exists():
    environ.Env.read_env(str(env_file))


class Settings:
    """Clase contenedora de configuración tipada para SGTP Backend."""

    BASE_DIR: Path = BASE_DIR

    # Claves y seguridad
    SECRET_KEY: str = env('DJANGO_SECRET_KEY')
    DEBUG: bool = env.bool('DJANGO_DEBUG', default=False)
    ALLOWED_HOSTS: List[str] = env.list('DJANGO_ALLOWED_HOSTS')
    CORS_ALLOWED_ORIGINS: List[str] = env.list('DJANGO_CORS_ALLOWED_ORIGINS')
    CORS_ALLOW_ALL_ORIGINS: bool = DEBUG

    # Criptografía
    FERNET_ENCRYPTION_KEY: str = env('FERNET_ENCRYPTION_KEY')
    JWE_SECRET_KEY: str = env('JWE_SECRET_KEY')
    JWE_PAYLOAD_ENCRYPTION_ENABLED: bool = env.bool('JWE_PAYLOAD_ENCRYPTION_ENABLED', default=False)
    EMERGENCY_UNLOCK_SECRET_TOKEN: str = env('EMERGENCY_UNLOCK_SECRET_TOKEN')

    # OCR
    OCR_SERVICE_URL: str = env('OCR_SERVICE_URL')
    OCR_SERVICE_TIMEOUT_SECONDS: int = env.int('OCR_SERVICE_TIMEOUT_SECONDS', default=15)
    OCR_SIMILARITY_THRESHOLD: int = env.int('OCR_SIMILARITY_THRESHOLD', default=80)
    OCR_VISION_API_KEY: str = env('OCR_VISION_API_KEY', default=env('GEMINI_API_KEY', default=''))
    OCR_VISION_PROVIDER: str = env('OCR_VISION_PROVIDER', default='gemini')
    OCR_VISION_MODEL: str = env('OCR_VISION_MODEL', default='gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-3.8-flash')
    OCR_VISION_RETRY_DELAY_SECONDS: float = env.float('OCR_VISION_RETRY_DELAY_SECONDS', default=0.8)
    OCR_VISION_OLLAMA_URL: str = env('OCR_VISION_OLLAMA_URL', default='http://localhost:11434')
    OCR_VISION_TIMEOUT_SECONDS: float = env.float('OCR_VISION_TIMEOUT_SECONDS', default=20.0)

    # Base de Datos
    DATABASE_URL: str = env('DATABASE_URL')
    DB_SSL_MODE: str = env('DB_SSL_MODE', default='require')

    # Celery & Redis
    CELERY_BROKER_URL: str = env('CELERY_BROKER_URL', default='redis://localhost:6379/0')
    CELERY_RESULT_BACKEND: str = env('CELERY_RESULT_BACKEND', default='redis://localhost:6379/0')


settings = Settings()
