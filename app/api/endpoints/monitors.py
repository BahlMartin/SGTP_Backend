"""
Endpoints REST para Monitores de Sala de Espera (Admisión y Box),
Consulta Pública QR (/mi-turno), Suscripciones Web Push (ZERO PHI),
Síntesis TTS (edge-tts) y Configuración/Seguridad por Jefatura.
"""
import logging
import re
import uuid
from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import HttpResponse
from django.urls import path
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from app.core.permissions import IsJefaRole
from app.models.monitor import ConfiguracionMonitores
from app.models.ticket import EstadoTicket, Ticket
from app.services.monitor_service import MonitorService
from app.services.push_service import PushService, validar_endpoint_push
from app.services.tts_service import TTSService

logger = logging.getLogger('app.api.monitors')


def _extraer_token_monitor(request: Request) -> str:
    # Solo se acepta el token en cabecera HTTP (nunca ?token= en query string para evitar fugas en logs/Referer)
    header_token = request.headers.get('X-Monitor-Token') or request.META.get('HTTP_X_MONITOR_TOKEN', '')
    return str(header_token).strip()


def _extraer_token_totem(request: Request) -> str:
    header_token = request.headers.get('X-Totem-Token') or request.META.get('HTTP_X_TOTEM_TOKEN', '')
    return str(header_token).strip()


def _validar_acceso_monitor_box(request: Request) -> Response | None:
    token = _extraer_token_monitor(request)
    if not MonitorService.validar_token_monitor_box(token):
        return Response(
            {
                'error': 'INVALID_MONITOR_TOKEN',
                'detail': 'Token de Monitor de Box ausente, inválido o revocado.',
                'bloqueado': False,
            },
            status=status.HTTP_401_UNAUTHORIZED,
        )
    return None


class PushSubscriptionKeysSerializer(serializers.Serializer):
    p256dh = serializers.CharField(max_length=255, required=True)
    auth = serializers.CharField(max_length=255, required=True)


class PushSubscriptionObjectSerializer(serializers.Serializer):
    endpoint = serializers.CharField(required=True)
    keys = PushSubscriptionKeysSerializer(required=True)


class PushSuscribirSerializer(serializers.Serializer):
    numero_llamado = serializers.CharField(max_length=20, required=True)
    subscription = PushSubscriptionObjectSerializer(required=False)
    endpoint = serializers.CharField(required=False)
    p256dh = serializers.CharField(max_length=255, required=False)
    auth = serializers.CharField(max_length=255, required=False)

    def validate(self, attrs):
        sub = attrs.get('subscription')
        if sub:
            endpoint = sub['endpoint']
            p256dh = sub['keys']['p256dh']
            auth = sub['keys']['auth']
        else:
            endpoint = attrs.get('endpoint', '')
            p256dh = attrs.get('p256dh', '')
            auth = attrs.get('auth', '')

        if not endpoint or not p256dh or not auth:
            raise serializers.ValidationError(
                'Se requiere subscription.{endpoint, keys.{p256dh, auth}} válido.'
            )

        try:
            endpoint_valido = validar_endpoint_push(endpoint)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({'endpoint': list(exc.messages)})

        attrs['_endpoint'] = endpoint_valido
        attrs['_p256dh'] = p256dh
        attrs['_auth'] = auth
        return attrs


class PushDesuscribirSerializer(serializers.Serializer):
    endpoint = serializers.CharField(required=True)
    numero_llamado = serializers.CharField(max_length=20, required=False, allow_blank=True, default='')


class BoxUnlockSerializer(serializers.Serializer):
    clave = serializers.CharField(required=False, allow_blank=True, default='')
    passcode = serializers.CharField(required=False, allow_blank=True, default='')


