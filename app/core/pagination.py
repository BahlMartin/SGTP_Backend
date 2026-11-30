"""Clases de paginación DRF que emiten rutas relativas públicas `/api/...`."""
from urllib.parse import urlsplit

from rest_framework.pagination import PageNumberPagination


def to_relative_public_link(url: str | None) -> str | None:
    """Convierte URLs absolutas de paginación DRF en rutas relativas `/api/...`."""
    if not url:
        return None
    parts = urlsplit(url)
    path = parts.path or '/'
    if path.startswith('/app/'):
        path = '/api/' + path[len('/app/'):]
    elif path == '/app':
        path = '/api'
    return f'{path}?{parts.query}' if parts.query else path


class RelativePageNumberPagination(PageNumberPagination):
    """Devuelve links relativos `/api/...` en `next`/`previous` sin exponer el host de Render ni `/app/`."""

    def get_next_link(self):
        return to_relative_public_link(super().get_next_link())

    def get_previous_link(self):
        return to_relative_public_link(super().get_previous_link())
