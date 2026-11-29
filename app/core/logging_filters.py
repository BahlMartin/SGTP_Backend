"""
Filtros globales de logging para redactar secretos y credenciales en logs.
Evita la fuga accidental de API keys, tokens Bearer o cabeceras sensibles.
"""
import logging
import re
from typing import Any


_SECRET_PATTERNS = (
    (re.compile(r'([?&]key=)([^&\s\'"]+)', re.IGNORECASE), r'\1[REDACTED]'),
    (re.compile(r'(\bkey=)([^\s&\'"\]]+)', re.IGNORECASE), r'\1[REDACTED]'),
    (re.compile(r'(Bearer\s+)([^\s\'"\]]+)', re.IGNORECASE), r'\1[REDACTED]'),
    (re.compile(r'(x-goog-api-key\s*[:=]\s*)([^\s\'"\]]+)', re.IGNORECASE), r'\1[REDACTED]'),
)


def redact_secrets(text: str) -> str:
    """Redacta patrones de claves API y tokens Bearer de una cadena."""
    if not isinstance(text, str) or not text:
        return text
    sanitized = text
    for pattern, replacement in _SECRET_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)
    return sanitized


class SecretRedactionFilter(logging.Filter):
    """Filtro global de logging que redacta secretos en mensajes y argumentos."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            record.args = self._redact_args(record.args)
        return True

    @staticmethod
    def _redact_args(args: Any) -> Any:
        if isinstance(args, dict):
            return {
                k: redact_secrets(v) if isinstance(v, str) else v
                for k, v in args.items()
            }
        if isinstance(args, tuple):
            return tuple(
                redact_secrets(a) if isinstance(a, str) else a
                for a in args
            )
        if isinstance(args, str):
            return redact_secrets(args)
        return args


__all__ = ['SecretRedactionFilter', 'redact_secrets']
