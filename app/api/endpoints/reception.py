"""
Endpoints para la gestión de Turnos de Recepción, Tótem de Autoservicio y Reservas Manuales.
"""
from typing import Any, Optional
from django.core.exceptions import ValidationError as DjangoValidationError
from django.urls import include, path
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from app.models.reception import TurnoRecepcion
from app.services.reception_service import ReceptionService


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
    permission_classes = [AllowAny]

    @action(detail=False, methods=['post'], url_path='totem', permission_classes=[AllowAny])
    def emitir_desde_totem(self, request):
        """
        Punto de entrada público para la pantalla del Tótem de autoservicio.
        No requiere autenticación de paciente.
        """
        serializer = TurnoTotemCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            turno = ReceptionService.emitir_turno(
                dni=serializer.validated_data['dni'],
                prefijo=serializer.validated_data['prefijo']
            )
            return Response(TurnoRecepcionSerializer(turno).data, status=status.HTTP_201_CREATED)
        except (DjangoValidationError, DRFValidationError) as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else str(exc)
            return Response({'error': detail}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            return Response({'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['post'], url_path='reservar-manual', permission_classes=[AllowAny])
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
        except Exception as exc:
            return Response({'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['post'], url_path='liberar-reserva-manual', permission_classes=[AllowAny])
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

    @action(detail=False, methods=['get'], url_path='pendientes', permission_classes=[AllowAny])
    def turnos_pendientes(self, request):
        """
        Retorna la cola de turnos en espera activa de recepción para el día de hoy.
        """
        turnos = ReceptionService.obtener_turnos_pendientes_hoy()
        return Response(TurnoRecepcionSerializer(turnos, many=True).data)

    @action(detail=False, methods=['get'], url_path='en-atencion', permission_classes=[AllowAny])
    def turnos_en_atencion(self, request):
        """
        Retorna los turnos de recepción actualmente 'En Atención' para el día de hoy.
        """
        turnos = ReceptionService.obtener_turnos_en_atencion_hoy()
        return Response(TurnoRecepcionSerializer(turnos, many=True).data)

    @action(detail=True, methods=['post'], url_path='llamar', permission_classes=[AllowAny])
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

    @action(detail=True, methods=['post'], url_path='rellamar', permission_classes=[AllowAny])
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

    @action(detail=True, methods=['post'], url_path='finalizar', permission_classes=[AllowAny])
    def finalizar_paciente(self, request, pk=None):
        """
        Pasa el turno a 'Finalizado' cuando concluye su admisión en mostrador.
        """
        try:
            turno = ReceptionService.finalizar_turno(pk)
            return Response(TurnoRecepcionSerializer(turno).data)
        except TurnoRecepcion.DoesNotExist:
            return Response({'error': 'Turno no encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, DRFValidationError) as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else str(exc)
            return Response({'error': detail}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='cancelar', permission_classes=[AllowAny])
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