class PublicMonitorSnapshotView(APIView):
    """Snapshot público en tiempo real de sala de espera (ZERO PHI)."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request: Request) -> Response:
        return Response(MonitorService.obtener_snapshot_publico(), status=status.HTTP_200_OK)


class MiTurnoStatusView(APIView):
    """Consulta pública QR del estado de un turno individual (ZERO PHI)."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request: Request) -> Response:
        turno_raw = request.query_params.get('turno', '').strip()
        if not turno_raw:
            return Response(
                {'error': 'Debe especificar el parámetro ?turno= (ej: Ext-01).'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            data = MonitorService.obtener_estado_mi_turno(turno_raw)
            return Response(data, status=status.HTTP_200_OK)
        except DjangoValidationError as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else str(exc)
            return Response({'error': detail}, status=status.HTTP_400_BAD_REQUEST)


class PushSuscribirView(APIView):
    """Registra una suscripción Web Push anónima por fecha y número de llamado."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'push'

    def post(self, request: Request) -> Response:
        serializer = PushSuscribirSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        numero_norm = MonitorService.normalizar_numero_llamado(
            serializer.validated_data['numero_llamado']
        )
        if not numero_norm:
            return Response({'error': 'Número de llamado inválido.'}, status=status.HTTP_400_BAD_REQUEST)

        inicio_hoy, fin_hoy = MonitorService._rango_dia_local()
        tickets_hoy = Ticket.objects.filter(
            fecha_hora_admision__range=(inicio_hoy, fin_hoy),
            is_deleted=False,
            num_totem__iexact=numero_norm,
        )
        tiene_activo = tickets_hoy.filter(
            estado__in=[EstadoTicket.PENDIENTE, EstadoTicket.EN_ATENCION]
        ).exists()
        if not tiene_activo and tickets_hoy.filter(estado=EstadoTicket.FINALIZADO).exists():
            return Response(
                {'detail': 'Este turno ya finalizó su atención.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            sub = PushService.suscribir(
                numero_llamado=numero_norm,
                endpoint=serializer.validated_data['_endpoint'],
                p256dh=serializer.validated_data['_p256dh'],
                auth=serializer.validated_data['_auth'],
            )
        except DjangoValidationError as exc:
            return Response(
                {'error': exc.messages[0] if exc.messages else str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {
                'ok': True,
                'id': str(sub.id),
                'numero_llamado': sub.numero_llamado,
                'fecha': sub.fecha.isoformat(),
                'push_habilitado': PushService.esta_habilitado(),
            },
            status=status.HTTP_201_CREATED,
        )


class PushDesuscribirView(APIView):
    """Desactiva una suscripción Web Push para el día de hoy."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'push'

    def post(self, request: Request) -> Response:
        serializer = PushDesuscribirSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        count = PushService.desuscribir(
            endpoint=serializer.validated_data['endpoint'],
            numero_llamado=serializer.validated_data.get('numero_llamado') or None,
        )
        return Response({'ok': True, 'desactivadas': count}, status=status.HTTP_200_OK)


class BoxMonitorAccessStatusView(APIView):
    """Estado de bloqueo y configuración de acceso del Monitor de Box."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request: Request) -> Response:
        data = MonitorService.obtener_estado_acceso_box(request=request)
        token = _extraer_token_monitor(request)
        data['token_valido'] = MonitorService.validar_token_monitor_box(token) if token else False
        return Response(data, status=status.HTTP_200_OK)


class BoxMonitorUnlockView(APIView):
    """Valida la clave del Monitor de Box, emite token versionado o bloquea IP en caché tras 5 fallos."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'unlock_pantalla'

    def post(self, request: Request) -> Response:
        serializer = BoxUnlockSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        clave = serializer.validated_data.get('clave') or serializer.validated_data.get('passcode') or ''

        http_status, payload = MonitorService.verificar_clave_box(clave, request=request)
        return Response(payload, status=http_status)


class TotemAccessStatusView(APIView):
    """Estado de bloqueo por IP y configuración de acceso del Tótem de autoservicio."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request: Request) -> Response:
        data = MonitorService.obtener_estado_acceso_totem(request=request)
        token = _extraer_token_totem(request)
        data['token_valido'] = MonitorService.validar_token_totem(token) if token else False
        return Response(data, status=status.HTTP_200_OK)


class TotemUnlockView(APIView):
    """Valida la clave del Tótem, emite token de dispositivo firmado o bloquea IP en caché tras 5 fallos."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'unlock_pantalla'

    def post(self, request: Request) -> Response:
        serializer = BoxUnlockSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        clave = serializer.validated_data.get('clave') or serializer.validated_data.get('passcode') or ''

        http_status, payload = MonitorService.verificar_clave_totem(clave, request=request)
        return Response(payload, status=http_status)


class BoxMonitorSnapshotView(APIView):
    """Snapshot del Monitor de Box (con paciente_display formateado); exige X-Monitor-Token."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request: Request) -> Response:
        auth_err = _validar_acceso_monitor_box(request)
        if auth_err is not None:
            return auth_err
        return Response(MonitorService.obtener_snapshot_box(), status=status.HTTP_200_OK)


class TtsAdmisionView(APIView):
    """Retorna MP3 edge-tts para el Monitor de Admisión (ZERO PHI)."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'tts'

    def get(self, request: Request) -> HttpResponse:
        turno_raw = request.query_params.get('turno', '').strip()
        if not turno_raw:
            return Response({'error': 'Parámetro ?turno= obligatorio.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            intento = int(request.query_params.get('intento', 1) or 1)
        except (TypeError, ValueError):
            intento = 1

        numero_norm = MonitorService.normalizar_numero_llamado(turno_raw)
        if not re.fullmatch(r'^(Ext|G|Med|Csl)-\d{2,3}$', numero_norm):
            return Response(
                {'error': 'Formato de turno inválido.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            audio = TTSService.generar_audio_admision(numero_llamado=numero_norm, intentos=intento)
            resp = HttpResponse(audio, content_type='audio/mpeg')
            resp['Cache-Control'] = 'public, max-age=60'
            return resp
        except Exception as exc:
            logger.warning(f"Error TTS Admisión ({numero_norm}): {exc}")
            return Response(
                {'error': 'TTS_UNAVAILABLE', 'detail': 'No se pudo sintetizar audio en este momento.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )


class TtsBoxView(APIView):
    """
    Retorna MP3 edge-tts para el Monitor de Box; protegido con X-Monitor-Token.

    ADVERTENCIA DE PRIVACIDAD / PHI (Decisión Q2):
    Este endpoint envía el nombre completo del paciente (`paciente_display`) a
    Microsoft vía `edge-tts`. Se mantiene temporalmente por restricción de RAM;
    como mejora futura debe migrarse a Piper TTS local (`es_AR-daniela-high`)
    al contar con >= 1 GB RAM o servidor local.
    """
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'tts'

    def get(self, request: Request) -> HttpResponse:
        auth_err = _validar_acceso_monitor_box(request)
        if auth_err is not None:
            return auth_err

        ticket_id = request.query_params.get('ticket_id', '').strip()
        if not ticket_id:
            return Response({'error': 'Parámetro ?ticket_id= obligatorio.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            uuid.UUID(ticket_id)
        except ValueError:
            return Response({'error': 'Parámetro ?ticket_id= debe ser un UUID válido.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            intento = int(request.query_params.get('intento', 1) or 1)
        except (TypeError, ValueError):
            intento = 1

        ticket = (
            Ticket.objects.select_related('paciente', 'box_actual')
            .prefetch_related('asignaciones_historial__box')
            .filter(pk=ticket_id, is_deleted=False)
            .first()
        )
        if not ticket:
            return Response({'error': 'Ticket no encontrado.'}, status=status.HTTP_404_NOT_FOUND)

        if timezone.localdate(ticket.fecha_hora_admision) != timezone.localdate():
            return Response({'error': 'El ticket no pertenece a la jornada actual.'}, status=status.HTTP_400_BAD_REQUEST)
        if ticket.estado != EstadoTicket.EN_ATENCION:
            return Response({'error': 'El ticket no se encuentra en atención.'}, status=status.HTTP_400_BAD_REQUEST)

        box_numero = MonitorService.resolver_box_numero(ticket)
        if box_numero is None:
            return Response({'error': 'El ticket no tiene box asignado.'}, status=status.HTTP_400_BAD_REQUEST)

        config = ConfiguracionMonitores.get_solo()
        paciente_display = MonitorService.formatear_nombre_paciente(
            ticket.paciente,
            formato=config.formato_nombre_box,
        )

        try:
            audio = TTSService.generar_audio_box(
                paciente_display=paciente_display,
                numero_llamado=ticket.num_totem,
                box_numero=box_numero,
                intentos=intento,
                voz=config.voz_box,
                velocidad=config.velocidad_voz,
            )
            resp = HttpResponse(audio, content_type='audio/mpeg')
            resp['Cache-Control'] = 'no-store'
            return resp
        except Exception as exc:
            logger.warning(f"Error TTS Box ({ticket_id}): {exc}")
            return Response(
                {'error': 'TTS_UNAVAILABLE', 'detail': 'No se pudo sintetizar audio en este momento.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )


class TtsPreviewView(APIView):
    """Previsualización de voz TTS para configuración en Jefatura."""
    permission_classes = [IsAuthenticated, IsJefaRole]
    throttle_scope = 'tts'

    def get(self, request: Request) -> HttpResponse:
        canal = request.query_params.get('canal', 'admision')
        voz = request.query_params.get('voz')
        vel_raw = request.query_params.get('velocidad', 1.0)

        try:
            vel = float(vel_raw)
        except (TypeError, ValueError):
            return Response({'error': 'Velocidad inválida.'}, status=status.HTTP_400_BAD_REQUEST)

        if vel < TTSService.MIN_SPEED or vel > TTSService.MAX_SPEED:
            return Response(
                {'error': f'La velocidad debe estar entre {TTSService.MIN_SPEED} y {TTSService.MAX_SPEED}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            audio = TTSService.generar_preview(canal=canal, voz=voz, velocidad=vel)
            resp = HttpResponse(audio, content_type='audio/mpeg')
            resp['Cache-Control'] = 'no-store'
            return resp
        except DjangoValidationError as exc:
            detail = exc.messages[0] if hasattr(exc, 'messages') else str(exc)
            return Response({'error': detail}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.warning(f"Error TTS Preview: {exc}")
            return Response(
                {'error': 'TTS_UNAVAILABLE', 'detail': 'No se pudo generar la vista previa de audio.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )


class MonitorAdminConfigView(APIView):
    """Consulta y actualización de configuración de monitores y clave de Monitor Box (Jefa/Admin)."""
    permission_classes = [IsAuthenticated, IsJefaRole]

    def get(self, request: Request) -> Response:
        return Response(MonitorService.obtener_configuracion_admin(), status=status.HTTP_200_OK)

    def patch(self, request: Request) -> Response:
        data = request.data if isinstance(request.data, dict) else {}
        try:
            updated = MonitorService.actualizar_configuracion(request.user, data, request=request)
            return Response(updated, status=status.HTTP_200_OK)
        except DjangoValidationError as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else str(exc)
            return Response({'error': detail, 'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request: Request) -> Response:
        return self.patch(request)


class MonitorAdminRestituirBoxView(APIView):
    """Restituye / desbloquea el acceso al Monitor de Box tras bloqueo por intentos fallidos."""
    permission_classes = [IsAuthenticated, IsJefaRole]

    def post(self, request: Request) -> Response:
        cfg = MonitorService.desbloquear_monitor_box(request.user, request=request)
        return Response(
            {
                'mensaje': 'Monitor de Box restituido y desbloqueado exitosamente.',
                'config': cfg,
            },
            status=status.HTTP_200_OK,
        )


app_name = 'monitors_endpoints'

urlpatterns = [
    path('publico/snapshot/', PublicMonitorSnapshotView.as_view(), name='publico-snapshot'),
    path('publico/mi-turno/', MiTurnoStatusView.as_view(), name='publico-mi-turno'),
    path('push/suscribir/', PushSuscribirView.as_view(), name='push-suscribir'),
    path('push/desuscribir/', PushDesuscribirView.as_view(), name='push-desuscribir'),
    path('box/estado-acceso/', BoxMonitorAccessStatusView.as_view(), name='box-estado-acceso'),
    path('box/desbloquear-pantalla/', BoxMonitorUnlockView.as_view(), name='box-desbloquear-pantalla'),
    path('box/snapshot/', BoxMonitorSnapshotView.as_view(), name='box-snapshot'),
    path('totem/estado-acceso/', TotemAccessStatusView.as_view(), name='totem-estado-acceso'),
    path('totem/desbloquear/', TotemUnlockView.as_view(), name='totem-desbloquear'),
    path('tts/admision/', TtsAdmisionView.as_view(), name='tts-admision'),
    path('tts/box/', TtsBoxView.as_view(), name='tts-box'),
    path('tts/preview/', TtsPreviewView.as_view(), name='tts-preview'),
    path('admin/config/', MonitorAdminConfigView.as_view(), name='admin-config'),
    path('admin/restituir-box/', MonitorAdminRestituirBoxView.as_view(), name='admin-restituir-box'),
]

__all__ = ['urlpatterns']
