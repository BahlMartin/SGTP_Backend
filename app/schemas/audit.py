"""
Serializadores DRF para Auditoría Operacional y Geolocalización (SGTP).
"""
from django.utils import timezone
import math
from rest_framework import serializers
from app.models.audit import EventoAuditoria
from app.models.user import Personal


class PersonalAuditSummarySerializer(serializers.ModelSerializer):
    """Resumen de datos de empleado para filas de auditoría y drawer lateral."""
    id = serializers.IntegerField(source='id_personal', read_only=True)
    turno = serializers.SerializerMethodField()

    class Meta:
        model = Personal
        fields = ['id', 'id_personal', 'nombre', 'apellidos', 'email', 'rol', 'turno']

    def get_turno(self, obj) -> str:
        if obj and obj.inicio_turno and obj.fin_turno:
            return f"{obj.inicio_turno.strftime('%H:%M')}–{obj.fin_turno.strftime('%H:%M')}"
        return "Sin turno asignado"


class EventoAuditoriaListSerializer(serializers.ModelSerializer):
    """Serializador para filas de tabla de auditoría con datos ligeros de usuario."""
    usuario = PersonalAuditSummarySerializer(read_only=True)
    hora = serializers.SerializerMethodField()

    class Meta:
        model = EventoAuditoria
        fields = [
            'id',
            'fecha',
            'hora',
            'usuario',
            'rol_usuario',
            'email_intentado',
            'categoria',
            'accion',
            'resultado',
            'descripcion',
            'entidad_tipo',
            'entidad_id',
            'metadata',
            'cambios',
            'alertas',
            'ip',
            'ip_confiable',
            'dispositivo',
            'geo_ip_ciudad',
            'geo_ip_region',
            'geo_ip_pais',
            'geo_ip_estado',
            'geo_nav_lat',
            'geo_nav_lon',
            'geo_nav_precision_m',
            'geo_nav_distancia_km',
            'geo_nav_coincide_ip',
            'geo_nav_estado',
            'acceso_externo',
        ]

    def get_hora(self, obj) -> str:
        if obj.fecha:
            return timezone.localtime(obj.fecha).strftime('%H:%M')
        return ''


class EventoAuditoriaDetailSerializer(EventoAuditoriaListSerializer):
    """Serializador detallado para el Drawer lateral con payload técnico y traza forense."""
    class Meta(EventoAuditoriaListSerializer.Meta):
        fields = EventoAuditoriaListSerializer.Meta.fields + ['ip_cadena', 'user_agent']


class ReportarUbicacionSerializer(serializers.Serializer):
    """Payload enviado por el navegador para reportar coordenadas GPS o denegación post-login."""
    lat = serializers.FloatField(required=False, allow_null=True, min_value=-90.0, max_value=90.0)
    lon = serializers.FloatField(required=False, allow_null=True, min_value=-180.0, max_value=180.0)
    precision_m = serializers.FloatField(required=False, allow_null=True, min_value=0.0, max_value=1000000.0)
    denegada = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        for campo in ('lat', 'lon', 'precision_m'):
            val = attrs.get(campo)
            if val is not None and not math.isfinite(val):
                raise serializers.ValidationError({campo: 'Debe ser un número finito válido.'})
        return attrs

