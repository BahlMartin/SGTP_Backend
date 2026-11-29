"""
Endpoints para la gestión de Turnos de Recepción, Tótem de Autoservicio y Reservas Manuales.
"""
import logging
from typing import Any, Optional
from django.core.exceptions import ValidationError as DjangoValidationError
from django.urls import include, path
from django.utils import timezone
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from app.core.permissions import IsAdmisionOrJefa
from app.core.validators import validar_formato_fecha
from app.models.reception import TurnoRecepcion
from app.models.user import RolPersonal
from app.services.monitor_service import TotemDeviceToken
from app.services.reception_service import ReceptionService

logger = logging.getLogger('app.api.reception')


class TurnoRecepcionSerializer(serializers.ModelSerializer):
    class Meta:
        model = TurnoRecepcion
        fields = [
            'id',
            'dni',
            'prefijo',
            'numero_secuencia',
            'numero_llamado',
            'categoria_label',
            'estado',
            'motivo_cancelacion',
            'intentos_llamado',
            'ultimo_llamado_at',
            'created_at',
            'updated_at'
        ]
        read_only_fields = fields


class TurnoRecepcionPublicoSerializer(serializers.ModelSerializer):
    """Serializador público del Tótem sin exposición de DNI ni PHI."""

    class Meta:
        model = TurnoRecepcion
        fields = [
            'id',
            'prefijo',
            'numero_secuencia',
            'numero_llamado',
            'categoria_label',
            'estado',
            'intentos_llamado',
            'ultimo_llamado_at',
            'created_at',
        ]
        read_only_fields = fields


class TurnoTotemCreateSerializer(serializers.Serializer):
    dni = serializers.CharField(max_length=20, required=True)
    prefijo = serializers.CharField(max_length=10, required=True)


class CancelarTurnoSerializer(serializers.Serializer):
    motivo = serializers.CharField(max_length=255, required=False, allow_blank=True)


class ReservarNumeroManualSerializer(serializers.Serializer):
    prefijo = serializers.CharField(max_length=10, required=True)
    numero = serializers.IntegerField(min_value=1, required=True)
    reservation_token = serializers.CharField(max_length=64, required=True)


class LiberarReservaManualSerializer(serializers.Serializer):
    reservation_token = serializers.CharField(max_length=64, required=False, allow_blank=True, default='')


def _extract_validation_error(exc: Exception) -> tuple[Any, Optional[str]]:
    """Extrae el detalle legible y el código de error desde DjangoValidationError / DRFValidationError."""
    code = getattr(exc, 'code', None)
    if hasattr(exc, 'error_dict'):
        for field_errors in exc.error_dict.values():
            for err in field_errors:
                if getattr(err, 'code', None):
                    code = err.code
                    break
            if code:
                break
        detail = exc.message_dict
        if isinstance(detail, dict) and 'numero_llamado' in detail and detail['numero_llamado']:
            first_msg = detail['numero_llamado'][0]
            return first_msg, code
        return detail, code

    if hasattr(exc, 'detail'):
        detail = exc.detail
        if isinstance(detail, dict) and 'numero_llamado' in detail:
            vals = detail['numero_llamado']
            if isinstance(vals, list) and vals:
                code = getattr(vals[0], 'code', code)
                return str(vals[0]), code
        return detail, code

    return str(exc), code


class TurnoRecepcionViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Controlador para el flujo de turnos en Tótem Kiosco y mostrador de Admisión.
    """
    queryset = TurnoRecepcion.objects.all()
    serializer_class = TurnoRecepcionSerializer
    permission_classes = [IsAuthenticated, IsAdmisionOrJefa]

    @property
    def throttle_scope(self):
        if getattr(self, 'action', None) == 'emitir_desde_totem':
            return 'totem'
        return None

    def get_queryset(self):
        qs = super().get_queryset().order_by('-created_at')
        if self.action in ('list', 'retrieve'):
            user = getattr(self.request, 'user', None)
            fecha_param = self.request.query_params.get('fecha')
            if fecha_param and getattr(user, 'rol', None) in (RolPersonal.ADMIN, RolPersonal.JEFA):
                fecha_limpia = fecha_param.strip()
                fecha_obj = (
                    timezone.localdate()
                    if fecha_limpia.lower() == 'hoy'
                    else validar_formato_fecha(fecha_limpia)
                )
                if fecha_obj:
                    inicio_dia, fin_dia = ReceptionService._rango_dia_local(fecha_obj)
                    return qs.filter(created_at__range=(inicio_dia, fin_dia))
            inicio_hoy, fin_hoy = ReceptionService._rango_dia_local()
            qs = qs.filter(created_at__range=(inicio_hoy, fin_hoy))
        return qs

    @action(
        detail=False,
        methods=['post'],
        url_path='totem',
        authentication_classes=[],
        permission_classes=[TotemDeviceToken],
    )
    def emitir_desde_totem(self, request):
        """
        Punto de entrada del Tótem de autoservicio.
        Requiere token de dispositivo firmado en cabecera X-Totem-Token y no expone DNI.
        """
        serializer = TurnoTotemCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            turno = ReceptionService.emitir_turno(
                dni=serializer.validated_data['dni'],
                prefijo=serializer.validated_data['prefijo']
            )
            return Response(TurnoRecepcionPublicoSerializer(turno).data, status=status.HTTP_201_CREATED)
        except (DjangoValidationError, DRFValidationError) as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else str(exc)
            return Response({'error': detail}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            logger.exception("Error inesperado al emitir turno desde Tótem")
            return Response(
                {'error': 'Ocurrió un error interno al emitir el turno.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    @action(detail=False, methods=['post'], url_path='reservar-manual')
    def reservar_manual(self, request):
        """
        Reserva temporalmente un número de llamado manual en Admisión para evitar
        colisiones con el Tótem o con otro puesto concurrente.
        """
        serializer = ReservarNumeroManualSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            reserva = ReceptionService.reservar_numero_manual(
                prefijo=serializer.validated_data['prefijo'],
                numero=serializer.validated_data['numero'],
                reservation_token=serializer.validated_data['reservation_token'],
                usuario=request.user,
            )
            return Response(
                {
                    'numero_llamado': reserva.numero_llamado,
                    'reservation_token': reserva.reservation_token,
                    'expires_at': reserva.expires_at.isoformat(),
                },
                status=status.HTTP_200_OK,
            )
        except (DjangoValidationError, DRFValidationError) as exc:
            detail, code = _extract_validation_error(exc)
            if code == 'call_number_in_use':
                return Response(
                    {'error': detail, 'code': 'call_number_in_use'},
                    status=status.HTTP_409_CONFLICT,
                )
            return Response({'error': detail}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            logger.exception("Error inesperado al reservar número manual en Admisión")
            return Response(
                {'error': 'Ocurrió un error interno al reservar el número.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    @action(detail=False, methods=['post'], url_path='liberar-reserva-manual')
    def liberar_reserva_manual(self, request):
        """
        Libera una reserva manual activa al limpiar, cancelar o cerrar el formulario.
        """
        serializer = LiberarReservaManualSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ReceptionService.liberar_reserva_manual(
            serializer.validated_data.get('reservation_token', '')
        )
        return Response({'released': True}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='pendientes')
    def turnos_pendientes(self, request):
        """
        Retorna la cola de turnos en espera activa de recepción para el día de hoy.
        """
        turnos = ReceptionService.obtener_turnos_pendientes_hoy()
        return Response(TurnoRecepcionSerializer(turnos, many=True).data)

    @action(detail=False, methods=['get'], url_path='en-atencion')
    def turnos_en_atencion(self, request):
        """
        Retorna los turnos de recepción actualmente 'En Atención' para el día de hoy.
        """
        turnos = ReceptionService.obtener_turnos_en_atencion_hoy()
        return Response(TurnoRecepcionSerializer(turnos, many=True).data)

    @action(detail=True, methods=['post'], url_path='llamar')
    def llamar_paciente(self, request, pk=None):
        """
        Pasa el turno a 'En Atención' cuando la recepcionista lo convoca desde la cola.
        """
        try:
            turno = ReceptionService.llamar_turno(
                pk,
                usuario=request.user,
                request=request
            )
            return Response(TurnoRecepcionSerializer(turno).data)
        except TurnoRecepcion.DoesNotExist:
            return Response({'error': 'Turno no encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, DRFValidationError) as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else str(exc)
            return Response({'error': detail}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='rellamar')
    def rellamar_paciente(self, request, pk=None):
        """
        Vuelve a convocar en monitor/voz un turno que se encuentra 'En Atencion'.
        Máximo 3 llamados totales con cooldown de 5 segundos (429).
        """
        try:
            turno = ReceptionService.rellamar_turno(
                pk,
                usuario=request.user,
                request=request
            )
            return Response(TurnoRecepcionSerializer(turno).data, status=status.HTTP_200_OK)
        except TurnoRecepcion.DoesNotExist:
            return Response({'error': 'Turno no encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, DRFValidationError) as exc:
            detail, code = _extract_validation_error(exc)
            if isinstance(detail, dict):
                for key in ('detail', 'intentos_llamado', 'estado'):
                    if key in detail and detail[key]:
                        val = detail[key]
                        detail = val[0] if isinstance(val, list) else val
                        break
            if code == 'cooldown_active':
                retry_after = getattr(exc, 'retry_after', 5)
                return Response(
                    {
                        'error': detail,
                        'detail': detail,
                        'code': 'cooldown_active',
                        'retry_after': retry_after,
                    },
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )
            return Response(
                {'error': detail, 'detail': detail, 'code': code or 'invalid_recall'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=['post'], url_path='finalizar')
    def finalizar_paciente(self, request, pk=None):
        """
        Pasa el turno a 'Finalizado' cuando concluye su admisión en mostrador.
        """
        try:
            turno = ReceptionService.finalizar_turno(
                pk,
                usuario=request.user,
                request=request,
            )
            return Response(TurnoRecepcionSerializer(turno).data)
        except TurnoRecepcion.DoesNotExist:
            return Response({'error': 'Turno no encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, DRFValidationError) as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else str(exc)
            return Response({'error': detail}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='cancelar')
    def cancelar(self, request, pk=None):
        """
        Cancela un turno de recepción (ej. paciente ausente que no acudió al mostrador).
        """
        serializer = CancelarTurnoSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        motivo = serializer.validated_data.get('motivo')

        try:
            turno = ReceptionService.cancelar_turno(
                pk,
                motivo=motivo,
                usuario=request.user,
                request=request
            )
            return Response(TurnoRecepcionSerializer(turno).data)
        except TurnoRecepcion.DoesNotExist:
            return Response({'error': 'Turno no encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, DRFValidationError) as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else str(exc)
            return Response({'error': detail}, status=status.HTTP_400_BAD_REQUEST)


app_name = 'reception_endpoints'

router = DefaultRouter()
router.register(r'', TurnoRecepcionViewSet, basename='turnos-recepcion')

urlpatterns = [
    path('', include(router.urls)),
]

__all__ = [
    'TurnoRecepcionViewSet',
    'router',
    'urlpatterns',
]
