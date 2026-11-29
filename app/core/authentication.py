"""
Configuración de autenticación y respuesta CSRF JSON para SGTP API.
Se utiliza SessionAuthentication estándar de DRF con validación CSRF activa.
"""
from django.http import JsonResponse


def csrf_failure_json(request, reason: str = "") -> JsonResponse:
    """Retorna respuesta JSON 403 limpia ante fallos de validación CSRF en la API."""
    return JsonResponse(
        {
            'error': 'CSRF_VALIDATION_FAILED',
            'detail': 'Token CSRF ausente o inválido.',
        },
        status=403,
    )


__all__: list[str] = ['csrf_failure_json']
