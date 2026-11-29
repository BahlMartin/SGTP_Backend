"""
Enrutador Principal de URLs para SGTP Backend.
"""
from django.http import JsonResponse
from django.urls import path, include
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)


def _root_not_found(_request):
    return JsonResponse({'detail': 'Not found.'}, status=404)


urlpatterns = [
    # Respuesta neutra en raíz (sin exponer Swagger)
    path('', _root_not_found, name='root-not-found'),
    # Documentación OpenAPI / Swagger (protegida por IsAdminRole en SPECTACULAR_SETTINGS)
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('api/docs/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
    path('api/redoc/', SpectacularRedocView.as_view(url_name='schema'), name='redoc'),
    # Router modular centralizado
    path('app/', include('app.api.urls')),
]
