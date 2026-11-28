"""
Router Principal de Rutas de la API.
Agrupa de forma modular todos los controladores de endpoints.
"""
from django.urls import path, include

app_name = 'api'

urlpatterns = [
    path('auth/', include('app.api.endpoints.auth')),
    path('users/', include('app.api.endpoints.users')),
    path('studies/', include('app.api.endpoints.studies')),
    path('patients/', include('app.api.endpoints.patients')),
    path('tickets/', include('app.api.endpoints.tickets')),
    path('boxes/', include('app.api.endpoints.boxes')),
    path('reports/', include('app.api.endpoints.reports')),
    path('ocr/', include('app.api.endpoints.ocr')),
    path('sla/', include('app.api.endpoints.sla')),
    path('auditoria/', include('app.api.endpoints.audit')),
    path('turnos-recepcion/', include('app.api.endpoints.reception')),
    path('monitores/', include('app.api.endpoints.monitors')),
]
